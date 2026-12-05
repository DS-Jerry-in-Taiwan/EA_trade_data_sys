"""Sanitized, cross-process evidence for the selected symbol mapping."""

from __future__ import annotations

import json
import os
import tempfile
import time
from pathlib import Path


EVIDENCE_DIR = os.environ.get("PROVIDER_EVIDENCE_DIR", "/app/runtime/provider-evidence")
PEER_MAX_AGE_SECONDS = 45.0


def snapshot_evidence(snapshot, *, generation, epoch, fingerprint, selected_provider,
                      config_revision, expected_scope):
    """Serialize only valid, account-bound mapping identity and stability facts."""
    if snapshot is None or not getattr(snapshot, "ready", False):
        return None
    if not snapshot.bound_to(fingerprint, generation):
        return None
    if (snapshot.provider != selected_provider or snapshot.config_revision != config_revision
            or not expected_scope or not set(expected_scope) <= set(snapshot.mapping)):
        return None
    fields = {
        "provider": getattr(snapshot, "provider", None),
        "config_revision": getattr(snapshot, "config_revision", None),
        "mapping_digest": getattr(snapshot, "mapping_digest", None),
        "catalog_digest": getattr(snapshot, "catalog_digest", None),
        "session_fingerprint": getattr(snapshot, "session_fingerprint", None),
        "generation": generation,
        "epoch": epoch,
    }
    if not all(isinstance(fields[key], str) and fields[key] for key in (
        "provider", "config_revision", "mapping_digest", "catalog_digest",
        "session_fingerprint", "epoch",
    )) or type(generation) is not int or generation < 1:
        return None
    return fields


def evidence_stable(first, second):
    """Require repeated local evidence to agree, including local generation/epoch."""
    if not first or not second:
        return False
    keys = ("provider", "config_revision", "mapping_digest", "catalog_digest",
            "session_fingerprint", "generation", "epoch")
    return all(first.get(key) == second.get(key) for key in keys)


def publish_and_check_peer(identity, evidence, *, directory=None, now=None):
    """Atomically publish this process and compare a fresh peer on the shared volume."""
    if identity not in {"data", "execution"}:
        return False
    base = Path(directory or EVIDENCE_DIR)
    try:
        base.mkdir(parents=True, exist_ok=True)
        own = base / f"{identity}.json"
        peer = base / ("execution.json" if identity == "data" else "data.json")
        if not evidence:
            own.unlink(missing_ok=True)
            return False
        payload = dict(evidence, published_at=time.time() if now is None else now)
        fd, temporary = tempfile.mkstemp(prefix=f".{identity}-", dir=base)
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as stream:
                json.dump(payload, stream, separators=(",", ":"))
                stream.flush()
                os.fsync(stream.fileno())
            os.replace(temporary, own)
        finally:
            if os.path.exists(temporary):
                os.unlink(temporary)
        peer_payload = json.loads(peer.read_text(encoding="utf-8"))
        age = (time.time() if now is None else now) - float(peer_payload["published_at"])
        if not 0 <= age <= PEER_MAX_AGE_SECONDS:
            return False
        compared = ("provider", "config_revision", "mapping_digest", "catalog_digest",
                    "session_fingerprint")
        return all(peer_payload.get(key) == evidence.get(key) for key in compared)
    except (OSError, ValueError, TypeError, KeyError, json.JSONDecodeError):
        return False


def observe_provider_mapping(identity, routing, *, session_getter, snapshot_getter,
                             ensure=None, expected_scope=(), epoch):
    """Shared GET-only observation and peer exchange used by both API services."""
    if routing is None:
        publish_and_check_peer(identity, None)
        return {"mode": "legacy", "ready": True, "evidence": None}
    try:
        if ensure is not None:
            ensure()
        first_session = session_getter(refresh=True)
        first_snapshot = snapshot_getter()
        second_session = session_getter(refresh=True)
        second_snapshot = snapshot_getter()
        first_fingerprint = (first_session.get("fingerprint") or {}).get("id")
        second_fingerprint = (second_session.get("fingerprint") or {}).get("id")
        first = snapshot_evidence(
            first_snapshot, generation=first_session.get("generation"), epoch=epoch,
            fingerprint=first_fingerprint, selected_provider=routing.provider,
            config_revision=routing.config_revision, expected_scope=expected_scope,
        )
        second = snapshot_evidence(
            second_snapshot, generation=second_session.get("generation"), epoch=epoch,
            fingerprint=second_fingerprint, selected_provider=routing.provider,
            config_revision=routing.config_revision, expected_scope=expected_scope,
        )
        stable = (evidence_stable(first, second)
                  and first_fingerprint == second_fingerprint
                  and first_session.get("ready") is True
                  and second_session.get("ready") is True)
        peer_match = publish_and_check_peer(identity, second if stable else None)
        ready = bool(stable and peer_match)
        safe = {key: second[key] for key in (
            "provider", "config_revision", "mapping_digest", "catalog_digest",
            "session_fingerprint", "generation", "epoch",
        )} if second else None
        return {"mode": "selected", "ready": ready, "evidence": safe,
                "peer_match": bool(peer_match), "stable": bool(stable)}
    except Exception:
        publish_and_check_peer(identity, None)
        return {"mode": "selected", "ready": False, "evidence": None,
                "peer_match": False, "stable": False}


__all__ = ["snapshot_evidence", "evidence_stable", "publish_and_check_peer",
           "observe_provider_mapping"]
