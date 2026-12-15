"""Issue 194: operator-attested derived summer schedule in the exceptions file."""
import copy
import hashlib
from datetime import datetime, timedelta, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

import pytest
import yaml

from service.infrastructure.mt5.broker_exceptions import (
    BrokerExceptionCalendar,
    parse_exceptions,
)
from service.infrastructure.mt5.calendar_composer import CalendarEvidenceComposer
from service.infrastructure.mt5.derived_schedule import (
    derived_proof_id,
    piecewise_sessions,
    summarize,
    week_report,
)
from service.infrastructure.mt5.mt5_session_calendar import MT5SessionCalendarAdapter
from service.infrastructure.mt5.quote_session_calendar import (
    QuoteScheduleSessionProvider,
    QuoteScheduleWindowStore,
)
from service.infrastructure.mt5.retro_schedule import RetroWindowStore, proof_id as retro_proof_id
from service.tests.unit.test_broker_exceptions import (
    SERVER,
    XAU_SESSIONS,
    Clock,
    _document,
    _entry,
    _schedule,
    _write,
    t,
)

UTC = timezone.utc
TZ = "2026a"
VALID_FROM = "2026-03-08T07:00:00Z"
VALID_UNTIL = "2026-11-01T06:00:00Z"
DIGEST = "sha256:" + "ab" * 32
ENTRY_ID = "2026-summer-xau"


def _proof(series="XAUUSDm|H1", proven_from=VALID_FROM, proven_until=VALID_UNTIL,
           failed_weeks=(), base_revision="rev-winter", shift=-3600, **overrides):
    item = {"type": "bar_shape_proof", "series": series, "bars_digest": DIGEST,
            "proven_from": proven_from, "proven_until": proven_until,
            "failed_weeks": list(failed_weeks)}
    item["proof_id"] = derived_proof_id(
        series=series, base_revision=base_revision, shift_seconds=shift,
        proven_from=proven_from, proven_until=proven_until,
        failed_weeks=list(failed_weeks), bars_digest=DIGEST)
    item.update(overrides)
    return item


def _derived(evidence=None, **overrides):
    item = {"id": ENTRY_ID, "kind": "derived_revision", "symbols": ["XAUUSDm"],
            "base_revision": "rev-winter", "shift_seconds": -3600,
            "valid_from": VALID_FROM, "valid_until": VALID_UNTIL,
            "tzdata": {"zone": "America/New_York", "version": TZ},
            "evidence": evidence if evidence is not None else [_proof()],
            "approved_by": "operator", "approved_at": "2026-12-15"}
    item.update(overrides)
    return item


def _build(tmp_path, derived=(), *, tz=TZ, revision="rev-winter", retro=False):
    tmp_path.mkdir(parents=True, exist_ok=True)
    clock = Clock(t("2026-12-28T12:00:00"))
    document = _document(_entry(), derived_revisions=list(derived)) if derived else _document(_entry())
    path, digest = _write(tmp_path, document)
    exceptions = BrokerExceptionCalendar(path, digest, clock=clock, tz_version=lambda: tz)
    schedules = {"XAUUSDm": _schedule("XAUUSDm", XAU_SESSIONS, SERVER, revision)}
    store = QuoteScheduleWindowStore(tmp_path / "windows.json")
    retro_store = RetroWindowStore(tmp_path / "retro.json")
    provider = QuoteScheduleSessionProvider(lambda symbol: schedules.get(symbol), store, clock=clock,
                                            fetch_ttl_seconds=0, retro_store=retro_store)
    now, cursor = clock.now, t("2026-12-14T00:00:00")
    while cursor <= now:
        clock.now = cursor
        store.observe(SERVER, "XAUUSDm", revision, cursor)
        cursor += timedelta(hours=1)
    clock.now = now
    if retro:
        # The issue 190 proof of the base revision, from the 2026-11-01 change.
        record = {"revision": revision, "valid_from": VALID_UNTIL, "valid_until": "2026-12-14T00:00:00Z",
                  "basis": "bar_shape",
                  "change_point": {"source": "iana-tzdata", "version": TZ,
                                   "zone": "America/New_York", "at": VALID_UNTIL},
                  "proof": {"weeks": 6, "first_mismatch": None, "bars_digest": DIGEST}}
        record["proof_id"] = retro_proof_id(record)
        for timeframe in ("H1", "M5"):
            assert retro_store.put(SERVER, "XAUUSDm", timeframe, record)
    adapter = MT5SessionCalendarAdapter(session_provider=provider)
    return CalendarEvidenceComposer(adapter, exceptions), digest


