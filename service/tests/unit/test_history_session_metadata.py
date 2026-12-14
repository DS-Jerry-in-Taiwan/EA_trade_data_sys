import json

import pytest

from service.contracts.history_session_metadata import (
    MetadataContractError,
    validate_history_session_metadata,
)


@pytest.fixture
def fixtures():
    with open("service/contracts/fixtures/history_session_metadata_wire.json", encoding="utf-8") as handle:
        return json.load(handle)


def test_valid_and_fail_closed_metadata(fixtures):
    assert validate_history_session_metadata(fixtures["valid"])["history"]["session_state"] == "open"
    assert validate_history_session_metadata(fixtures["fail_closed"])["history"]["session_state"] == "unknown"


@pytest.mark.parametrize("name", ["rejected_unknown_state", "rejected_sensitive_field"])
def test_invalid_metadata_fails_closed(fixtures, name):
    with pytest.raises(MetadataContractError):
        validate_history_session_metadata(fixtures[name])


def test_gap_classification_is_restricted(fixtures):
    payload = json.loads(json.dumps(fixtures["valid"]))
    payload["history"]["gaps"] = [{
        "start": "2026-11-14T23:50:00Z",
        "end": "2026-11-15T01:05:00Z",
        "session_close": "2026-11-14T23:59:00Z",
        "session_reopen": "2026-11-15T01:05:00Z",
        "classification": "expected_session_break",
    }]
    assert validate_history_session_metadata(payload)["history"]["gaps"]
    payload["history"]["gaps"][0]["classification"] = "guessed"
    with pytest.raises(MetadataContractError):
        validate_history_session_metadata(payload)


def test_routed_history_metadata_requires_complete_evidence(fixtures):
    payload = fixtures["valid"]
    evidence = dict(provider="venue-b", config_revision="2", mapping_digest="map-b",
                    catalog_digest="catalog", session_fingerprint="opaque")
    payload["history"].update(evidence)
    assert validate_history_session_metadata(payload)["history"]["provider"] == "venue-b"
    for key in evidence:
        partial = dict(payload, history=dict(payload["history"]))
        del partial["history"][key]
        with pytest.raises(MetadataContractError):
            validate_history_session_metadata(partial)


# Issue 189: per-series readiness.

from service.contracts.history_session_metadata import (  # noqa: E402
    series_readiness, verified_range,
)


def _series(**overrides):
    history = {
        "state": "ready", "session_state": "open", "calendar_revision": "rev-1+none",
        "effective_from": "2026-12-08T19:00:00+00:00",
        "effective_until": "2026-12-09T00:00:00+00:00", "gaps": [],
    }
    history.update(overrides)
    return history


def _gap(start, end, classification):
    return {"start": start, "end": end, "session_close": None,
            "session_reopen": None, "classification": classification}


def test_verified_range_is_whole_series_without_unverified_gaps():
    history = _series(gaps=[_gap("2026-12-08T21:00:00Z", "2026-12-08T23:00:00Z",
                                 "expected_session_break")])
    assert verified_range(history) == ("2026-12-08T19:00:00Z", "2026-12-09T00:00:00Z")


@pytest.mark.parametrize("classification", ["unknown", "cache_backfill_gap"])
def test_verified_from_moves_past_last_unverified_gap(classification):
    history = _series(effective_until="2026-12-09T05:00:00+00:00", gaps=[
        _gap("2026-12-08T20:00:00Z", "2026-12-08T21:00:00Z", classification),
        _gap("2026-12-08T21:00:00Z", "2026-12-08T23:00:00Z", classification),
        _gap("2026-12-09T02:00:00Z", "2026-12-09T03:00:00Z", "expected_session_break"),
    ])
    assert verified_range(history) == ("2026-12-08T23:00:00Z", "2026-12-09T05:00:00Z")
    assert series_readiness(history, True)["ready"] is True


