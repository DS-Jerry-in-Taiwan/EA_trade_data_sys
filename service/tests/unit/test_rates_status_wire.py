from types import SimpleNamespace
from flask import Flask
import pytest

from service.gateway.routes.market_data import create_blueprint


def _client_for(payload):
    app = Flask(__name__)
    app.register_blueprint(create_blueprint(
        SimpleNamespace(get=lambda _: None, is_fresh=lambda *_: False), 30,
        SimpleNamespace(get_rates=lambda *args, **kwargs: {}),
        SimpleNamespace(get_symbols=lambda _: []), [], "/missing",
        history_status_reader=lambda *_: payload,
        history_status_path="status.json", history_status_max_age=30,
    ))
    return app.test_client()


def test_rates_status_projects_versioned_metadata_per_cache():
    app = Flask(__name__)
    payload = {
        "state": "healthy",
        "fresh": True,
        "updated_at": "2026-11-16T00:00:00+00:00",
        "provenance_id": "proc-1",
        "publication_version": 7,
        "last_successful_scan": "2026-11-16T00:00:00+00:00",
        "last_successful_publish": "2026-11-16T00:00:00+00:00",
        "cache_readiness": {
            "XAUUSDm:M5": {
                "state": "ready", "logical_symbol": "XAUUSDm",
                "source_symbol": "XAUUSD.sim", "timeframe": "M5",
                "bars": 500, "minimum_bars": 100,
                "source_exhausted": False, "session_generation": 3,
                "session_state": "open", "provenance_id": "proc-1",
                "calendar_revision": "cal-2", "effective_from": None,
                "effective_until": None, "gaps": [],
            }
        },
    }
    app.register_blueprint(create_blueprint(
        SimpleNamespace(get=lambda _: None, is_fresh=lambda *_: False), 30,
        SimpleNamespace(get_rates=lambda *args, **kwargs: {}),
        SimpleNamespace(get_symbols=lambda _: []), [], "/missing",
        history_status_reader=lambda *_: payload,
        history_status_path="status.json", history_status_max_age=30,
    ))

    with app.test_client() as client:
        response = client.get("/api/v1/rates/status")
    assert response.status_code == 200
    body = response.get_json()
    assert body["schema_version"] == 1
    metadata = body["history"]["XAUUSDm:M5"]
    assert metadata["history"]["logical_symbol"] == "XAUUSDm"
    assert metadata["history"]["source_symbol"] == "XAUUSD.sim"
    assert metadata["history"]["session_state"] == "open"
    assert body["publication_version"] == 7


def test_rates_status_publishes_error_record_without_marking_ready():
    """Worker diagnostics are allowed, while required metadata stays intact."""
    payload = {
        "state": "healthy", "fresh": True,
        "cache_readiness": {
            "XAUUSDm:M5": {
                "state": "error", "logical_symbol": "XAUUSDm",
                "source_symbol": "XAUUSD.sim", "timeframe": "M5",
                "bars": 0, "minimum_bars": 100,
                "source_exhausted": False, "session_generation": 3,
                "session_state": "unknown", "provenance_id": "proc-1",
                "calendar_revision": "unknown", "effective_from": None,
                "effective_until": None, "gaps": [],
                "detail": "MT5 returned no history bars",
            }
        },
    }
    with _client_for(payload) as client:
        response = client.get("/api/v1/rates/status")
    assert response.status_code == 200
    body = response.get_json()
    assert body["ready"] is False
    assert body["history"]["XAUUSDm:M5"]["history"]["state"] == "error"


def _app_with_readiness(readiness):
    app = Flask(__name__)
    payload = {"state": "healthy", "fresh": True, "cache_readiness": readiness}
    app.register_blueprint(create_blueprint(
        SimpleNamespace(get=lambda _: None, is_fresh=lambda *_: False), 30,
        SimpleNamespace(get_rates=lambda *args, **kwargs: {}),
        SimpleNamespace(get_symbols=lambda _: []), [], "/missing",
        history_status_reader=lambda *_: payload,
        history_status_path="status.json", history_status_max_age=30,
    ))
    return app


def test_rates_status_rejects_missing_and_invalid_metadata_instead_of_defaults():
    base = {
        "state": "ready", "logical_symbol": "XAUUSDm", "source_symbol": "XAUUSD.sim",
        "timeframe": "M5", "bars": 500, "minimum_bars": 100,
        "source_exhausted": False, "session_generation": 3, "session_state": "open",
        "provenance_id": "proc-1", "calendar_revision": "cal-2", "effective_from": None,
        "effective_until": None, "gaps": [],
    }
    for field, value in (("timeframe", ""), ("session_state", "bogus"),
                         ("gaps", "not-a-list"), ("bars", "500"),
                         ("source_symbol", None)):
        item = dict(base)
        item[field] = value
        with _app_with_readiness({"XAUUSDm:M5": item}).test_client() as client:
            response = client.get("/api/v1/rates/status")
        assert response.status_code == 503
        assert response.get_json()["error"] == "invalid_history_metadata"


