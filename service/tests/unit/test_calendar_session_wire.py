"""Synthetic broker-calendar and history/session metadata wire fixtures."""

import copy
import json
from datetime import date, datetime, time, timezone
from pathlib import Path

import pytest

from service.contracts.history_session_metadata import (
    MetadataContractError,
    validate_history_session_metadata,
)
from service.infrastructure.mt5.calendar import (
    BrokerSessionCalendarAdapter,
    UnknownCalendar,
    calendar_from_mapping,
)


@pytest.fixture
def wire():
    path = Path(__file__).parents[2] / "contracts" / "fixtures" / "calendar_session_wire.json"
    return json.loads(path.read_text(encoding="utf-8"))


def _calendar(wire):
    config = wire["calendar"]
    return BrokerSessionCalendarAdapter(
        source=config["source"],
        revision=config["revision"],
        daily_breaks=[
            (time.fromisoformat(start), time.fromisoformat(end))
            for start, end in config["daily_breaks"]
        ],
        holidays=[date.fromisoformat(day) for day in config["holidays"]],
        early_closes={
            date.fromisoformat(day): time.fromisoformat(close)
            for day, close in config["early_closes"].items()
        },
    )


@pytest.mark.parametrize(
    "name",
    ["daily_break", "weekend", "holiday", "early_close", "open"],
)
def test_calendar_observation_wire_cases(wire, name):
    case = wire["observations"][name]
    observation = _calendar(wire).classify_gap(
        case["symbol"],
        datetime.fromisoformat(case["start"].replace("Z", "+00:00")),
        datetime.fromisoformat(case["end"].replace("Z", "+00:00")),
        case["timeframe"],
    )
    assert observation.state == case["state"]
    assert observation.reason == case["reason"]
    assert observation.source == wire["calendar"]["source"]
    assert observation.revision == wire["calendar"]["revision"]
    assert observation.effective_from.isoformat().replace("+00:00", "Z") == case["effective_from"]
    assert observation.effective_until.isoformat().replace("+00:00", "Z") == case["effective_until"]
    assert observation.covers(
        datetime.fromisoformat(case["start"].replace("Z", "+00:00")),
        datetime.fromisoformat(case["end"].replace("Z", "+00:00")),
    )


def test_unknown_calendar_wire_is_explicit_and_fail_closed(wire):
    case = wire["observations"]["unknown"]
    start = datetime.fromisoformat(case["start"].replace("Z", "+00:00"))
    end = datetime.fromisoformat(case["end"].replace("Z", "+00:00"))
    observation = UnknownCalendar().classify_gap(case["symbol"], start, end, case["timeframe"])
    assert observation.state == "unknown"
    assert observation.reason == case["reason"]
    assert observation.source == "unavailable"
    assert observation.revision == "unknown"
    assert observation.covers(start, end)

    metadata = validate_history_session_metadata(wire["metadata"]["unknown"])
    assert metadata["history"]["session_state"] == "unknown"
    assert metadata["history"]["gaps"][0]["classification"] == "unknown"
    assert metadata["session"]["ready"] is False


@pytest.mark.parametrize("name", ["closed", "open", "unknown"])
def test_session_metadata_wire_states_validate(wire, name):
    metadata = validate_history_session_metadata(wire["metadata"][name])
    assert metadata["history"]["session_state"] == name
    assert metadata["session"]["ready"] is (name == "open")
    assert metadata["history"]["gaps"][0]["classification"] in {
        "expected_session_break", "cache_backfill_gap", "unknown",
    }


def test_gap_classification_unknown_values_fail_closed(wire):
    payload = copy.deepcopy(wire["metadata"]["open"])
    payload["history"]["gaps"][0]["classification"] = wire["rejected"]["unknown_gap_classification"]
    with pytest.raises(MetadataContractError):
        validate_history_session_metadata(payload)


def test_unknown_session_state_value_fails_closed(wire):
    payload = copy.deepcopy(wire["metadata"]["unknown"])
    payload["history"]["session_state"] = wire["rejected"]["unknown_calendar_state"]
    with pytest.raises(MetadataContractError):
        validate_history_session_metadata(payload)


def test_calendar_from_mapping_preserves_all_configured_rules(wire):
    calendar = calendar_from_mapping({"enabled": True, "complete": True, **wire["calendar"]})
    assert isinstance(calendar, BrokerSessionCalendarAdapter)
    config = wire["calendar"]
    observation = calendar.classify_gap(
        "XAUUSDm",
        datetime.fromisoformat("2026-11-23T12:10:00+00:00"),
        datetime.fromisoformat("2026-11-23T12:50:00+00:00"),
        "M5",
    )
    assert observation.reason == "daily_break"
    assert observation.source == config["source"]
    assert observation.revision == config["revision"]

    holiday = calendar.classify_gap(
        "GBPUSDm",
        datetime.fromisoformat("2026-11-26T09:00:00+00:00"),
        datetime.fromisoformat("2026-11-26T12:00:00+00:00"),
        "H1",
    )
    assert holiday.reason == "holiday"

    early_close = calendar.classify_gap(
        "XAUUSDm",
        datetime.fromisoformat("2026-11-27T19:00:00+00:00"),
        datetime.fromisoformat("2026-11-27T23:00:00+00:00"),
        "M15",
    )
    assert early_close.reason == "early_close"


