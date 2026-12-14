"""Issue 190: retroactive schedule windows proven from bar shape."""
from datetime import datetime, timedelta, timezone

import pandas as pd
import pytest

from service.infrastructure.mt5.calendar import UnconfiguredCalendar
from service.infrastructure.mt5.calendar_composer import CalendarEvidenceComposer
from service.infrastructure.mt5.mt5_session_calendar import MT5SessionCalendarAdapter
from service.infrastructure.mt5.quote_session_calendar import (
    QuoteScheduleSessionProvider,
    QuoteScheduleWindowStore,
)
from service.infrastructure.mt5.retro_schedule import (
    RetroWindowProver,
    RetroWindowStore,
    latest_transition,
    proof_id,
    prove_window,
    merged_sessions,
    tzdata_version,
)

UTC = timezone.utc
SERVER = "Exness-MT5Trial5"
STEP = {"M5": 300, "M15": 900, "H1": 3600, "D1": 86400}

# Exported winter schedules (server clock UTC). Python weekday: Monday=0.
XAU_WINTER = (
    [{"weekday": 6, "start": 82860, "end": 86400}]
    + [s for day in range(4) for s in (
        {"weekday": day, "start": 0, "end": 79080},
        {"weekday": day, "start": 82800, "end": 86400},
    )]
    + [{"weekday": 4, "start": 0, "end": 79080}]
)
EUR_WINTER = (
    [{"weekday": 6, "start": 79500, "end": 86400}]
    + [{"weekday": d, "start": 0, "end": 86400} for d in range(4)]
    + [{"weekday": 4, "start": 0, "end": 79140}]
)
CAP = datetime(2026, 11, 1, 6, 0, tzinfo=UTC)          # US DST ends
ANCHOR = datetime(2026, 12, 12, 16, 13, 8, tzinfo=UTC)  # first_seen of the winter revision
NOW = datetime(2026, 12, 14, 12, 0, tzinfo=UTC)


def t(text):
    return datetime.fromisoformat(text).replace(tzinfo=UTC)


def _sessions_utc(sessions, lower, upper, shift=0):
    return [(o + shift, c + shift) for o, c in merged_sessions(lower, upper, sessions, UTC)]


def synthetic_bars(sessions, timeframe, start, end, *, summer_until=CAP, drop=(), extra=()):
    """Bars at every slot that overlaps a session (the section 1 shapes).

    Before ``summer_until`` the schedule is the winter one shifted by -1 h,
    as seen in 2026-03-08 .. 10-30. ``drop`` removes slots; ``extra`` adds.
    """
    step = STEP[timeframe]
    lower, upper = int(start.timestamp()), int(end.timestamp())
    winter = _sessions_utc(sessions, start, end)
    summer = _sessions_utc(sessions, start - timedelta(days=2), end, shift=-3600)
    switch = int(summer_until.timestamp())
    times = []
    slot = lower - lower % step
    while slot < upper:
        active = summer if slot < switch else winter
        if any(o < slot + step and slot < c for o, c in active):
            times.append(slot)
        slot += step
    times = sorted((set(times) - {int(x.timestamp()) for x in drop}) | {int(x.timestamp()) for x in extra})
    stamps = pd.to_datetime(times, unit="s", utc=True)
    return pd.DataFrame({"time": stamps, "open": 1.0, "high": 1.0, "low": 1.0, "close": 1.0})


def _schedule(symbol="XAUUSDm", sessions=XAU_WINTER, revision="rev-winter", server=SERVER):
    return {"state": "known", "symbol": symbol, "server": server, "timezone": "UTC",
            "sessions": sessions, "source": "mt5:mql5-session", "revision": revision}


class Harness:
    def __init__(self, tmp_path, schedules=None, *, version="2026a", first_seen=ANCHOR):
        self.now = NOW
        self.schedules = schedules or {"XAUUSDm": _schedule()}
        self.windows = QuoteScheduleWindowStore(tmp_path / "windows.json", max_silence=timedelta(days=30))
        for symbol, schedule in self.schedules.items():
            self.windows.observe(schedule["server"], symbol, schedule["revision"], first_seen)
            self.windows.observe(schedule["server"], symbol, schedule["revision"], NOW)
        self.retro = RetroWindowStore(tmp_path / "retro.json")
        self.provider = QuoteScheduleSessionProvider(
            lambda symbol: self.schedules.get(symbol), self.windows, clock=lambda: self.now,
            fetch_ttl_seconds=0, retro_store=self.retro)
        self.prover = RetroWindowProver(self.provider.schedule, self.windows, self.retro,
                                        clock=lambda: self.now, tz_version=lambda: version)

    def classify(self, left, right, timeframe="H1", symbol="XAUUSDm"):
        return self.provider(symbol, t(left), t(right), timeframe)


