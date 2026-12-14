"""Validation and construction helpers for the history/session wire contract.

This module is deliberately side effect free.  It accepts only the versioned
public fields and raises ``MetadataContractError`` for unknown fields/states;
callers must treat that error as unavailable metadata.
"""

from __future__ import annotations

from collections.abc import Mapping
from datetime import datetime, timezone


class MetadataContractError(ValueError):
    """The metadata payload is not safe to expose or consume."""


_ROOT = {"schema_version", "history", "session"}
# Issue 189: optional per-series readiness, computed by the gateway from the
# history fields. Old clients only read ``history`` and ``session``.
_READINESS = {"ready", "ready_reasons", "verified_from", "verified_until"}
READY_REASONS = (
    "heartbeat_stale",
    "state_not_ready",
    "session_state_unknown",
    "calendar_revision_unknown",
    "no_verified_range",
)
_HISTORY_REQUIRED = {
    "state", "logical_symbol", "source_symbol", "timeframe", "bars", "minimum_bars",
    "source_exhausted", "session_generation", "session_state", "provenance_id",
    "calendar_revision", "effective_from", "effective_until", "gaps",
}
_PROVIDER = {"provider", "config_revision", "mapping_digest", "catalog_digest"}
_HISTORY = _HISTORY_REQUIRED | {"session_fingerprint"} | _PROVIDER
_SESSION = {"state", "ready", "generation"}
_HISTORY_STATES = {"ready", "insufficient", "error"}
_SESSION_STATES = {"ready", "disconnected", "switch_detected"}
_TIMEFRAMES = {"M5", "M15", "H1", "D1"}
_HISTORY_SESSION_STATES = {"open", "closed", "unknown"}
_GAP_CLASSES = {"expected_session_break", "cache_backfill_gap", "unknown"}


def _object(value, required, allowed, name):
    if (not isinstance(value, Mapping)
            or not required <= set(value)
            or not set(value) <= allowed):
        raise MetadataContractError(f"{name} has unknown or missing fields")


def validate_history_session_metadata(payload: Mapping) -> dict:
    """Return a detached, validated payload or fail closed.

    Only an opaque session fingerprint is accepted; account login, credentials,
    and raw broker account objects remain outside this boundary. ``dict``
    copies prevent callers mutating the object after validation.
    """
    _object(payload, _ROOT, _ROOT | _READINESS, "metadata")
    readiness = set(payload) & _READINESS
    if readiness and readiness != _READINESS:
        raise MetadataContractError("incomplete series readiness")
    if payload["schema_version"] != 1 or isinstance(payload["schema_version"], bool):
        raise MetadataContractError("unsupported metadata schema version")
    history = payload["history"]
    session = payload["session"]
    _object(history, _HISTORY_REQUIRED, _HISTORY, "history")
    _object(session, _SESSION, _SESSION, "session")
    if history["state"] not in _HISTORY_STATES:
        raise MetadataContractError("unknown history state")
    if session["state"] not in _SESSION_STATES:
        raise MetadataContractError("unknown session state")
    for key, maximum in (("logical_symbol", 64), ("source_symbol", 128),
                         ("provenance_id", 256), ("calendar_revision", 256)):
        if not isinstance(history[key], str) or not 0 < len(history[key]) <= maximum:
            raise MetadataContractError(f"invalid history {key}")
    if _PROVIDER.intersection(history):
        if "session_fingerprint" not in history or any(
                not isinstance(history.get(key), str) or not history[key].strip()
                for key in _PROVIDER):
            raise MetadataContractError("incomplete history provider evidence")
    if "session_fingerprint" in history:
        value = history["session_fingerprint"]
        if not isinstance(value, str) or not 0 < len(value) <= 256:
            raise MetadataContractError("invalid history session_fingerprint")
    if history["timeframe"] not in _TIMEFRAMES:
        raise MetadataContractError("unknown timeframe")
    for key in ("bars", "minimum_bars", "session_generation"):
        value = history[key]
        minimum = 1 if key in {"minimum_bars", "session_generation"} else 0
        if isinstance(value, bool) or not isinstance(value, int) or value < minimum:
            raise MetadataContractError(f"invalid history {key}")
    if not isinstance(history["source_exhausted"], bool):
        raise MetadataContractError("invalid source_exhausted")
    if history["session_state"] not in _HISTORY_SESSION_STATES:
        raise MetadataContractError("unknown history session state")
    if history["effective_from"] is not None and not isinstance(history["effective_from"], str):
        raise MetadataContractError("invalid effective_from")
    if history["effective_until"] is not None and not isinstance(history["effective_until"], str):
        raise MetadataContractError("invalid effective_until")
    if not isinstance(history["gaps"], list):
        raise MetadataContractError("invalid history gaps")
    for gap in history["gaps"]:
        if not isinstance(gap, Mapping) or set(gap) != {"start", "end", "session_close", "session_reopen", "classification"}:
            raise MetadataContractError("invalid history gap fields")
        if gap["classification"] not in _GAP_CLASSES:
            raise MetadataContractError("unknown history gap classification")
        for key in ("start", "end"):
            if not isinstance(gap[key], str):
                raise MetadataContractError(f"invalid gap {key}")
        for key in ("session_close", "session_reopen"):
            if gap[key] is not None and not isinstance(gap[key], str):
                raise MetadataContractError(f"invalid gap {key}")
    if not isinstance(session["ready"], bool):
        raise MetadataContractError("invalid session ready")
    generation = session["generation"]
    if isinstance(generation, bool) or not isinstance(generation, int) or generation < 1:
        raise MetadataContractError("invalid session generation")
    if history["session_generation"] != generation:
        raise MetadataContractError("history and session generations differ")
    if session["state"] == "ready" and not session["ready"]:
        raise MetadataContractError("ready session must be marked ready")
    if session["state"] != "ready" and session["ready"]:
        raise MetadataContractError("non-ready session cannot be marked ready")
    result = {"schema_version": 1, "history": dict(history), "session": dict(session)}
    if readiness:
        _validate_readiness(payload)
        result.update({key: payload[key] for key in _READINESS})
        result["ready_reasons"] = list(payload["ready_reasons"])
    return result


