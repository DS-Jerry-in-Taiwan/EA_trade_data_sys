"""Issue 191: exceptions-only broker calendar joined with the MT5 schedule."""
import copy
import hashlib
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest
import yaml

from service.infrastructure.mt5.broker_exceptions import (
    BrokerExceptionCalendar,
    BrokerExceptionsError,
    parse_exceptions,
)
from service.infrastructure.mt5.calendar import (
    BrokerSessionCalendarAdapter,
    CalendarObservation,
    UnknownCalendar,
    calendar_from_mapping,
)
from service.infrastructure.mt5.calendar_composer import CalendarEvidenceComposer
from service.infrastructure.mt5.mt5_session_calendar import MT5SessionCalendarAdapter
from service.infrastructure.mt5.quote_session_calendar import (
    QuoteScheduleSessionProvider,
    QuoteScheduleWindowStore,
)

UTC = timezone.utc
SERVER = "Exness-MT5Trial5"
NOTICE = b"Synthetic broker notice for tests. Not a real notice.\n"

# XAUUSDm winter schedule (server clock UTC): daily break 21:58-23:00,
# weekend Fri 21:58 -> Sun 23:00. Python weekday: Monday=0.
XAU_SESSIONS = (
    [{"weekday": 6, "start": 82860, "end": 86400}]
    + [s for day in range(4) for s in (
        {"weekday": day, "start": 0, "end": 79080},
        {"weekday": day, "start": 82800, "end": 86400},
    )]
    + [{"weekday": 4, "start": 0, "end": 79080}]
)
FULL_WEEK = [{"weekday": d, "start": 0, "end": 86400} for d in range(7)]


def t(text):
    return datetime.fromisoformat(text).replace(tzinfo=UTC)


class Clock:
    def __init__(self, now):
        self.now = now

    def __call__(self):
        return self.now


def _schedule(symbol, sessions, server=SERVER, revision="rev-winter"):
    return {"state": "known", "symbol": symbol, "server": server, "timezone": "UTC",
            "sessions": sessions, "source": "mt5:mql5-session", "revision": revision}


def _notice(**overrides):
    item = {"type": "broker_notice", "ref": "synthetic notice", "captured_at": "2026-12-18",
            "copy": "notices/synthetic.txt", "copy_sha256": hashlib.sha256(NOTICE).hexdigest()}
    item.update(overrides)
    return item


def _entry(entry_id="2026-12-24-early-close-xau", symbols=("XAUUSDm",), kind="early_close",
           closed_from="2026-12-24T19:00:00Z", closed_until="2026-12-24T22:00:00Z", **overrides):
    item = {"id": entry_id, "symbols": list(symbols), "kind": kind,
            "closed_from": closed_from, "closed_until": closed_until,
            "evidence": [_notice()], "approved_by": "operator", "approved_at": "2026-12-18"}
    item.update(overrides)
    return item


def _document(*entries, **overrides):
    doc = {"schema": 1, "server": SERVER, "timezone": "UTC",
           "coverage": {"from": "2026-12-14", "until": "2027-01-31"},
           "exceptions": list(entries)}
    doc.update(overrides)
    return doc


def _write(tmp_path, document, *, sha=None, raw=None):
    (tmp_path / "notices").mkdir(exist_ok=True)
    (tmp_path / "notices" / "synthetic.txt").write_bytes(NOTICE)
    path = tmp_path / "broker-exceptions.yaml"
    content = raw if raw is not None else yaml.safe_dump(document, sort_keys=False)
    path.write_text(content, encoding="utf-8")
    digest = hashlib.sha256(path.read_bytes()).hexdigest()
    return path, sha or digest


@pytest.fixture
def clock():
    return Clock(t("2026-12-28T12:00:00"))


def _composer(tmp_path, clock, document=None, *, sha=None, raw=None, server=SERVER):
    path, digest = _write(tmp_path, document or _document(_entry()), sha=sha, raw=raw)
    exceptions = BrokerExceptionCalendar(path, digest, clock=clock)
    schedules = {"XAUUSDm": _schedule("XAUUSDm", XAU_SESSIONS, server),
                 "BTCUSDm": _schedule("BTCUSDm", FULL_WEEK, server, "rev-btc")}
    store = QuoteScheduleWindowStore(tmp_path / "windows.json")
    provider = QuoteScheduleSessionProvider(lambda symbol: schedules.get(symbol), store,
                                            clock=clock, fetch_ttl_seconds=0)
    # Observe the schedule hourly from 2026-12-14 to now, as the worker does.
    now, cursor = clock.now, t("2026-12-14T00:00:00")
    while cursor <= now:
        clock.now = cursor
        for symbol in schedules:
            store.observe(server, symbol, schedules[symbol]["revision"], cursor)
        cursor += timedelta(hours=1)
    clock.now = now
    resolver = type("Resolver", (), {"resolve": lambda self, s: {"BTC": "BTCUSDm"}.get(s, s)})()
    adapter = MT5SessionCalendarAdapter(symbol_resolver=resolver, session_provider=provider)
    return CalendarEvidenceComposer(adapter, exceptions), digest