# Summer XAUUSDm H1 gap of the daily break: last bar 20:00, next bar 22:00.
SUMMER_BREAK = (t("2026-07-01T20:00:00"), t("2026-07-01T22:00:00"))


def test_summer_break_is_closed_by_an_attested_entry(tmp_path):
    composer, digest = _build(tmp_path, [_derived()])
    result = composer.classify_gap("XAUUSDm", *SUMMER_BREAK, "H1")
    assert (result.state, result.reason) == ("closed", "weekly_quote_session_break")
    assert result.revision == f"rev-winter@derived:{ENTRY_ID}+exc:out-of-coverage"
    assert result.source == "mt5:mql5-session+derived:operator-attested+broker:exceptions"
    # Summer weekend: last bar Fri 20:00, next bar Sun 22:00.
    weekend = composer.classify_gap("XAUUSDm", t("2026-07-10T20:00:00"), t("2026-07-12T22:00:00"), "H1")
    assert weekend.state == "closed"


def test_summer_rule_is_strict_both_ways(tmp_path):
    composer, _ = _build(tmp_path, [_derived()])
    # The winter break shape (missing 22:00) touches the summer session.
    winter_shape = composer.classify_gap("XAUUSDm", t("2026-07-01T21:00:00"), t("2026-07-01T23:00:00"), "H1")
    assert (winter_shape.state, winter_shape.reason) == ("open", "scheduled_quote_session")
    # An in-session gap stays open (cache_backfill_gap), never closed.
    inside = composer.classify_gap("XAUUSDm", t("2026-07-01T10:00:00"), t("2026-07-01T13:00:00"), "H1")
    assert inside.state == "open"


def test_without_an_entry_the_summer_gap_stays_unknown(tmp_path):
    composer, _ = _build(tmp_path)
    result = composer.classify_gap("XAUUSDm", *SUMMER_BREAK, "H1")
    assert (result.state, result.revision) == ("unknown", "unknown")
    assert "outside_observed_schedule_window" in result.reason


@pytest.mark.parametrize("mutate", [
    lambda d: d["evidence"][0].update(proof_id="0" * 64),                      # proof edited by hand
    lambda d: d["evidence"][0].update(proven_until="2026-11-08T06:00:00Z"),     # proof outside validity
    lambda d: d["evidence"][0].update(failed_weeks=["2026-03-10T07:00:00Z"]),   # not a proof week start
    lambda d: d["evidence"][0].update(series="EURUSDm|H1"),                     # proof of another symbol
    lambda d: d["evidence"][0].update(series="XAUUSDm|D1"),                     # D1 has no own proof
    lambda d: d["evidence"][0].update(bars_digest="abc"),
    lambda d: d.update(symbols=["XAUUSDm", "EURUSDm"]),                         # one base revision only
    lambda d: d.update(shift_seconds=0),
    lambda d: d.update(shift_seconds=86400),
    lambda d: d.pop("tzdata"),
    lambda d: d.pop("approved_by"),
    lambda d: d.update(evidence=[]),
    lambda d: d.update(evidence=[_proof(), _proof()]),                          # series twice
])
def test_malformed_entry_invalidates_the_whole_file(tmp_path, mutate):
    entry = _derived()
    mutate(entry)
    composer, _ = _build(tmp_path, [entry])
    assert composer.broker_calendar.server is None
    result = composer.classify_gap("XAUUSDm", *SUMMER_BREAK, "H1")
    assert (result.state, result.revision) == ("unknown", "unknown")


def test_overlapping_entries_of_one_symbol_are_invalid(tmp_path):
    second = _derived(id="2026-summer-xau-b")
    composer, _ = _build(tmp_path, [_derived(), second])
    assert composer.broker_calendar.server is None


