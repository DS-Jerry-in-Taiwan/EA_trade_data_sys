"""Issue 176: weekly quote sessions as bounded gap evidence."""
from datetime import datetime, timedelta, timezone

import pytest

from service.infrastructure.mt5.calendar import (
    CalendarObservation,
    UnconfiguredCalendar,
    UnknownCalendar,
    calendar_from_mapping,
)
from service.infrastructure.mt5.calendar_composer import CalendarEvidenceComposer
from service.infrastructure.mt5.mt5_session_calendar import MT5SessionCalendarAdapter
from service.infrastructure.mt5.quote_session_calendar import (
    QuoteScheduleSessionProvider,
    QuoteScheduleWindowStore,
    owner_quote_schedule_fetcher,
)

UTC = timezone.utc

# XAUUSDm as exported by Exness-MT5Trial5 in December 2026 (server clock UTC).
# Python weekday: Monday=0 ... Sunday=6.
XAU_SESSIONS = (
    [{"weekday": 6, "start": 82860, "end": 86400}]
    + [s for day in range(4) for s in (
        {"weekday": day, "start": 0, "end": 79080},
        {"weekday": day, "start": 82800, "end": 86400},
    )]
    + [{"weekday": 4, "start": 0, "end": 79080}]
)


def _schedule(revision="rev-winter", state="known", sessions=XAU_SESSIONS):
    return {
        "state": state, "symbol": "XAUUSDm", "server": "Exness-MT5Trial5", "timezone": "UTC",
        "sessions": sessions, "source": "mt5:mql5-session", "revision": revision,
        "reason": "validated_terminal_export" if state == "known" else "broker_timezone_unknown",
    }


def t(text):
    return datetime.fromisoformat(text).replace(tzinfo=UTC)


class Clock:
    def __init__(self, now):
        self.now = now

    def __call__(self):
        return self.now


def _provider(tmp_path, schedule, clock, **store_kwargs):
    store = QuoteScheduleWindowStore(tmp_path / "windows.json", **store_kwargs)
    state = {"schedule": schedule}
    provider = QuoteScheduleSessionProvider(
        lambda symbol: state["schedule"], store, clock=clock, fetch_ttl_seconds=0,
    )
    return provider, state


def _observe_through(provider, start, end, step=timedelta(hours=1)):
    """Simulate the worker observing the schedule at least hourly."""
    clock = provider.clock
    clock.now = start
    while clock.now <= end:
        provider("XAUUSDm", start - timedelta(hours=2), start - timedelta(hours=1), "H1")
        clock.now += step
    clock.now = end


@pytest.fixture
def observed(tmp_path):
    clock = Clock(t("2026-12-07T00:00:00"))
    provider, state = _provider(tmp_path, _schedule(), clock)
    _observe_through(provider, t("2026-12-07T00:00:00"), t("2026-12-14T06:00:00"))
    return provider, state, clock


def test_gap_inside_a_scheduled_session_is_open(observed):
    provider, _, _ = observed
    result = provider("XAUUSDm", t("2026-12-08T10:00:00"), t("2026-12-08T12:00:00"), "H1")
    assert result.state == "open"
    assert result.reason == "scheduled_quote_session"


@pytest.mark.parametrize("timeframe,left,right", [
    ("H1", "2026-12-08T21:00:00", "2026-12-08T23:00:00"),
    ("M5", "2026-12-08T21:55:00", "2026-12-08T23:00:00"),
    ("M15", "2026-12-08T21:45:00", "2026-12-08T23:00:00"),
])
def test_gap_in_the_daily_break_is_closed(observed, timeframe, left, right):
    provider, _, _ = observed
    result = provider("XAUUSDm", t(left), t(right), timeframe)
    assert result.state == "closed"
    assert result.reason == "weekly_quote_session_break"
    assert result.covers(t(left), t(right))


@pytest.mark.parametrize("timeframe,left,right", [
    ("H1", "2026-12-11T21:00:00", "2026-12-13T23:00:00"),
    ("M5", "2026-12-11T21:55:00", "2026-12-13T23:00:00"),
    ("D1", "2026-12-11T00:00:00", "2026-12-13T00:00:00"),
])
def test_weekend_gap_is_closed(observed, timeframe, left, right):
    provider, _, _ = observed
    assert provider("XAUUSDm", t(left), t(right), timeframe).state == "closed"


def test_gap_that_misses_bars_before_the_break_is_open(observed):
    # The last M5 bar is 21:45, so 21:50 and 21:55 were expected (open until 21:58).
    provider, _, _ = observed
    assert provider("XAUUSDm", t("2026-12-08T21:45:00"), t("2026-12-08T23:00:00"), "M5").state == "open"