@pytest.mark.parametrize("field,value", [
    ("session_state", "unknown"),
    ("calendar_revision", "unknown"),
    ("gaps", [{
        "start": "2026-11-15T00:00:00Z",
        "end": "2026-11-15T01:00:00Z",
        "session_close": None,
        "session_reopen": None,
        "classification": "cache_backfill_gap",
    }]),
])
def test_rates_status_top_level_ready_ignores_gaps_and_unknown_evidence(field, value):
    """Issue 199: gaps, session state and revision never block the aggregate."""
    item = {
        "state": "ready", "logical_symbol": "XAUUSDm", "source_symbol": "XAUUSD.sim",
        "timeframe": "M5", "bars": 500, "minimum_bars": 100,
        "source_exhausted": False, "session_generation": 3, "session_state": "open",
        "provenance_id": "proc-1", "calendar_revision": "cal-2", "effective_from": None,
        "effective_until": None, "gaps": [],
    }
    item[field] = value
    with _app_with_readiness({"XAUUSDm:M5": item}).test_client() as client:
        response = client.get("/api/v1/rates/status")
    assert response.status_code == 200
    body = response.get_json()
    assert body["ready"] is True
    assert body["history_sessions"]["XAUUSDm:M5"]["ready"] is True
    availability = body["cache_availability"]["XAUUSDm:M5"]
    assert availability["available"] is True
    assert availability["gaps_verified"] is (field != "gaps")


def test_rates_status_top_level_keys_are_declared_in_openapi():
    """HistoryStatus has additionalProperties: false; every key must be listed."""
    from pathlib import Path
    import yaml

    spec = yaml.safe_load(
        (Path(__file__).resolve().parents[2] / "openapi.yaml").read_text(encoding="utf-8")
    )
    declared = set(spec["components"]["schemas"]["HistoryStatus"]["properties"])
    item = {
        "state": "ready", "logical_symbol": "XAUUSDm",
        "source_symbol": "XAUUSD.sim", "timeframe": "M5",
        "bars": 500, "minimum_bars": 100,
        "source_exhausted": False, "session_generation": 3,
        "session_state": "open", "provenance_id": "proc-1",
        "calendar_revision": "cal-2", "effective_from": None,
        "effective_until": None, "gaps": [],
    }
    with _app_with_readiness({"XAUUSDm:M5": item}).test_client() as client:
        body = client.get("/api/v1/rates/status").get_json()
    assert set(body) - declared == set()


def _gap_free_item(**overrides):
    item = {
        "state": "ready", "logical_symbol": "BTC", "source_symbol": "BTCUSDm",
        "timeframe": "H1", "bars": 500, "minimum_bars": 100,
        "source_exhausted": False, "session_generation": 3, "session_state": "open",
        "provenance_id": "proc-1", "calendar_revision": "rev-btc+none", "effective_from": None,
        "effective_until": None, "gaps": [],
        "calendar_session": {"state": "open", "reason": "current_quote_session",
                             "source": "mt5:mql5-session+broker:unconfigured",
                             "revision": "rev-btc+none", "observed_at": "2026-12-14T10:00:00Z"},
    }
    item.update(overrides)
    return item


def test_rates_status_ready_for_gap_free_series_with_schedule_evidence():
    """Issue 179: positive schedule evidence qualifies a gap-free series."""
    with _app_with_readiness({"BTC:H1": _gap_free_item()}).test_client() as client:
        response = client.get("/api/v1/rates/status")
    assert response.status_code == 200
    assert response.get_json()["ready"] is True


@pytest.mark.parametrize("readiness", [
    {},
    {"BTC:H1": _gap_free_item(state="insufficient")},
    {"BTC:H1": _gap_free_item(),
     "XAUUSDm:H1": _gap_free_item(logical_symbol="XAUUSDm", source_symbol="XAUUSDm",
                                  state="error")},
])
def test_rates_status_not_ready_without_collected_series(readiness):
    with _app_with_readiness(readiness).test_client() as client:
        response = client.get("/api/v1/rates/status")
    assert response.get_json()["ready"] is False


@pytest.mark.parametrize("readiness", [
    {"BTC:H1": _gap_free_item(session_state="unknown", calendar_revision="unknown")},
    {"BTC:H1": _gap_free_item(),
     "XAUUSDm:H1": _gap_free_item(logical_symbol="XAUUSDm", source_symbol="XAUUSDm", gaps=[{
         "start": "2026-12-08T21:00:00Z", "end": "2026-12-08T23:00:00Z",
         "session_close": None, "session_reopen": None, "classification": "unknown"}])},
])
def test_rates_status_ready_with_unknown_evidence_and_gaps(readiness):
    """Issue 199: readiness is collection only."""
    with _app_with_readiness(readiness).test_client() as client:
        response = client.get("/api/v1/rates/status")
    assert response.get_json()["ready"] is True


def _unknown_gap(start="2026-12-08T21:00:00Z", end="2026-12-08T23:00:00Z"):
    return {"start": start, "end": end, "session_close": None,
            "session_reopen": None, "classification": "unknown"}


