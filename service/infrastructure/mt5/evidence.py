"""Versioned, fail-closed evidence shared by MT5 readers.

The evidence file is a small public contract.  It contains state and opaque
provenance only.  Account credentials, login numbers and raw MT5 responses
are deliberately rejected at this boundary.
"""

from __future__ import annotations

import json
import os
import tempfile
import fcntl
from collections.abc import Mapping
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from types import MappingProxyType


SCHEMA_VERSION = 1
COMPONENTS = (
    "transport", "account_session", "symbol_catalog", "tick",
    "history", "calendar", "gateway",
)
_STATES = frozenset({
    "unknown", "ready", "degraded", "unavailable", "error", "stale",
    "not_ready", "disconnected", "switch_detected",
})
_SECRET_NAMES = frozenset({
    "password", "passwd", "secret", "token", "api_key", "apikey", "key",
    "login", "account", "account_number", "credentials", "raw_account_info",
})


class EvidenceError(ValueError):
    """Base error for invalid evidence."""


class EvidenceValidationError(EvidenceError):
    """A payload does not conform to the evidence contract."""


class EvidenceUnavailable(EvidenceError):
    """Evidence is absent, malformed, stale, or superseded."""


EvidenceUnavailableError = EvidenceUnavailable


def _utc(value: str | datetime) -> str:
    if isinstance(value, datetime):
        if value.tzinfo is None:
            raise EvidenceValidationError("timestamps must be timezone aware")
        value = value.astimezone(timezone.utc).isoformat().replace("+00:00", "Z")
    if not isinstance(value, str):
        raise EvidenceValidationError("timestamp must be an ISO-8601 string")
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError as exc:
        raise EvidenceValidationError("invalid timestamp") from exc
    if parsed.tzinfo is None:
        raise EvidenceValidationError("timestamps must be timezone aware")
    return parsed.astimezone(timezone.utc).isoformat().replace("+00:00", "Z")


def _freeze(value):
    if isinstance(value, Mapping):
        return MappingProxyType({str(k): _freeze(v) for k, v in value.items()})
    if isinstance(value, list):
        return tuple(_freeze(v) for v in value)
    if isinstance(value, tuple):
        return tuple(_freeze(v) for v in value)
    return value


def _thaw(value):
    if isinstance(value, Mapping):
        return {k: _thaw(v) for k, v in value.items()}
    if isinstance(value, (tuple, list)):
        return [_thaw(v) for v in value]
    return value


def _check_public(value, path="evidence"):
    if isinstance(value, Mapping):
        for key, item in value.items():
            name = str(key).casefold()
            if name in _SECRET_NAMES or any(part in name for part in ("password", "credential", "api_key")):
                raise EvidenceValidationError(f"secret field is not allowed at {path}.{key}")
            _check_public(item, f"{path}.{key}")
    elif isinstance(value, (list, tuple)):
        for index, item in enumerate(value):
            _check_public(item, f"{path}[{index}]")


@dataclass(frozen=True)
class EvidenceState:
    """One independently observed component state."""

    state: str = "unknown"
    reason: str | None = None
    observed_at: str | None = None
    details: Mapping = field(default_factory=dict)

    def __post_init__(self):
        if self.state not in _STATES:
            raise EvidenceValidationError(f"unknown component state: {self.state!r}")
        if self.reason is not None and (not isinstance(self.reason, str) or len(self.reason) > 256):
            raise EvidenceValidationError("invalid state reason")
        if self.observed_at is not None:
            object.__setattr__(self, "observed_at", _utc(self.observed_at))
        details = dict(self.details) if isinstance(self.details, Mapping) else None
        if details is None:
            raise EvidenceValidationError("state details must be an object")
        _check_public(details, "state.details")
        object.__setattr__(self, "details", _freeze(details))

    def to_dict(self):
        result = {"state": self.state, "reason": self.reason, "observed_at": self.observed_at}
        result["details"] = _thaw(self.details)
        return result

    @classmethod
    def from_dict(cls, value):
        if not isinstance(value, Mapping) or set(value) != {"state", "reason", "observed_at", "details"}:
            raise EvidenceValidationError("invalid component evidence fields")
        return cls(**dict(value))