def test_gap_before_the_observed_window_is_unknown(tmp_path):
    clock = Clock(t("2026-12-08T12:00:00"))
    provider, _ = _provider(tmp_path, _schedule(), clock)
    result = provider("XAUUSDm", t("2026-12-07T21:00:00"), t("2026-12-07T23:00:00"), "H1")
    assert result.state == "unknown"
    assert result.reason == "outside_observed_schedule_window"


def test_unknown_or_failed_schedule_is_unknown(tmp_path):
    clock = Clock(t("2026-12-08T23:30:00"))
    provider, state = _provider(tmp_path, _schedule(state="unknown"), clock)
    result = provider("XAUUSDm", t("2026-12-08T21:00:00"), t("2026-12-08T23:00:00"), "H1")
    assert result.state == "unknown"
    assert result.reason == "schedule_broker_timezone_unknown"

    def boom(symbol):
        raise ConnectionError("owner down")
    failing = QuoteScheduleSessionProvider(boom, QuoteScheduleWindowStore(tmp_path / "w2.json"),
                                           clock=clock, fetch_ttl_seconds=0)
    assert failing("XAUUSDm", t("2026-12-08T21:00:00"), t("2026-12-08T23:00:00"), "H1").state == "unknown"


def test_revision_change_starts_a_new_window(tmp_path):
    clock = Clock(t("2026-12-07T00:00:00"))
    provider, state = _provider(tmp_path, _schedule("rev-a"), clock)
    _observe_through(provider, t("2026-12-07T00:00:00"), t("2026-12-09T00:00:00"))
    # The schedule changes (for example a DST shift). Earlier gaps were seen
    # only under the old revision, so the new revision cannot classify them.
    state["schedule"] = _schedule("rev-b")
    clock.now = t("2026-12-09T01:00:00")
    old_gap = provider("XAUUSDm", t("2026-12-08T21:00:00"), t("2026-12-08T23:00:00"), "H1")
    assert old_gap.state == "unknown"
    assert old_gap.revision == "rev-b"
    _observe_through(provider, t("2026-12-09T01:00:00"), t("2026-12-10T00:00:00"))
    assert provider("XAUUSDm", t("2026-12-09T21:00:00"), t("2026-12-09T23:00:00"), "H1").state == "closed"


def test_window_persists_across_restarts_and_breaks_after_silence(tmp_path):
    clock = Clock(t("2026-12-08T20:30:00"))
    provider, _ = _provider(tmp_path, _schedule(), clock)
    provider("XAUUSDm", t("2026-12-08T10:00:00"), t("2026-12-08T11:00:00"), "H1")
    clock.now = t("2026-12-08T23:20:00")  # 2 h 50 min later, inside max_silence
    restarted, _ = _provider(tmp_path, _schedule(), clock)
    assert restarted("XAUUSDm", t("2026-12-08T21:00:00"), t("2026-12-08T23:00:00"), "H1").state == "closed"

    clock.now = t("2026-12-09T23:30:00")  # 24 h without observation
    result = restarted("XAUUSDm", t("2026-12-09T21:00:00"), t("2026-12-09T23:00:00"), "H1")
    assert result.state == "unknown"


def test_owner_fetcher_uses_the_quote_schedule_operation():
    calls = []

    class Owner:
        def call(self, request):
            calls.append(request)
            return _schedule()

    assert owner_quote_schedule_fetcher(Owner())("XAUUSDm")["state"] == "known"
    assert calls == [{"op": "quote_schedule", "symbol": "XAUUSDm"}]
    assert owner_quote_schedule_fetcher(object())("XAUUSDm") is None


def _source(state):
    class Source:
        def classify_gap(self, symbol, start, end, timeframe):
            return CalendarObservation(state=state, effective_from=start, effective_until=end,
                                       source="s", revision="r", reason="test")
    return Source()


def test_disabled_broker_calendar_is_unconfigured():
    assert isinstance(calendar_from_mapping({"enabled": False}), UnconfiguredCalendar)
    assert isinstance(calendar_from_mapping(None), UnconfiguredCalendar)
    incomplete = calendar_from_mapping({"enabled": True, "complete": False})
    assert isinstance(incomplete, UnknownCalendar) and not isinstance(incomplete, UnconfiguredCalendar)


@pytest.mark.parametrize("state", ["open", "closed", "unknown"])
def test_composer_uses_mt5_when_broker_calendar_is_unconfigured(state):
    start, end = t("2026-12-08T21:00:00"), t("2026-12-08T23:00:00")
    result = CalendarEvidenceComposer(_source(state), UnconfiguredCalendar()).classify_gap("XAUUSDm", start, end, "H1")
    assert result.state == state
    assert result.source.endswith("+broker:unconfigured")