def test_series_with_unknown_gap_is_ready_and_annotated():
    """Issue 199: an unknown gap is an annotation; it blocks neither level."""
    readiness = {
        "BTC:H1": _gap_free_item(effective_from="2026-12-08T19:00:00+00:00",
                                 effective_until="2026-12-09T00:00:00+00:00"),
        # The unknown gap ends at the last bar, so no verified range is left.
        "XAUUSDm:H1": _gap_free_item(
            logical_symbol="XAUUSDm", source_symbol="XAUUSDm",
            effective_from="2026-12-08T19:00:00+00:00",
            effective_until="2026-12-08T23:00:00+00:00", gaps=[_unknown_gap()]),
    }
    with _app_with_readiness(readiness).test_client() as client:
        body = client.get("/api/v1/rates/status").get_json()
    assert body["ready"] is True
    clean = body["history_sessions"]["BTC:H1"]
    assert clean["ready"] is True and clean["ready_reasons"] == []
    assert (clean["verified_from"], clean["verified_until"]) == (
        "2026-12-08T19:00:00Z", "2026-12-09T00:00:00Z")
    assert clean["gap_summary"] == {"expected_session_break": 0,
                                    "cache_backfill_gap": 0, "unknown": 0}
    gapped = body["history_sessions"]["XAUUSDm:H1"]
    assert gapped["ready"] is True and gapped["ready_reasons"] == []
    # The verified range is information only; it is empty here.
    assert gapped["verified_from"] is None and gapped["verified_until"] is None
    assert gapped["gap_summary"] == {"expected_session_break": 0,
                                     "cache_backfill_gap": 0, "unknown": 1}
    assert [gap["classification"] for gap in gapped["history"]["gaps"]] == ["unknown"]
    # ``history`` is the same map as ``history_sessions``.
    assert body["history"] == body["history_sessions"]


def test_verified_from_moves_past_last_unknown_gap_on_the_wire():
    item = _gap_free_item(effective_from="2026-12-08T19:00:00+00:00",
                          effective_until="2026-12-09T02:00:00+00:00",
                          gaps=[_unknown_gap()])
    with _app_with_readiness({"BTC:H1": item}).test_client() as client:
        body = client.get("/api/v1/rates/status").get_json()
    entry = body["history_sessions"]["BTC:H1"]
    assert body["ready"] is True  # issue 199: gaps do not gate the aggregate
    assert entry["ready"] is True
    assert (entry["verified_from"], entry["verified_until"]) == (
        "2026-12-08T23:00:00Z", "2026-12-09T02:00:00Z")


@pytest.mark.parametrize("overrides,reasons", [
    ({"state": "insufficient"}, ["state_not_ready"]),
    ({"state": "error"}, ["state_not_ready"]),
])
def test_per_series_ready_fails_closed_on_the_wire(overrides, reasons):
    item = _gap_free_item(effective_from="2026-12-08T19:00:00+00:00",
                          effective_until="2026-12-09T00:00:00+00:00", **overrides)
    with _app_with_readiness({"BTC:H1": item}).test_client() as client:
        entry = client.get("/api/v1/rates/status").get_json()["history_sessions"]["BTC:H1"]
    assert entry["ready"] is False and entry["ready_reasons"] == reasons


@pytest.mark.parametrize("overrides", [
    {"session_state": "unknown"},
    {"calendar_revision": "unknown"},
])
def test_unknown_session_or_revision_does_not_gate_on_the_wire(overrides):
    item = _gap_free_item(effective_from="2026-12-08T19:00:00+00:00",
                          effective_until="2026-12-09T00:00:00+00:00", **overrides)
    with _app_with_readiness({"BTC:H1": item}).test_client() as client:
        body = client.get("/api/v1/rates/status").get_json()
    entry = body["history_sessions"]["BTC:H1"]
    assert entry["ready"] is True and entry["ready_reasons"] == []
    assert body["ready"] is True


@pytest.mark.parametrize("fresh", [False, "false", "true", 1, None])
def test_per_series_ready_requires_fresh_heartbeat(fresh):
    payload = {"state": "healthy", "fresh": fresh, "cache_readiness": {
        "BTC:H1": _gap_free_item(effective_from="2026-12-08T19:00:00+00:00",
                                 effective_until="2026-12-09T00:00:00+00:00")}}
    with _client_for(payload) as client:
        entry = client.get("/api/v1/rates/status").get_json()["history_sessions"]["BTC:H1"]
    assert entry["ready"] is False and entry["ready_reasons"] == ["heartbeat_stale"]


def test_history_session_entry_keys_are_declared_in_openapi():
    """HistorySessionMetadata has additionalProperties: false."""
    from pathlib import Path
    import yaml

    spec = yaml.safe_load(
        (Path(__file__).resolve().parents[2] / "openapi.yaml").read_text(encoding="utf-8")
    )
    declared = set(spec["components"]["schemas"]["HistorySessionMetadata"]["properties"])
    with _app_with_readiness({"BTC:H1": _gap_free_item()}).test_client() as client:
        entry = client.get("/api/v1/rates/status").get_json()["history_sessions"]["BTC:H1"]
    assert set(entry) == declared