def _xau(timeframe="H1", **kwargs):
    return synthetic_bars(XAU_WINTER, timeframe, t("2026-09-01T00:00:00"), NOW, **kwargs)


def test_latest_transition_and_tzdata_version():
    assert latest_transition(ANCHOR) == CAP
    assert latest_transition(t("2026-06-01T00:00:00")) == t("2026-03-08T07:00:00")
    assert latest_transition(CAP) == CAP
    assert isinstance(tzdata_version(), (str, type(None)))


@pytest.mark.parametrize("timeframe", ["H1", "M15", "M5"])
def test_matching_weeks_reach_exactly_the_dst_cap(tmp_path, timeframe):
    h = Harness(tmp_path)
    record = h.prover.update("XAUUSDm", timeframe, _xau(timeframe))
    assert record["valid_from"] == "2026-11-01T06:00:00Z"
    assert record["valid_until"] == "2026-12-12T16:13:08Z"
    assert record["change_point"] == {"source": "iana-tzdata", "version": "2026a",
                                      "zone": "America/New_York", "at": "2026-11-01T06:00:00Z"}
    assert record["proof"]["weeks"] == 6 and record["proof"]["first_mismatch"] is None
    assert record["proof_id"] == proof_id(record)
    assert record["proof"]["bars_digest"].startswith("sha256:")


def test_retro_classification_uses_the_same_rule_and_marks_the_revision(tmp_path):
    h = Harness(tmp_path)
    record = h.prover.update("XAUUSDm", "H1", _xau())
    daily = h.classify("2026-11-10T21:00:00", "2026-11-10T23:00:00")
    assert (daily.state, daily.reason) == ("closed", "weekly_quote_session_break")
    assert daily.source == "mt5:mql5-session+retro:bar-shape"
    assert daily.revision == f"rev-winter@retro:{record['proof_id'][:12]}"
    weekend = h.classify("2026-11-06T21:00:00", "2026-11-08T23:00:00")
    assert weekend.state == "closed"
    # A gap that crosses first_seen is covered by retro + observation.
    across = h.classify("2026-12-11T21:00:00", "2026-12-13T23:00:00")
    assert across.state == "closed" and "@retro:" in across.revision
    # Inside the observed segment the answer is unchanged.
    observed = h.classify("2026-12-14T09:00:00", "2026-12-14T11:00:00")
    assert observed.revision == "rev-winter" and observed.state == "open"


def test_gap_crossing_valid_from_is_unknown(tmp_path):
    h = Harness(tmp_path)
    h.prover.update("XAUUSDm", "H1", _xau())
    # Summer Friday close (21:00 bar is missing) to the winter Sunday reopen.
    result = h.classify("2026-10-30T20:00:00", "2026-11-01T23:00:00")
    assert (result.state, result.reason) == ("unknown", "outside_observed_schedule_window")


def test_summer_shape_week_stops_the_walk(tmp_path):
    h = Harness(tmp_path)
    # The schedule moved one hour on 2026-11-22 instead of 11-01: the weeks
    # before show the summer shape (bars inside the winter break).
    record = h.prover.update("XAUUSDm", "H1", _xau(summer_until=t("2026-11-22T06:00:00")))
    assert record["valid_from"] > "2026-11-15"
    assert record["proof"]["first_mismatch"] is not None
    assert h.classify("2026-11-10T21:00:00", "2026-11-10T23:00:00").state == "unknown"


def test_a_shape_match_before_the_cap_does_not_extend_the_window(tmp_path):
    h = Harness(tmp_path)
    # Winter shape all the way back: the cap still bounds the window.
    record = h.prover.update("XAUUSDm", "H1", _xau(summer_until=t("2026-09-01T00:00:00")))
    assert record["valid_from"] == "2026-11-01T06:00:00Z"