def test_holiday_covering_all_missing_bars_is_closed(tmp_path, clock):
    composer, digest = _composer(tmp_path, clock, _document(_entry(
        "2026-12-24-closure-xau", kind="closure",
        closed_from="2026-12-24T00:00:00Z", closed_until="2026-12-24T21:58:00Z")))
    result = composer.classify_gap("XAUUSDm", t("2026-12-23T23:00:00"), t("2026-12-24T23:00:00"), "H1")
    assert result.state == "closed"
    assert result.reason == "holiday:2026-12-24-closure-xau"
    assert result.revision == f"rev-winter+exc:{digest[:12]}"
    assert result.source == "mt5:mql5-session+broker:exceptions"
    assert result.covers(t("2026-12-23T23:00:00"), t("2026-12-24T23:00:00"))


@pytest.mark.parametrize("timeframe,left", [
    ("H1", "2026-12-24T18:00:00"),
    ("M15", "2026-12-24T18:45:00"),
    ("M5", "2026-12-24T18:55:00"),
])
def test_early_close_joined_with_the_daily_break_is_closed(tmp_path, clock, timeframe, left):
    # Thanksgiving shape: quotes stop at 19:00, the daily break follows.
    composer, _ = _composer(tmp_path, clock)
    result = composer.classify_gap("XAUUSDm", t(left), t("2026-12-24T23:00:00"), timeframe)
    assert (result.state, result.reason) == ("closed", "holiday:2026-12-24-early-close-xau")


def test_partial_cover_stays_open(tmp_path, clock):
    composer, _ = _composer(tmp_path, clock, _document(_entry(closed_from="2026-12-24T20:00:00Z")))
    result = composer.classify_gap("XAUUSDm", t("2026-12-24T18:00:00"), t("2026-12-24T23:00:00"), "H1")
    assert result.state == "open"
    assert result.reason == "scheduled_quote_session"


def test_exception_leaving_a_hole_before_the_break_stays_open(tmp_path, clock):
    # 19:00-21:00 closed, but 21:00-21:58 is a session with no exception.
    composer, _ = _composer(tmp_path, clock, _document(_entry(closed_until="2026-12-24T21:00:00Z")))
    assert composer.classify_gap("XAUUSDm", t("2026-12-24T18:00:00"), t("2026-12-24T23:00:00"), "H1").state == "open"


def test_weekend_gap_with_the_file_enabled_is_still_closed(tmp_path, clock):
    composer, digest = _composer(tmp_path, clock)
    result = composer.classify_gap("XAUUSDm", t("2026-12-18T21:00:00"), t("2026-12-20T23:00:00"), "H1")
    assert (result.state, result.reason) == ("closed", "weekly_quote_session_break")
    assert result.revision == f"rev-winter+exc:{digest[:12]}"
    daily = composer.classify_gap("XAUUSDm", t("2026-12-22T21:00:00"), t("2026-12-22T23:00:00"), "H1")
    assert daily.state == "closed"


def test_gap_without_any_exception_stays_open(tmp_path, clock):
    composer, _ = _composer(tmp_path, clock)
    result = composer.classify_gap("XAUUSDm", t("2026-12-22T10:00:00"), t("2026-12-22T12:00:00"), "H1")
    assert (result.state, result.reason) == ("open", "scheduled_quote_session")


def test_btc_gap_on_a_date_with_an_xau_only_exception_is_unaffected(tmp_path, clock):
    composer, digest = _composer(tmp_path, clock)
    result = composer.classify_gap("BTC", t("2026-12-24T18:00:00"), t("2026-12-24T23:00:00"), "H1")
    assert (result.state, result.reason) == ("open", "scheduled_quote_session")
    assert result.revision == f"rev-btc+exc:{digest[:12]}"