@dataclass(frozen=True)
class SessionEvidence:
    """Immutable snapshot published by the MT5 session owner."""

    generation: int
    observed_at: str
    components: Mapping[str, EvidenceState] | None = None
    config_revision: str | None = None
    provenance: Mapping = field(default_factory=dict)
    schema_version: int = SCHEMA_VERSION
    # Named component aliases keep the contract ergonomic for callers while
    # ``components`` remains the canonical wire representation.
    transport: EvidenceState | Mapping | None = None
    account_session: EvidenceState | Mapping | None = None
    symbol_catalog: EvidenceState | Mapping | None = None
    tick: EvidenceState | Mapping | None = None
    history: EvidenceState | Mapping | None = None
    calendar: EvidenceState | Mapping | None = None
    gateway: EvidenceState | Mapping | None = None
    config_provenance: Mapping | None = None

    def __post_init__(self):
        if self.schema_version != SCHEMA_VERSION or isinstance(self.schema_version, bool):
            raise EvidenceValidationError("unsupported evidence schema version")
        if isinstance(self.generation, bool) or not isinstance(self.generation, int) or self.generation < 1:
            raise EvidenceValidationError("generation must be a positive integer")
        object.__setattr__(self, "observed_at", _utc(self.observed_at))
        supplied = {name: getattr(self, name) for name in COMPONENTS if getattr(self, name) is not None}
        if self.components is None:
            if set(supplied) != set(COMPONENTS):
                raise EvidenceValidationError("all evidence components are required")
            source_components = supplied
        else:
            if not isinstance(self.components, Mapping) or set(self.components) != set(COMPONENTS):
                raise EvidenceValidationError("all evidence components are required")
            if supplied and supplied != dict(self.components):
                raise EvidenceValidationError("component aliases disagree with components")
            source_components = self.components
        states = {}
        for name in COMPONENTS:
            value = source_components[name]
            states[name] = value if isinstance(value, EvidenceState) else EvidenceState.from_dict(value)
        object.__setattr__(self, "components", MappingProxyType(states))
        for name, state in states.items():
            object.__setattr__(self, name, state)
        if self.config_revision is not None and (not isinstance(self.config_revision, str) or not self.config_revision):
            raise EvidenceValidationError("invalid config revision")
        if self.config_provenance is not None:
            if self.provenance and dict(self.provenance) != dict(self.config_provenance):
                raise EvidenceValidationError("provenance aliases disagree")
            provenance_source = self.config_provenance
        else:
            provenance_source = self.provenance
        provenance = dict(provenance_source) if isinstance(provenance_source, Mapping) else None
        if provenance is None:
            raise EvidenceValidationError("provenance must be an object")
        _check_public(provenance, "provenance")
        object.__setattr__(self, "provenance", _freeze(provenance))
        object.__setattr__(self, "config_provenance", self.provenance)

    @property
    def ready(self):
        return all(item.state == "ready" for item in self.components.values())

    def to_dict(self):
        return {
            "schema_version": self.schema_version,
            "generation": self.generation,
            "observed_at": self.observed_at,
            "config_revision": self.config_revision,
            "provenance": _thaw(self.provenance),
            "components": {name: state.to_dict() for name, state in self.components.items()},
        }

    def to_json(self):
        return json.dumps(self.to_dict(), sort_keys=True, separators=(",", ":"))

    @classmethod
    def from_dict(cls, value):
        if not isinstance(value, Mapping):
            raise EvidenceValidationError("evidence must be an object")
        expected = {"schema_version", "generation", "observed_at", "config_revision", "provenance", "components"}
        if set(value) != expected:
            raise EvidenceValidationError("unknown or missing evidence fields")
        _check_public(value)
        return cls(**dict(value))

    @classmethod
    def from_json(cls, value):
        try:
            payload = json.loads(value)
        except (TypeError, json.JSONDecodeError) as exc:
            raise EvidenceValidationError("malformed evidence JSON") from exc
        return cls.from_dict(payload)


EvidenceSnapshot = SessionEvidence