def test_bars_inside_a_scheduled_break_stop_the_walk(tmp_path):
    h = Harness(tmp_path)
    record = h.prover.update("XAUUSDm", "H1", _xau(extra=[t("2026-11-18T22:00:00")]))
    assert record["valid_from"] >= "2026-11-21"
    assert record["proof"]["first_mismatch"] == "2026-11-18T22:00:00Z"


def test_a_missing_trading_day_stops_the_walk(tmp_path):
    h = Harness(tmp_path)
    day = [t("2026-11-17T00:00:00") + timedelta(hours=i) for i in range(24)]
    record = h.prover.update("XAUUSDm", "H1", _xau(drop=day))
    assert record["valid_from"] >= "2026-11-21"
    assert record["proof"]["first_mismatch"] == "2026-11-17T00:00:00Z"


def test_wider_break_every_day_stops_the_walk(tmp_path):
    # The other shift direction: no bar inside the break, but the bar before
    # every daily break is missing (the real break is wider than R's).
    h = Harness(tmp_path)
    days = [t("2026-11-16T21:00:00") + timedelta(days=i) for i in range(4)]
    days += [t("2026-11-20T21:00:00")]
    record = h.prover.update("XAUUSDm", "H1", _xau(drop=days))
    assert record["valid_from"] >= "2026-11-21"


def test_early_close_inside_a_session_does_not_stop_the_walk_and_stays_open(tmp_path):
    # Thanksgiving shape: Thu 20:00 -> 23:00 and Fri 20:00 -> Sun 23:00.
    h = Harness(tmp_path)
    drop = [t("2026-11-26T20:00:00"), t("2026-11-26T21:00:00"),
            t("2026-11-27T20:00:00"), t("2026-11-27T21:00:00")]
    record = h.prover.update("XAUUSDm", "H1", _xau(drop=drop))
    assert record["valid_from"] == "2026-11-01T06:00:00Z"
    holiday = h.classify("2026-11-26T19:00:00", "2026-11-26T23:00:00")
    assert (holiday.state, holiday.reason) == ("open", "scheduled_quote_session")


def test_changed_bars_recompute_the_proof_and_a_failed_proof_removes_it(tmp_path):
    h = Harness(tmp_path)
    first = h.prover.update("XAUUSDm", "H1", _xau())
    assert h.prover.update("XAUUSDm", "H1", _xau())["proof_id"] == first["proof_id"]
    rewritten = _xau()
    rewritten.loc[rewritten["time"] == pd.Timestamp("2026-11-10T10:00:00Z"), "close"] = 2.0
    second = h.prover.update("XAUUSDm", "H1", rewritten)
    assert second["proof"]["bars_digest"] != first["proof"]["bars_digest"]
    assert second["proof_id"] != first["proof_id"]
    # A backfill puts a bar inside the break right after first_seen's week.
    broken = _xau(extra=[t("2026-12-10T22:00:00")])
    assert h.prover.update("XAUUSDm", "H1", broken) is None
    assert h.retro.get(SERVER, "XAUUSDm", "H1", "rev-winter") is None
    assert h.classify("2026-11-10T21:00:00", "2026-11-10T23:00:00").state == "unknown"


def test_tampered_record_is_not_used(tmp_path):
    h = Harness(tmp_path)
    record = h.prover.update("XAUUSDm", "H1", _xau())
    record["valid_from"] = "2026-06-01T00:00:00Z"
    h.retro.put(SERVER, "XAUUSDm", "H1", record)
    assert h.classify("2026-11-10T21:00:00", "2026-11-10T23:00:00").state == "unknown"


def test_wrong_revision_server_or_timeframe_is_unknown(tmp_path):
    h = Harness(tmp_path)
    h.prover.update("XAUUSDm", "H1", _xau())
    # Timeframe: no M5 proof exists.
    assert h.classify("2026-11-10T21:55:00", "2026-11-10T23:00:00", "M5").state == "unknown"
    # Revision: a new revision is observed; the old proof does not apply.
    h.schedules["XAUUSDm"] = _schedule(revision="rev-next")
    h.windows.observe(SERVER, "XAUUSDm", "rev-next", NOW + timedelta(minutes=5))
    h.now = NOW + timedelta(minutes=5)
    assert h.classify("2026-11-10T21:00:00", "2026-11-10T23:00:00").state == "unknown"
    # Server: a record stored under another server is never read.
    (tmp_path / "other").mkdir()
    other = Harness(tmp_path / "other", {"XAUUSDm": _schedule(server="Other-Server")})
    other.retro.put(SERVER, "XAUUSDm", "H1", h.retro.get(SERVER, "XAUUSDm", "H1", "rev-winter"))
    assert other.classify("2026-11-10T21:00:00", "2026-11-10T23:00:00").state == "unknown"