def test_mt5_unknown_with_an_exception_is_unknown(tmp_path, clock):
    composer, _ = _composer(tmp_path, clock)
    # Before the observed schedule window: MT5 cannot answer.
    result = composer.classify_gap("XAUUSDm", t("2026-12-10T18:00:00"), t("2026-12-10T23:00:00"), "H1")
    assert result.state == "unknown"
    assert result.revision == "unknown"

    class UnknownMt5:
        def classify_gap(self, symbol, start, end, timeframe, **options):
            return CalendarObservation(state="unknown", effective_from=start, effective_until=end,
                                       source="mt5", revision="unknown", reason="schedule_unavailable")
    result = CalendarEvidenceComposer(UnknownMt5(), composer.broker_calendar).classify_gap(
        "XAUUSDm", t("2026-12-24T18:00:00"), t("2026-12-24T23:00:00"), "H1")
    assert (result.state, result.revision) == ("unknown", "unknown")


def test_gap_outside_coverage_keeps_the_mt5_answer_and_is_never_closed_by_exception(tmp_path, clock):
    composer, _ = _composer(tmp_path, clock, _document(
        _entry(closed_from="2026-12-15T00:00:00Z", closed_until="2026-12-15T21:58:00Z"),
        coverage={"from": "2026-12-15", "until": "2027-01-31"}))
    # The gap starts before coverage.from; the exception alone would cover it.
    result = composer.classify_gap("XAUUSDm", t("2026-12-14T23:00:00"), t("2026-12-15T23:00:00"), "H1")
    assert result.state == "open"
    assert result.revision == "rev-winter+exc:out-of-coverage"
    inside = composer.classify_gap("XAUUSDm", t("2026-12-15T00:00:00"), t("2026-12-15T23:00:00"), "H1")
    assert inside.state == "closed"


def test_expired_coverage_is_out_of_coverage(tmp_path, clock):
    composer, _ = _composer(tmp_path, clock, _document(
        _entry(), coverage={"from": "2026-12-14", "until": "2026-12-26"}))
    result = composer.classify_gap("XAUUSDm", t("2026-12-27T10:00:00"), t("2026-12-27T12:00:00"), "H1")
    assert result.revision == "rev-winter+exc:out-of-coverage"


def _invalid_documents():
    notice_missing = _entry()
    notice_missing["evidence"] = []
    no_approver = _entry()
    del no_approver["approved_by"]
    yield "missing evidence", _document(notice_missing)
    yield "missing approved_by", _document(no_approver)
    yield "reversed interval", _document(_entry(closed_from="2026-12-24T22:00:00Z",
                                                closed_until="2026-12-24T19:00:00Z"))
    yield "overlap", _document(_entry(), _entry("second", closed_from="2026-12-24T21:00:00Z",
                                                closed_until="2026-12-24T23:00:00Z"))
    yield "outside coverage", _document(_entry(closed_from="2027-02-01T00:00:00Z",
                                               closed_until="2027-02-01T05:00:00Z"))
    yield "local time", _document(_entry(closed_from="2026-12-24T19:00:00+01:00"))
    yield "unknown key", _document(_entry(rule="every christmas"))
    yield "unknown kind", _document(_entry(kind="weekend"))
    yield "observation evidence", _document(_entry(evidence=[_notice(type="observed_bar_shape")]))
    yield "notice digest", _document(_entry(evidence=[_notice(copy_sha256="0" * 64)]))
    yield "notice outside folder", _document(_entry(evidence=[_notice(copy="../secret.txt")]))
    yield "list kind", _document(_entry(kind=["closure"]))
    yield "mapping kind", _document(_entry(kind={"closure": True}))
    yield "list notice type", _document(_entry(evidence=[_notice(type=["broker_notice"])]))
    yield "notice missing", _document(_entry(evidence=[_notice(copy="notices/missing.txt")]))
    yield "coverage too far ahead", _document(coverage={"from": "2026-12-14", "until": "2027-03-31"})
    yield "timezone", _document(timezone="Europe/Athens")
    yield "schema", _document(schema=2)
    yield "duplicate id", _document(_entry(), _entry(symbols=("EURUSDm",)))


@pytest.mark.parametrize("name,document", list(_invalid_documents()), ids=lambda v: v if isinstance(v, str) else "")
def test_invalid_file_makes_every_gap_unknown(tmp_path, clock, name, document):
    composer, _ = _composer(tmp_path, clock, document)
    for left, right in (("2026-12-22T21:00:00", "2026-12-22T23:00:00"),   # daily break
                        ("2026-12-22T10:00:00", "2026-12-22T12:00:00")):  # in session
        result = composer.classify_gap("XAUUSDm", t(left), t(right), "H1")
        assert (result.state, result.revision) == ("unknown", "unknown"), name
    assert composer.current_session("XAUUSDm") is None