@pytest.mark.parametrize("overrides", [
    {"effective_from": None},
    {"effective_until": None},
    {"effective_until": "not-a-time"},
    {"effective_from": "2026-12-08T19:00:00"},  # naive
    # The last bar follows an unknown gap: a single bar is not a range.
    {"gaps": [_gap("2026-12-08T22:00:00Z", "2026-12-09T00:00:00Z", "unknown")]},
    {"gaps": [_gap("2026-12-08T22:00:00Z", None, "unknown")]},
    # Expected breaks are validated too: a malformed one fails closed.
    {"gaps": [_gap(None, "2026-12-08T23:00:00Z", "expected_session_break")]},
    {"gaps": [_gap("2026-12-08T21:00:00Z", "bad", "expected_session_break")]},
    {"gaps": [_gap("2026-12-08T23:00:00Z", "2026-12-08T21:00:00Z", "expected_session_break")]},
])
def test_verified_range_fails_closed(overrides):
    history = _series(**overrides)
    assert verified_range(history) == (None, None)
    readiness = series_readiness(history, True)
    assert readiness["ready"] is False
    assert readiness["ready_reasons"] == ["no_verified_range"]


@pytest.mark.parametrize("overrides,fresh,reasons", [
    ({}, False, ["heartbeat_stale"]),
    ({"state": "insufficient"}, True, ["state_not_ready"]),
    ({"session_state": "unknown"}, True, ["session_state_unknown"]),
    ({"calendar_revision": "unknown"}, True, ["calendar_revision_unknown"]),
    ({"calendar_revision": ""}, True, ["calendar_revision_unknown"]),
    ({"session_state": "unknown", "calendar_revision": "unknown"}, True,
     ["session_state_unknown", "calendar_revision_unknown"]),
])
def test_series_readiness_fails_closed(overrides, fresh, reasons):
    readiness = series_readiness(_series(**overrides), fresh)
    assert readiness["ready"] is False
    assert readiness["ready_reasons"] == reasons


def test_closed_session_with_known_revision_is_ready():
    """Per-series ready describes the history, not whether the market is open now."""
    readiness = series_readiness(_series(session_state="closed"), True)
    assert readiness == {"ready": True, "ready_reasons": [],
                         "verified_from": "2026-12-08T19:00:00Z",
                         "verified_until": "2026-12-09T00:00:00Z"}


def _envelope(**readiness):
    history = {
        "state": "ready", "logical_symbol": "BTC", "source_symbol": "BTCUSDm",
        "timeframe": "H1", "bars": 6, "minimum_bars": 2, "source_exhausted": False,
        "session_generation": 1, "session_state": "open", "provenance_id": "p",
        "calendar_revision": "rev-1", "effective_from": "2026-12-08T19:00:00Z",
        "effective_until": "2026-12-09T00:00:00Z", "gaps": [],
    }
    envelope = {"schema_version": 1, "history": history,
                "session": {"state": "ready", "ready": True, "generation": 1}}
    envelope.update(readiness)
    return envelope


_READY = {"ready": True, "ready_reasons": [],
          "verified_from": "2026-12-08T19:00:00Z", "verified_until": "2026-12-09T00:00:00Z"}


def test_validator_accepts_envelope_with_and_without_readiness():
    assert "ready" not in validate_history_session_metadata(_envelope())
    assert validate_history_session_metadata(_envelope(**_READY))["ready"] is True


@pytest.mark.parametrize("readiness", [
    {"ready": True},  # incomplete set
    {**_READY, "ready": "yes"},
    {**_READY, "ready_reasons": ["guess"]},
    {**_READY, "ready_reasons": ["heartbeat_stale"]},  # ready disagrees with reasons
    {**_READY, "ready": False},  # not ready without a reason
    {**_READY, "verified_from": None},
    {**_READY, "verified_from": None, "verified_until": None},
    {**_READY, "verified_from": "2026-12-09T00:00:00Z"},
])
def test_validator_rejects_inconsistent_readiness(readiness):
    with pytest.raises(MetadataContractError):
        validate_history_session_metadata(_envelope(**readiness))