@pytest.mark.parametrize("tz, entry, needle", [
    (None, _derived(), "tzdata version unknown"),
    ("2026f", _derived(), "is not the attested"),
    (TZ, _derived(shift_seconds=3600, evidence=[_proof(shift=3600)]), "offset step"),
    (TZ, _derived(valid_from="2026-03-09T07:00:00Z",
                  evidence=[_proof(proven_from="2026-03-09T07:00:00Z")]), "previous tzdata transition"),
    (TZ, _derived(valid_until="2026-11-02T06:00:00Z"), "not a tzdata transition"),
    (TZ, _derived(tzdata={"zone": "Europe/London", "version": TZ}), "transition"),
])
def test_entry_that_disagrees_with_tzdata_stays_unknown(tmp_path, tz, entry, needle):
    composer, _ = _build(tmp_path, [entry], tz=tz)
    # Only the derived entry is disabled; the holiday exceptions stay valid.
    assert composer.broker_calendar.server == SERVER
    result = composer.classify_gap("XAUUSDm", *SUMMER_BREAK, "H1")
    assert result.state == "unknown"
    assert needle in result.reason


def test_gap_outside_the_proof_stays_unknown(tmp_path):
    entry = _derived(evidence=[_proof(proven_from="2026-03-15T07:00:00Z",
                                      failed_weeks=["2026-06-28T07:00:00Z"])])
    composer, _ = _build(tmp_path, [entry])
    before_proof = composer.classify_gap("XAUUSDm", t("2026-03-11T20:00:00"), t("2026-03-11T22:00:00"), "H1")
    assert (before_proof.state, before_proof.reason.split(": ")[-1]) == ("unknown", "outside_derived_proof")
    failed_week = composer.classify_gap("XAUUSDm", *SUMMER_BREAK, "H1")
    assert failed_week.state == "unknown" and "derived_proof_week_failed" in failed_week.reason
    later = composer.classify_gap("XAUUSDm", t("2026-07-08T20:00:00"), t("2026-07-08T22:00:00"), "H1")
    assert later.state == "closed"
    # M5 has no proof in this entry; D1 uses the H1 proof (issue 190 rule).
    m5 = composer.classify_gap("XAUUSDm", t("2026-07-08T20:55:00"), t("2026-07-08T22:00:00"), "M5")
    assert m5.state == "unknown" and "no M5 proof" in m5.reason
    d1 = composer.classify_gap("XAUUSDm", t("2026-07-10T00:00:00"), t("2026-07-13T00:00:00"), "D1")
    assert d1.revision.startswith(f"rev-winter@derived:{ENTRY_ID}")


def test_other_base_revision_stays_unknown(tmp_path):
    composer, _ = _build(tmp_path, [_derived()], revision="rev-other")
    result = composer.classify_gap("XAUUSDm", *SUMMER_BREAK, "H1")
    assert result.state == "unknown" and "derived_base_revision_mismatch" in result.reason


def test_gap_across_the_dst_end_needs_the_base_proof(tmp_path):
    # Fri 2026-10-30 summer close (last bar 20:00) -> Sun 2026-11-01 winter
    # reopen (first bar 23:00). Each side is judged by its own schedule.
    gap = (t("2026-10-30T20:00:00"), t("2026-11-01T23:00:00"))
    without, _ = _build(tmp_path / "a", [_derived()])
    assert without.classify_gap("XAUUSDm", *gap, "H1").state == "unknown"
    composer, _ = _build(tmp_path / "b", [_derived()], retro=True)
    result = composer.classify_gap("XAUUSDm", *gap, "H1")
    assert result.state == "closed"
    assert result.revision.startswith(f"rev-winter@derived:{ENTRY_ID}@retro:")
    # A first bar at the summer reopen (22:00) means a session was missed.
    early = composer.classify_gap("XAUUSDm", t("2026-10-30T20:00:00"), t("2026-11-02T00:00:00"), "H1")
    assert early.state == "open"
    # The DST start weekend has no proven schedule before 2026-03-08 07:00.
    march = composer.classify_gap("XAUUSDm", t("2026-03-06T21:00:00"), t("2026-03-08T22:00:00"), "H1")
    assert march.state == "unknown"