def test_sha_mismatch_and_bad_yaml_and_missing_file_are_invalid(tmp_path, clock):
    composer, _ = _composer(tmp_path, clock, sha="f" * 64)
    assert composer.classify_gap("XAUUSDm", t("2026-12-22T21:00:00"), t("2026-12-22T23:00:00"), "H1").state == "unknown"
    assert "sha256" in composer.broker_calendar.error
    (tmp_path / "bad").mkdir()
    bad, _ = _composer(tmp_path / "bad", clock, raw="schema: [1\n")
    assert bad.classify_gap("XAUUSDm", t("2026-12-22T21:00:00"), t("2026-12-22T23:00:00"), "H1").state == "unknown"
    missing = BrokerExceptionCalendar(tmp_path / "nope.yaml", "a" * 64, clock=clock)
    assert missing.revision == "unknown" and "not readable" in missing.error


def test_yaml_timestamps_are_read_literally(tmp_path):
    """Unquoted YAML timestamps stay strings, so only the exact UTC spelling passes."""
    (tmp_path / "notices").mkdir()
    (tmp_path / "notices" / "synthetic.txt").write_bytes(NOTICE)
    raw = yaml.safe_dump(_document(_entry()), sort_keys=False).replace(
        "'2026-12-24T19:00:00Z'", "2026-12-24T19:00:00Z")
    assert "closed_from: 2026-12-24T19:00:00Z" in raw
    parsed = parse_exceptions(raw.encode(), tmp_path)
    assert parsed.exceptions[0].closed_from == t("2026-12-24T19:00:00")
    for spelling in ("2026-12-24 19:00:00", "2026-12-24T19:00:00", "2026-12-24T20:00:00+01:00"):
        with pytest.raises(BrokerExceptionsError):
            parse_exceptions(raw.replace("2026-12-24T19:00:00Z", spelling).encode(), tmp_path)


def test_server_mismatch_is_unknown(tmp_path, clock):
    composer, _ = _composer(tmp_path, clock, server="Other-Server")
    result = composer.classify_gap("XAUUSDm", t("2026-12-22T21:00:00"), t("2026-12-22T23:00:00"), "H1")
    assert result.state == "unknown"
    assert "schedule_server_mismatch" in result.reason
    assert composer.current_session("XAUUSDm") is None


def test_current_session_during_and_outside_an_exception(tmp_path, clock):
    composer, digest = _composer(tmp_path, clock)
    clock.now = t("2026-12-24T20:00:00")
    during = composer.current_session("XAUUSDm")
    assert (during.state, during.reason) == ("closed", "holiday:2026-12-24-early-close-xau")
    assert during.revision == f"rev-winter+exc:{digest[:12]}"
    clock.now = t("2026-12-24T12:00:00")
    before = composer.current_session("XAUUSDm")
    assert (before.state, before.reason) == ("open", "current_quote_session")
    assert before.revision == f"rev-winter+exc:{digest[:12]}"
    # BTC is not listed in the entry: it stays open (24/7) during the exception.
    clock.now = t("2026-12-24T20:00:00")
    assert composer.current_session("BTC").state == "open"
    # After coverage ends the MT5 answer stays, marked out-of-coverage.
    clock.now = t("2027-02-03T12:00:00")
    late = composer.current_session("XAUUSDm")
    assert late.state == "open" and late.revision.endswith("+exc:out-of-coverage")


def test_derived_revision_entries_are_held_but_validated(tmp_path, clock):
    derived = {
        "id": "2026-summer-xau", "kind": "derived_revision", "symbols": ["XAUUSDm"],
        "base_revision": "rev-winter", "shift_seconds": -3600,
        "valid_from": "2026-03-08T07:00:00Z", "valid_until": "2026-11-01T06:00:00Z",
        "tzdata": {"zone": "America/New_York", "version": "2026a"},
        "evidence": [{"type": "bar_shape_proof", "series": "XAUUSDm|H1",
                      "proof_id": "abc", "bars_digest": "sha256:def"}],
        "approved_by": "operator", "approved_at": "2026-12-20",
    }
    composer, _ = _composer(tmp_path, clock, _document(_entry(), derived_revisions=[derived]))
    # Valid and ignored by the classifier: a summer-period gap is still unknown.
    assert composer.broker_calendar.server == SERVER
    assert composer.classify_gap("XAUUSDm", t("2026-07-01T20:00:00"), t("2026-07-01T22:00:00"), "H1").state == "unknown"
    broken = copy.deepcopy(derived)
    del broken["tzdata"]
    (tmp_path / "b").mkdir()
    bad, _ = _composer(tmp_path / "b", clock, _document(_entry(), derived_revisions=[broken]))
    assert bad.broker_calendar.server is None