@pytest.mark.parametrize("field,value", [
    ("daily_breaks", [["not-a-time", "13:00:00"]]),
    ("holidays", ["not-a-date"]),
    ("early_closes", {"2026-11-27": "not-a-time"}),
])
def test_calendar_from_mapping_rejects_malformed_rules(wire, field, value):
    raw = {"enabled": True, "complete": True, **wire["calendar"], field: value}
    assert isinstance(calendar_from_mapping(raw), UnknownCalendar)


def _broker_exceptions_composer(wire, tmp_path):
    """Issue 191: the exceptions file joined with the MT5 weekly schedule."""
    import hashlib
    from datetime import timedelta

    import yaml

    from service.infrastructure.mt5.broker_exceptions import BrokerExceptionCalendar
    from service.infrastructure.mt5.calendar_composer import CalendarEvidenceComposer
    from service.infrastructure.mt5.mt5_session_calendar import MT5SessionCalendarAdapter
    from service.infrastructure.mt5.quote_session_calendar import (
        QuoteScheduleSessionProvider,
        QuoteScheduleWindowStore,
    )

    case = wire["broker_exceptions"]
    copy_path = tmp_path / case["notice_copy"]["path"]
    copy_path.parent.mkdir(parents=True)
    copy_path.write_text(case["notice_copy"]["text"], encoding="utf-8")
    path = tmp_path / "broker-exceptions.yaml"
    path.write_text(yaml.safe_dump(case["file"], sort_keys=False), encoding="utf-8")
    digest = hashlib.sha256(path.read_bytes()).hexdigest()
    now = datetime.fromisoformat(case["now"].replace("Z", "+00:00"))
    sessions = (
        [{"weekday": 6, "start": 82860, "end": 86400}]
        + [s for day in range(4) for s in ({"weekday": day, "start": 0, "end": 79080},
                                           {"weekday": day, "start": 82800, "end": 86400})]
        + [{"weekday": 4, "start": 0, "end": 79080}]
    )
    schedule = {"state": "known", "server": case["file"]["server"], "timezone": "UTC",
                "sessions": sessions, "revision": "rev-winter"}
    store = QuoteScheduleWindowStore(tmp_path / "windows.json")
    cursor = datetime.fromisoformat(case["observed_from"].replace("Z", "+00:00"))
    while cursor <= now:
        store.observe(schedule["server"], "XAUUSDm", "rev-winter", cursor)
        cursor += timedelta(hours=1)
    provider = QuoteScheduleSessionProvider(lambda symbol: schedule, store, clock=lambda: now,
                                            fetch_ttl_seconds=0)
    composer = CalendarEvidenceComposer(MT5SessionCalendarAdapter(session_provider=provider),
                                        BrokerExceptionCalendar(path, digest, clock=lambda: now))
    return composer, digest


@pytest.mark.parametrize("name", ["holiday_joined_with_break", "weekend", "no_exception", "before_observation"])
def test_broker_exceptions_wire_cases(wire, tmp_path, name):
    from service.history.worker import HistoryService
    import pandas as pd

    composer, digest = _broker_exceptions_composer(wire, tmp_path)
    case = wire["broker_exceptions"]["gaps"][name]
    start = datetime.fromisoformat(case["start"].replace("Z", "+00:00"))
    end = datetime.fromisoformat(case["end"].replace("Z", "+00:00"))
    observation = composer.classify_gap(case["symbol"], start, end, case["timeframe"])
    assert observation.state == case["state"]
    if case["reason"] is not None:
        assert observation.reason == case["reason"]
    if case["state"] == "unknown":
        assert observation.revision == "unknown"
    else:
        assert observation.revision == f"rev-winter+exc:{digest[:12]}"
        assert observation.source == "mt5:mql5-session+broker:exceptions"
    frame = pd.DataFrame({"time": pd.to_datetime([start, end], utc=True)})
    evidence = [{"start": case["start"], "end": case["end"], "state": observation.state,
                 "effective_from": case["start"], "effective_until": case["end"]}]
    gap = HistoryService._gap_metadata(frame, case["timeframe"], evidence)[0]
    assert gap["classification"] == case["classification"]