def test_anchor_must_be_the_current_segment(tmp_path):
    # Observation stopped for longer than max_silence: the current segment
    # starts later, so the proof (anchored at the earliest) cannot connect.
    h = Harness(tmp_path)
    h.prover.update("XAUUSDm", "H1", _xau())
    windows = QuoteScheduleWindowStore(tmp_path / "windows.json", max_silence=timedelta(hours=3))
    windows.observe(SERVER, "XAUUSDm", "rev-winter", NOW + timedelta(days=1))
    h.provider.store = windows
    h.now = NOW + timedelta(days=1)
    assert h.classify("2026-11-10T21:00:00", "2026-11-10T23:00:00").state == "unknown"


def test_d1_uses_the_h1_window_of_the_same_symbol(tmp_path):
    h = Harness(tmp_path)
    d1 = h.classify("2026-11-06T00:00:00", "2026-11-08T00:00:00", "D1")
    assert d1.state == "unknown"
    assert h.prover.update("XAUUSDm", "D1", synthetic_bars(XAU_WINTER, "D1", t("2026-09-01T00:00:00"), NOW)) is None
    h.prover.update("XAUUSDm", "H1", _xau())
    d1 = h.classify("2026-11-06T00:00:00", "2026-11-08T00:00:00", "D1")
    assert d1.state == "closed" and "@retro:" in d1.revision


def test_unknown_tzdata_version_gives_no_window(tmp_path):
    h = Harness(tmp_path, version=None)
    assert h.prover.update("XAUUSDm", "H1", _xau()) is None
    assert h.classify("2026-11-10T21:00:00", "2026-11-10T23:00:00").state == "unknown"


def test_eurusd_h1_shape_reaches_the_cap(tmp_path):
    h = Harness(tmp_path, {"EURUSDm": _schedule("EURUSDm", EUR_WINTER, "rev-eur")})
    bars = synthetic_bars(EUR_WINTER, "H1", t("2026-09-01T00:00:00"), NOW)
    record = h.prover.update("EURUSDm", "H1", bars)
    assert record["valid_from"] == "2026-11-01T06:00:00Z"
    weekend = h.classify("2026-11-13T21:00:00", "2026-11-15T22:00:00", symbol="EURUSDm")
    assert weekend.state == "closed"
    # The summer weekend (Fri 21 -> Sun 21) lies before the cap.
    assert h.classify("2026-10-23T20:00:00", "2026-10-25T21:00:00", symbol="EURUSDm").state == "unknown"


def test_prove_window_unit_cases():
    sessions = _sessions_utc(XAU_WINTER, CAP, ANCHOR)
    bars = _xau()
    from service.infrastructure.mt5.retro_schedule import _frame_times
    times = _frame_times(bars)
    full = prove_window(times, 3600, sessions, int(ANCHOR.timestamp()), int(CAP.timestamp()))
    assert full["weeks"] == 6
    empty = prove_window(times[:0], 3600, sessions, int(ANCHOR.timestamp()), int(CAP.timestamp()))
    assert empty["valid_from"] is None


def test_composer_passes_retro_answers_through(tmp_path):
    h = Harness(tmp_path)
    h.prover.update("XAUUSDm", "H1", _xau())
    composer = CalendarEvidenceComposer(MT5SessionCalendarAdapter(session_provider=h.provider),
                                        UnconfiguredCalendar())
    result = composer.classify_gap("XAUUSDm", t("2026-11-10T21:00:00"), t("2026-11-10T23:00:00"), "H1")
    assert result.state == "closed"
    assert "@retro:" in result.revision and result.revision.endswith("+none")


def test_unreadable_retro_store_starts_empty(tmp_path):
    path = tmp_path / "retro.json"
    path.write_text("{not json", encoding="utf-8")
    assert RetroWindowStore(path).get(SERVER, "XAUUSDm", "H1", "rev-winter") is None


# --- Orbit review on PR #196 -------------------------------------------------