def test_calendar_from_mapping_builds_the_exceptions_source(tmp_path):
    path, digest = _write(tmp_path, _document())
    calendar = calendar_from_mapping({"enabled": True, "kind": "broker_exceptions",
                                      "path": "broker-exceptions.yaml", "sha256": digest},
                                     config_dir=tmp_path)
    assert isinstance(calendar, BrokerExceptionCalendar)
    assert calendar.revision == f"exc:{digest[:12]}"
    assert isinstance(calendar_from_mapping({"enabled": True, "kind": "broker_exceptions"}), UnknownCalendar)


def test_shipped_file_matches_settings_and_has_no_invented_entries():
    """The repository file is valid, bound to settings, and holds no entries."""
    from service.config import load_settings
    raw = load_settings(Path(__file__).parents[2] / "config" / "settings.yaml").history_service.calendar
    calendar = calendar_from_mapping(raw)
    assert isinstance(calendar, BrokerExceptionCalendar)
    assert calendar.error == ""
    assert calendar.server == SERVER
    parsed = parse_exceptions(calendar.path.read_bytes(), calendar.path.parent)
    assert parsed.exceptions == ()


def test_legacy_rule_adapter_still_conflicts_and_is_for_tests_only(tmp_path, clock):
    composer, _ = _composer(tmp_path, clock)
    legacy = BrokerSessionCalendarAdapter(source="legacy", revision="r")
    result = CalendarEvidenceComposer(composer.mt5_sessions, legacy).classify_gap(
        "XAUUSDm", t("2026-12-18T21:00:00"), t("2026-12-20T23:00:00"), "H1")
    # Section 1 of the design: the legacy adapter says "open" for a weekend
    # gap that crosses days, so the old composer rule reports a conflict.
    assert result.state == "unknown"


def test_source_without_issue_191_options_fails_closed(tmp_path, clock):
    composer, _ = _composer(tmp_path, clock)

    class OldSource:
        def classify_gap(self, symbol, start, end, timeframe):
            return CalendarObservation(state="closed", effective_from=start, effective_until=end,
                                       source="old", revision="r", reason="weekend")
    result = CalendarEvidenceComposer(OldSource(), composer.broker_calendar).classify_gap(
        "XAUUSDm", t("2026-12-22T21:00:00"), t("2026-12-22T23:00:00"), "H1")
    assert result.state == "unknown"
    # The MT5 adapter does not fall back to a classifier that ignores options.
    plain = MT5SessionCalendarAdapter(session_provider=lambda symbol, start, end, timeframe: None)
    assert plain.classify_gap("XAUUSDm", t("2026-12-22T21:00:00"), t("2026-12-22T23:00:00"), "H1",
                              expected_server=SERVER).state == "unknown"


def test_notice_copy_must_be_inside_the_notices_folder(tmp_path, clock):
    """A sibling file (for example the exceptions file itself) is not a notice."""
    for index, copy_path in enumerate(("sibling.txt", "notices/../sibling.txt",
                                       "broker-exceptions.yaml", "notices")):
        case = tmp_path / f"case{index}"
        case.mkdir()
        (case / "sibling.txt").write_bytes(NOTICE)
        composer, _ = _composer(case, clock, _document(_entry(evidence=[_notice(copy=copy_path)])))
        assert composer.broker_calendar.server is None, copy_path
        assert "inside notices/" in composer.broker_calendar.error, copy_path


@pytest.mark.parametrize("kind", [["closure"], {"closure": True}, 7])
def test_non_string_kind_fails_closed_instead_of_raising(tmp_path, clock, kind):
    composer, _ = _composer(tmp_path, clock, _document(_entry(kind=kind)))
    result = composer.classify_gap("XAUUSDm", t("2026-12-22T21:00:00"), t("2026-12-22T23:00:00"), "H1")
    assert (result.state, result.revision) == ("unknown", "unknown")
    assert "kind" in composer.broker_calendar.error
