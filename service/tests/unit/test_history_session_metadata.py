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
    READY_REASONS, gap_summary, series_readiness, verified_range,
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
def test_verified_range_fails_closed_but_is_information_only(overrides):
    """Issue 199: no verified range does not make a series not ready."""
    history = _series(**overrides)
    assert verified_range(history) == (None, None)
    readiness = series_readiness(history, True)
    assert readiness["ready"] is True
    assert readiness["ready_reasons"] == []
    assert (readiness["verified_from"], readiness["verified_until"]) == (None, None)


@pytest.mark.parametrize("overrides,fresh,reasons", [
    ({}, False, ["heartbeat_stale"]),
    ({"state": "insufficient"}, True, ["state_not_ready"]),
    ({"state": "error"}, True, ["state_not_ready"]),
    ({"state": "error"}, False, ["heartbeat_stale", "state_not_ready"]),
])
def test_series_readiness_lists_only_collection_reasons(overrides, fresh, reasons):
    readiness = series_readiness(_series(**overrides), fresh)
    assert readiness["ready"] is False
    assert readiness["ready_reasons"] == reasons


def test_ready_reasons_are_collection_reasons_only():
    assert READY_REASONS == ("heartbeat_stale", "state_not_ready")


@pytest.mark.parametrize("overrides", [
    {"session_state": "unknown"},
    {"calendar_revision": "unknown"},
    {"calendar_revision": ""},
    {"session_state": "unknown", "calendar_revision": "unknown"},
    {"gaps": [_gap("2026-12-08T22:00:00Z", "2026-12-09T00:00:00Z", "unknown")]},
    {"gaps": [_gap("2026-12-08T20:00:00Z", "2026-12-08T21:00:00Z", "cache_backfill_gap")]},
])
def test_gaps_session_and_revision_do_not_gate_ready(overrides):
    """Issue 199: gaps and unknown evidence are annotations, not gates."""
    readiness = series_readiness(_series(**overrides), True)
    assert readiness["ready"] is True
    assert readiness["ready_reasons"] == []


def test_closed_session_with_known_revision_is_ready():
    """Per-series ready describes the history, not whether the market is open now."""
    readiness = series_readiness(_series(session_state="closed"), True)
    assert readiness == {"ready": True, "ready_reasons": [],
                         "verified_from": "2026-12-08T19:00:00Z",
                         "verified_until": "2026-12-09T00:00:00Z",
                         "gap_summary": {"cache_backfill_gap": 0,
                                         "expected_session_break": 0, "unknown": 0}}


def test_gap_summary_counts_every_classification():
    gaps = [
        _gap("2026-12-08T20:00:00Z", "2026-12-08T21:00:00Z", "expected_session_break"),
        _gap("2026-12-08T21:00:00Z", "2026-12-08T22:00:00Z", "unknown"),
        _gap("2026-12-08T22:00:00Z", "2026-12-08T23:00:00Z", "unknown"),
        _gap("2026-12-08T23:00:00Z", "2026-12-09T00:00:00Z", "cache_backfill_gap"),
    ]
    assert gap_summary(gaps) == {"expected_session_break": 1, "cache_backfill_gap": 1,
                                 "unknown": 2}
    assert gap_summary([]) == {"expected_session_break": 0, "cache_backfill_gap": 0,
                               "unknown": 0}
    assert series_readiness(_series(gaps=gaps), True)["gap_summary"] == gap_summary(gaps)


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
    {**_READY, "verified_from": "2026-12-09T00:00:00Z"},
    # Issue 199: the old non-collection reasons are no longer valid.
    {**_READY, "ready": False, "ready_reasons": ["no_verified_range"]},
    {**_READY, "ready": False, "ready_reasons": ["session_state_unknown"]},
    {**_READY, "ready": False, "ready_reasons": ["calendar_revision_unknown"]},
])
def test_validator_rejects_inconsistent_readiness(readiness):
    with pytest.raises(MetadataContractError):
        validate_history_session_metadata(_envelope(**readiness))


def test_validator_accepts_ready_series_without_verified_range():
    """Issue 199: the verified range is information only."""
    envelope = _envelope(**{**_READY, "verified_from": None, "verified_until": None})
    assert validate_history_session_metadata(envelope)["ready"] is True


_NO_GAPS = {"expected_session_break": 0, "cache_backfill_gap": 0, "unknown": 0}


def test_validator_accepts_matching_gap_summary_and_omitted_summary():
    result = validate_history_session_metadata(_envelope(**_READY, gap_summary=_NO_GAPS))
    assert result["gap_summary"] == _NO_GAPS
    assert "gap_summary" not in validate_history_session_metadata(_envelope(**_READY))


@pytest.mark.parametrize("summary", [
    {"expected_session_break": 0, "cache_backfill_gap": 0},  # missing class
    {**_NO_GAPS, "other": 0},  # unknown class
    {**_NO_GAPS, "unknown": 1},  # disagrees with history.gaps
    {**_NO_GAPS, "unknown": True},
    {**_NO_GAPS, "unknown": "0"},
    [0, 0, 0],
])
def test_validator_rejects_bad_gap_summary(summary):
    with pytest.raises(MetadataContractError):
        validate_history_session_metadata(_envelope(**_READY, gap_summary=summary))


# Issue 194 deploy: a series whose gaps span the derived summer schedule, the
# retro proof and the observed schedule joins four composed revisions with
# commas. Live XAUUSDm M5/M15/H1 reached 422 characters, and the old
# 256-character cap made /api/v1/rates/status answer 503 for every series.
def _composed_revision(index):
    base = f"{index:064x}"
    return f"{base}@derived:{index:040x}+exc:out-of-coverage"


def test_joined_composed_calendar_revisions_are_accepted(fixtures):
    payload = json.loads(json.dumps(fixtures["valid"]))
    revision = ",".join(_composed_revision(index) for index in range(1, 9))
    assert len(revision) > 422
    payload["history"]["calendar_revision"] = revision
    assert validate_history_session_metadata(payload)["history"]["calendar_revision"] == revision


def test_calendar_revision_length_is_still_bounded(fixtures):
    payload = json.loads(json.dumps(fixtures["valid"]))
    payload["history"]["calendar_revision"] = "r" * 4097
    with pytest.raises(MetadataContractError):
        validate_history_session_metadata(payload)