def test_composer_stays_fail_closed_for_a_configured_unknown_broker_calendar():
    start, end = t("2026-12-08T21:00:00"), t("2026-12-08T23:00:00")
    result = CalendarEvidenceComposer(_source("closed"), UnknownCalendar()).classify_gap("XAUUSDm", start, end, "H1")
    assert result.state == "unknown"


def test_adapter_passes_the_provider_result_through(observed):
    provider, _, _ = observed
    adapter = MT5SessionCalendarAdapter(session_provider=provider)
    composer = CalendarEvidenceComposer(adapter, UnconfiguredCalendar())
    result = composer.classify_gap("XAUUSDm", t("2026-12-08T21:00:00"), t("2026-12-08T23:00:00"), "H1")
    assert result.state == "closed"
    assert result.revision == "rev-winter+none"


def test_store_throttles_writes_within_the_write_interval(tmp_path):
    store = QuoteScheduleWindowStore(tmp_path / "windows.json")
    first = store.observe("Demo", "XAUUSDm", "rev", t("2026-12-08T10:00:00"))
    written = (tmp_path / "windows.json").read_text()
    second = store.observe("Demo", "XAUUSDm", "rev", t("2026-12-08T10:00:30"))
    assert (tmp_path / "windows.json").read_text() == written
    assert second["first_seen"] == first["first_seen"]
    assert second["last_seen"] == "2026-12-08T10:00:30Z"
    store.observe("Demo", "XAUUSDm", "rev", t("2026-12-08T10:02:00"))
    assert "10:02:00" in (tmp_path / "windows.json").read_text()


@pytest.mark.parametrize("at,state,reason", [
    ("2026-12-08T10:00:00", "open", "current_quote_session"),
    ("2026-12-08T22:00:00", "closed", "current_quote_session_break"),
    ("2026-12-12T12:00:00", "closed", "current_quote_session_break"),  # Saturday
])
def test_current_session_reports_schedule_state(tmp_path, at, state, reason):
    clock = Clock(t(at))
    provider, _ = _provider(tmp_path, _schedule(), clock)
    result = provider.current_session("XAUUSDm")
    assert (result.state, result.reason, result.revision) == (state, reason, "rev-winter")
    assert result.effective_from == t(at)
    # The observation also opens the gap-classification window.
    assert "XAUUSDm" in (tmp_path / "windows.json").read_text()


def test_current_session_for_a_24_7_schedule_is_always_open(tmp_path):
    full_week = [{"weekday": d, "start": 0, "end": 86400} for d in range(7)]
    clock = Clock(t("2026-12-12T23:59:59"))
    provider, _ = _provider(tmp_path, _schedule(sessions=full_week), clock)
    assert provider.current_session("BTCUSDm").state == "open"


def test_current_session_is_unknown_without_a_known_schedule(tmp_path):
    clock = Clock(t("2026-12-08T10:00:00"))
    provider, _ = _provider(tmp_path, _schedule(state="unknown"), clock)
    assert provider.current_session("XAUUSDm").state == "unknown"


def test_composer_current_session_needs_unconfigured_broker(tmp_path):
    clock = Clock(t("2026-12-08T10:00:00"))
    provider, _ = _provider(tmp_path, _schedule(), clock)
    adapter = MT5SessionCalendarAdapter(session_provider=provider)
    result = CalendarEvidenceComposer(adapter, UnconfiguredCalendar()).current_session("XAUUSDm")
    assert (result.state, result.revision) == ("open", "rev-winter+none")
    assert CalendarEvidenceComposer(adapter, UnknownCalendar()).current_session("XAUUSDm") is None
    unknown_provider, _ = _provider(tmp_path, _schedule(state="unknown"), clock)
    unknown_adapter = MT5SessionCalendarAdapter(session_provider=unknown_provider)
    assert CalendarEvidenceComposer(unknown_adapter, UnconfiguredCalendar()).current_session("XAUUSDm") is None
    # A provider without current_session (older adapters) gives no evidence.
    plain = MT5SessionCalendarAdapter(session_provider=lambda *a: None)
    assert CalendarEvidenceComposer(plain, UnconfiguredCalendar()).current_session("XAUUSDm") is None



def test_composer_keeps_unknown_revision_without_mt5_revision():
    """Issue 183: an unknown MT5 revision must stay exactly "unknown"."""
    class Unknown:
        def classify_gap(self, symbol, start, end, timeframe):
            return CalendarObservation(state="unknown", effective_from=start, effective_until=end,
                                       source="mt5", revision="unknown", reason="schedule_unavailable")
    start, end = t("2026-12-08T21:00:00"), t("2026-12-08T23:00:00")
    result = CalendarEvidenceComposer(Unknown(), UnconfiguredCalendar()).classify_gap("XAUUSDm", start, end, "H1")
    assert (result.state, result.revision) == ("unknown", "unknown")