# ---------------------------------------------------------------------------
# Pure proof functions
# ---------------------------------------------------------------------------

def _bars(sessions, lower, upper, step):
    times = []
    for value in range(lower - lower % step, upper, step):
        if any(o < value + step and value < c for o, c in sessions):
            times.append(value)
    return times


def test_week_report_accepts_the_shift_and_rejects_the_base():
    zone = ZoneInfo("UTC")
    lower, upper = t("2026-07-05T07:00:00"), t("2026-07-26T07:00:00")
    cut = t("2026-11-01T06:00:00")
    summer = piecewise_sessions(lower, upper, XAU_SESSIONS, zone, -3600, cut)
    winter = piecewise_sessions(lower, upper, XAU_SESSIONS, zone, 0, cut)
    lo, hi = int(lower.timestamp()), int(upper.timestamp())
    times = _bars(summer, lo - 86400, hi + 86400, 3600)
    assert all(r["passed"] for r in week_report(times, 3600, summer, lo, hi))
    assert not any(r["passed"] for r in week_report(times, 3600, winter, lo, hi))


def test_week_report_tolerates_one_holiday_edge_but_not_a_hole():
    zone = ZoneInfo("UTC")
    lower, upper = t("2026-07-05T07:00:00"), t("2026-07-12T07:00:00")
    summer = piecewise_sessions(lower, upper, XAU_SESSIONS, zone, -3600, t("2026-11-01T06:00:00"))
    lo, hi = int(lower.timestamp()), int(upper.timestamp())
    times = _bars(summer, lo - 86400, hi + 86400, 3600)
    # Early close on Fri 2026-07-10 at 17:00: one inexact break out of five.
    early = [v for v in times if not t("2026-07-10T17:00:00").timestamp() <= v < t("2026-07-10T21:00:00").timestamp()]
    (week,) = week_report(early, 3600, summer, lo, hi)
    assert week["passed"] and week["exact"] == 4
    # A whole trading day without bars fails the week.
    hole = [v for v in times if not t("2026-07-08T00:00:00").timestamp() <= v < t("2026-07-09T00:00:00").timestamp()]
    (week,) = week_report(hole, 3600, summer, lo, hi)
    assert not week["passed"] and week["holes"]
    assert summarize([week])["failed_weeks"] == ["2026-07-05T07:00:00Z"]
    # A bar inside a scheduled break is a contradiction.
    extra = sorted(times + [int(t("2026-07-07T21:00:00").timestamp())])
    (week,) = week_report(extra, 3600, summer, lo, hi)
    assert not week["passed"] and week["contradictions"]


def test_piecewise_sessions_switch_at_the_cut():
    zone = ZoneInfo("UTC")
    cut = t("2026-11-01T06:00:00")
    pieces = piecewise_sessions(t("2026-10-29T00:00:00"), t("2026-11-03T00:00:00"), XAU_SESSIONS, zone, -3600, cut)
    closes = {datetime.fromtimestamp(c, tz=UTC) for _, c in pieces}
    opens = {datetime.fromtimestamp(o, tz=UTC) for o, _ in pieces}
    assert t("2026-10-30T20:58:00") in closes  # summer Friday close
    assert t("2026-11-01T23:01:00") in opens   # winter Sunday reopen
    assert t("2026-11-02T21:58:00") in closes  # winter Monday break


# ---------------------------------------------------------------------------
# The shipped entries
# ---------------------------------------------------------------------------

def test_shipped_derived_entries_are_well_formed():
    path = Path(__file__).parents[2] / "config" / "calendar" / "broker-exceptions.yaml"
    parsed = parse_exceptions(path.read_bytes(), path.parent)
    assert {entry.symbol for entry in parsed.derived} == {"XAUUSDm", "EURUSDm", "GBPUSDm"}
    for entry in parsed.derived:
        assert entry.shift_seconds == -3600
        assert (entry.valid_from, entry.valid_until) == (t("2026-03-08T07:00:00"), t("2026-11-01T06:00:00"))
        assert entry.tz_zone == "America/New_York"
        assert {proof.timeframe for proof in entry.proofs} == {"M5", "M15", "H1"}
