"""Gateway readiness and component-health route."""

from datetime import datetime, timezone
import uuid

from flask import Blueprint, jsonify

from service.infrastructure.mt5.mapping_evidence import (
    evidence_stable, publish_and_check_peer, snapshot_evidence,
)


_PROCESS_EPOCH = str(uuid.uuid4())


def _mapping_health(context, session):
    account_service = getattr(context, "account_service", None)
    client = getattr(account_service, "mt5_client", None)
    routing = getattr(client, "_symbol_routing", None)
    if routing is None:
        publish_and_check_peer("data", None)
        return {"mode": "legacy", "ready": True, "evidence": None}
    try:
        # Cold starts may not have initialized this process's resolver yet.
        # Initialize through the existing client call/session guard seam.
        if getattr(client, "_resolver", None) is None:
            account_service._call(lambda _mt5: account_service._ensure_resolver())
        first_snapshot = client.mapping_snapshot
        first_session = account_service.session_status(refresh=True)
        second_snapshot = client.mapping_snapshot
        second_session = account_service.session_status(refresh=True)
        fingerprint = (second_session.get("fingerprint") or {}).get("id")
        first_fingerprint = (first_session.get("fingerprint") or {}).get("id")
        first = snapshot_evidence(
            first_snapshot, generation=first_session.get("generation"), epoch=_PROCESS_EPOCH,
            fingerprint=first_fingerprint, selected_provider=routing.provider,
            config_revision=routing.config_revision,
            expected_scope=tuple(dict.fromkeys((*context.tick_symbols,
                *(item.name for item in context.config_loader().history_service.symbols)))),
        )
        second = snapshot_evidence(
            second_snapshot, generation=second_session.get("generation"), epoch=_PROCESS_EPOCH,
            fingerprint=fingerprint, selected_provider=routing.provider,
            config_revision=routing.config_revision,
            expected_scope=tuple(dict.fromkeys((*context.tick_symbols,
                *(item.name for item in context.config_loader().history_service.symbols)))),
        )
        stable = (evidence_stable(first, second)
                  and first_fingerprint == fingerprint
                  and second_session.get("ready") is True)
        peer_match = publish_and_check_peer("data", second if stable else None)
        ready = bool(stable and peer_match and fingerprint == second.get("session_fingerprint"))
        safe = {key: second[key] for key in (
            "provider", "config_revision", "mapping_digest", "catalog_digest",
            "session_fingerprint", "generation", "epoch",
        )} if second else None
        return {"mode": "selected", "ready": ready, "evidence": safe,
                "peer_match": bool(peer_match), "stable": bool(stable)}
    except Exception:
        publish_and_check_peer("data", None)
        return {"mode": "selected", "ready": False, "evidence": None,
                "peer_match": False, "stable": False}


def health_payload(context):
    expected = context.tick_symbols
    fresh = [symbol for symbol in expected if context.fresh_tick(symbol)]
    tick = context.status_reader(context.tick_status_path, context.tick_status_max_age)
    history = context.status_reader(context.history_status_path, context.history_status_max_age)
    expected_storage = getattr(context, 'history_storage_id', None)
    history_config_ok = expected_storage is None or not history.get('fresh') or (
        history.get('storage_id') == expected_storage
    )
    if not history_config_ok:
        history = dict(history, state='unhealthy', error='history_configuration_unavailable')
    account_service = getattr(context, "account_service", None)
    session_status = {
        "state": "unknown", "ready": False, "generation": 0,
        "fingerprint": None, "error": "account_session_unavailable",
    }
    session_getter = (
        getattr(account_service, "session_status", None)
        if account_service is not None else None
    )
    if callable(session_getter):
        try:
            session_status = session_getter(refresh=True)
        except TypeError:
            # Compatibility for injected test/adapters that predate the
            # refresh keyword; production AccountService supports it.
            session_status = session_getter()
        except Exception:
            session_status = {
                "state": "disconnected", "ready": False, "generation": 0,
                "fingerprint": None, "error": "mt5_disconnected",
            }
    if not isinstance(session_status, dict):
        session_status = {
            "state": "unknown", "ready": False, "generation": 0,
            "fingerprint": None, "error": "account_session_unavailable",
        }
    session_ready = bool(session_status.get("ready"))
    provider_mapping = _mapping_health(context, session_status)
    if provider_mapping["mode"] == "selected":
        evidence = provider_mapping.get("evidence") or {}
        identity_keys = ("provider", "config_revision", "mapping_digest",
                         "catalog_digest", "session_fingerprint")
        tick_match = bool(tick.get("fresh") and all(
            tick.get(key) == evidence.get(key) for key in identity_keys
        ))
        history_match = bool(history.get("fresh") and all(
            history.get(key) == evidence.get(key) for key in identity_keys
        ))
        provider_mapping["tick_worker_match"] = tick_match
        provider_mapping["history_worker_match"] = history_match
        provider_mapping["ready"] = bool(provider_mapping["ready"] and tick_match and history_match)
    session_status = dict(session_status)
    session_status.setdefault("epoch", _PROCESS_EPOCH)
    ready = bool(context.tick_consumer.connected and tick.get("fresh")
                 and tick.get("state") == "healthy" and expected
                 and set(fresh) == set(expected)
                 and session_ready and history_config_ok and provider_mapping["ready"])
    history_ok = bool(history.get("fresh") and history.get("state") in ("healthy", "syncing"))
    if not session_ready:
        status = "not-ready"
    elif ready:
        status = "healthy" if history_ok else "degraded"
    elif tick.get("fresh") and tick.get("state") == "unhealthy":
        status = "unhealthy"
    else:
        status = "not-ready"
    return {"status": status, "ready": ready,
            "gateway": {"state": "healthy", "ready": ready},
            "tick_service": tick, "history_service": history,
            "account_session": session_status,
            "tick_ipc_connected": context.tick_consumer.connected,
            "symbol_provider": provider_mapping,
            "symbols_tracked": expected, "fresh_symbols": fresh,
            "timestamp": datetime.now(timezone.utc).isoformat()}


def create_blueprint(context, update_metrics):
    bp = Blueprint("health", __name__)

    @bp.get("/api/v1/health")
    def health():
        payload = health_payload(context)
        update_metrics(payload)
        return jsonify(payload), (200 if payload["ready"] else 503)

    return bp


__all__ = ["create_blueprint", "health_payload"]