class EvidenceStore:
    """Atomic JSON store that returns no evidence on any unsafe read."""

    def __init__(self, path: str | os.PathLike, *, max_age_seconds: float = 120.0):
        self.path = Path(path)
        self.max_age_seconds = float(max_age_seconds)
        if self.max_age_seconds < 0:
            raise ValueError("max_age_seconds must be non-negative")

    def publish(self, evidence: SessionEvidence):
        if not isinstance(evidence, SessionEvidence):
            raise TypeError("publish expects SessionEvidence")
        self.path.parent.mkdir(parents=True, exist_ok=True)
        fd, temporary = tempfile.mkstemp(prefix=f".{self.path.name}.", dir=self.path.parent)
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as stream:
                stream.write(evidence.to_json())
                stream.flush()
                os.fsync(stream.fileno())
            os.replace(temporary, self.path)
        finally:
            if os.path.exists(temporary):
                os.unlink(temporary)

    write = publish

    def load(self, *, expected_generation: int | None = None, now: datetime | None = None):
        try:
            payload = self.path.read_text(encoding="utf-8")
            evidence = SessionEvidence.from_json(payload)
            if expected_generation is not None and evidence.generation != expected_generation:
                return None
            current = datetime.now(timezone.utc) if now is None else now
            if current.tzinfo is None:
                return None
            observed = datetime.fromisoformat(evidence.observed_at.replace("Z", "+00:00"))
            age = (current.astimezone(timezone.utc) - observed).total_seconds()
            if age < 0 or age > self.max_age_seconds:
                return None
            return evidence
        except (OSError, EvidenceError, TypeError, ValueError, OverflowError):
            return None

    def update_component(self, name: str, state: EvidenceState, *, generation=None,
                         config_revision=None):
        """Merge one worker state while preserving the other component facts."""
        if name not in COMPONENTS or not isinstance(state, EvidenceState):
            raise EvidenceValidationError("invalid evidence component update")
        self.path.parent.mkdir(parents=True, exist_ok=True)
        lock_path = self.path.with_name(f".{self.path.name}.lock")
        with open(lock_path, "a+", encoding="utf-8") as lock:
            fcntl.flock(lock.fileno(), fcntl.LOCK_EX)
            current = None
            try:
                if self.path.exists():
                    current = SessionEvidence.from_json(self.path.read_text(encoding="utf-8"))
            except (OSError, EvidenceError):
                current = None
            now = datetime.now(timezone.utc)
            if current is None:
                unknown = EvidenceState(state="unknown", reason="not_observed", observed_at=now, details={})
                current = SessionEvidence(
                    generation=max(1, int(generation or 1)), observed_at=now,
                    components={component: unknown for component in COMPONENTS},
                    config_revision=config_revision,
                    provenance={"publisher": "worker"},
                )
            next_generation = max(current.generation, int(generation or current.generation))
            components = dict(current.components)
            components[name] = state
            updated = SessionEvidence(
                generation=next_generation, observed_at=now, components=components,
                config_revision=config_revision or current.config_revision,
                provenance=dict(current.provenance),
            )
            self.publish(updated)
            fcntl.flock(lock.fileno(), fcntl.LOCK_UN)
            return updated

    read = load

    def require(self, *, expected_generation: int | None = None, now: datetime | None = None):
        """Return fresh evidence or raise a stable fail-closed error."""
        evidence = self.load(expected_generation=expected_generation, now=now)
        if evidence is None:
            raise EvidenceUnavailable("session evidence unavailable")
        return evidence


AtomicEvidenceStore = EvidenceStore


def validate_evidence(value) -> SessionEvidence:
    """Validate and detach a mapping or JSON evidence payload."""
    if isinstance(value, SessionEvidence):
        return SessionEvidence.from_dict(value.to_dict())
    if isinstance(value, str):
        return SessionEvidence.from_json(value)
    return SessionEvidence.from_dict(value)


__all__ = [
    "SCHEMA_VERSION", "COMPONENTS", "EvidenceError", "EvidenceValidationError",
    "EvidenceUnavailable", "EvidenceUnavailableError", "EvidenceState",
    "SessionEvidence", "EvidenceSnapshot", "EvidenceStore", "AtomicEvidenceStore",
    "validate_evidence",
]