def test_any_recompute_failure_removes_the_record(tmp_path):
    h = Harness(tmp_path)
    h.prover.update("XAUUSDm", "H1", _xau())
    changed = _xau()
    changed.loc[changed["time"] == pd.Timestamp("2026-11-10T10:00:00Z"), "close"] = 2.0

    def broken_store(*args, **kwargs):
        raise OSError("observation store unreadable")
    h.windows.earliest_first_seen = broken_store
    with pytest.raises(OSError):
        h.prover.update("XAUUSDm", "H1", changed)
    assert h.retro.get(SERVER, "XAUUSDm", "H1", "rev-winter", unconfirmed=True) is None
    assert h.classify("2026-11-10T21:00:00", "2026-11-10T23:00:00").state == "unknown"


def test_edge_bars_outside_cap_and_anchor_are_in_the_digest(tmp_path):
    h = Harness(tmp_path)
    first = h.prover.update("XAUUSDm", "H1", _xau())
    # The first bar after the weekend that holds first_seen (Sun 12-13 23:00)
    # is edge evidence of a break that starts before the anchor.
    changed = _xau()
    changed.loc[changed["time"] == pd.Timestamp("2026-12-13T23:00:00Z"), "close"] = 2.0
    second = h.prover.update("XAUUSDm", "H1", changed)
    assert second["proof"]["scan_digest"] != first["proof"]["scan_digest"]
    assert second["proof"]["bars_digest"] != first["proof"]["bars_digest"]
    # The last bar before the first break after the cap (Mon 11-02 21:00).
    edited = _xau()
    edited.loc[edited["time"] == pd.Timestamp("2026-11-02T21:00:00Z"), "close"] = 3.0
    third = h.prover.update("XAUUSDm", "H1", edited)
    assert third["proof"]["scan_digest"] != first["proof"]["scan_digest"]


def test_a_week_without_break_evidence_proves_nothing(tmp_path):
    # first_seen right after the cap: the partial week holds no break.
    h = Harness(tmp_path, first_seen=t("2026-11-01T12:00:00"))
    assert h.prover.update("XAUUSDm", "H1", _xau()) is None
    # A 24/7 schedule has no breaks at all.
    full_week = [{"weekday": d, "start": 0, "end": 86400} for d in range(7)]
    (tmp_path / "btc").mkdir()
    btc = Harness(tmp_path / "btc", {"BTCUSDm": _schedule("BTCUSDm", full_week, "rev-btc")})
    bars = synthetic_bars(full_week, "H1", t("2026-09-01T00:00:00"), NOW)
    assert btc.prover.update("BTCUSDm", "H1", bars) is None


def test_records_from_disk_need_confirmation_after_restart(tmp_path):
    h = Harness(tmp_path)
    h.prover.update("XAUUSDm", "H1", _xau())
    restarted = RetroWindowStore(tmp_path / "retro.json")
    h.provider.retro_store = restarted
    assert h.classify("2026-11-10T21:00:00", "2026-11-10T23:00:00").state == "unknown"
    h.prover.retro_store = restarted
    h.prover.update("XAUUSDm", "H1", _xau())  # unchanged bars: confirmed, not rewritten
    assert h.classify("2026-11-10T21:00:00", "2026-11-10T23:00:00").state == "closed"


def test_a_removal_that_cannot_be_saved_does_not_return_after_restart(tmp_path):
    h = Harness(tmp_path)
    h.prover.update("XAUUSDm", "H1", _xau())

    def failing_save(data):
        raise OSError("disk full")
    h.retro._save = failing_save
    assert h.prover.update("XAUUSDm", "H1", _xau(extra=[t("2026-12-10T22:00:00")])) is None
    assert h.classify("2026-11-10T21:00:00", "2026-11-10T23:00:00").state == "unknown"
    # The stale record is still on disk, but a new process does not use it.
    restarted = RetroWindowStore(tmp_path / "retro.json")
    assert restarted.get(SERVER, "XAUUSDm", "H1", "rev-winter", unconfirmed=True) is not None
    h.provider.retro_store = restarted
    assert h.classify("2026-11-10T21:00:00", "2026-11-10T23:00:00").state == "unknown"
    assert h.classify("2026-11-06T00:00:00", "2026-11-08T00:00:00", "D1").state == "unknown"