def _validate_readiness(payload: Mapping) -> None:
    ready = payload["ready"]
    reasons = payload["ready_reasons"]
    if not isinstance(ready, bool):
        raise MetadataContractError("invalid series ready")
    if (not isinstance(reasons, list) or any(item not in READY_REASONS for item in reasons)
            or len(set(reasons)) != len(reasons)):
        raise MetadataContractError("invalid series ready_reasons")
    if ready == bool(reasons):
        raise MetadataContractError("series ready disagrees with ready_reasons")
    bounds = (payload["verified_from"], payload["verified_until"])
    if (bounds[0] is None) != (bounds[1] is None):
        raise MetadataContractError("incomplete verified range")
    if bounds[0] is None:
        if ready:
            raise MetadataContractError("ready series needs a verified range")
        return
    try:
        start, end = (_utc(value) for value in bounds)
    except (TypeError, ValueError) as exc:
        raise MetadataContractError("invalid verified range") from exc
    if start >= end:
        raise MetadataContractError("invalid verified range")


def _utc(value) -> datetime:
    if not isinstance(value, str):
        raise TypeError("timestamp must be a string")
    parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    if parsed.tzinfo is None:
        raise ValueError("timestamp must be timezone-aware")
    return parsed.astimezone(timezone.utc)


def _wire(value: datetime) -> str:
    return value.isoformat().replace("+00:00", "Z")


def verified_range(history: Mapping) -> tuple[str | None, str | None]:
    """Return the longest tail of the series where every gap is expected.

    The range starts at the first bar after the last gap that is not an
    ``expected_session_break`` (or at ``effective_from`` when there is no
    such gap) and ends at ``effective_until``. Any missing or malformed
    timestamp, or a range with fewer than two bars, gives ``(None, None)``:
    fail closed.
    """
    try:
        start = _utc(history.get("effective_from"))
        end = _utc(history.get("effective_until"))
        for gap in history.get("gaps") or ():
            # Validate every gap, expected or not: a malformed gap fails closed.
            gap_start = _utc(gap.get("start"))
            gap_end = _utc(gap.get("end"))
            if gap_start >= gap_end:
                return None, None
            if gap.get("classification") == "expected_session_break":
                continue
            if gap_end > start:
                start = gap_end
    except (AttributeError, TypeError, ValueError):
        return None, None
    if start >= end:
        # One bar (or none) after the last unverified gap is not a range.
        return None, None
    return _wire(start), _wire(end)


def series_readiness(history: Mapping, fresh: bool) -> dict:
    """Return the per-series readiness fields (issue 189).

    ``ready`` is true only when the heartbeat is fresh, the cache state is
    ``ready``, ``session_state`` and ``calendar_revision`` are known, and the
    series has a verified range. It does not require an open session.
    """
    verified_from, verified_until = verified_range(history)
    reasons = []
    if fresh is not True:
        reasons.append("heartbeat_stale")
    if history.get("state") != "ready":
        reasons.append("state_not_ready")
    if history.get("session_state") not in {"open", "closed"}:
        reasons.append("session_state_unknown")
    revision = history.get("calendar_revision")
    if not isinstance(revision, str) or not revision.strip() or revision == "unknown":
        reasons.append("calendar_revision_unknown")
    if verified_from is None:
        reasons.append("no_verified_range")
    return {
        "ready": not reasons,
        "ready_reasons": reasons,
        "verified_from": verified_from,
        "verified_until": verified_until,
    }


__all__ = [
    "MetadataContractError", "READY_REASONS", "series_readiness",
    "validate_history_session_metadata", "verified_range",
]
