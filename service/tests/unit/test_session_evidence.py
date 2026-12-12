from datetime import datetime, timedelta, timezone
import json

import pytest

from service.infrastructure.mt5.evidence import (
    COMPONENTS,
    EvidenceState,
    EvidenceStore,
    EvidenceValidationError,
    SessionEvidence,
)


NOW = datetime(2026, 12, 7, 12, 0, tzinfo=timezone.utc)


def make_evidence(generation=3, observed_at=NOW):
    states = {
        name: EvidenceState(
            state="ready",
            reason="verified",
            observed_at=observed_at,
            details={"source": "synthetic"},
        )
        for name in COMPONENTS
    }
    return SessionEvidence(
        generation=generation,
        observed_at=observed_at,
        components=states,
        config_revision="config-test-1",
        provenance={"source": "unit-test"},
    )


def test_snapshot_is_versioned_immutable_and_round_trips():
    evidence = make_evidence()
    assert evidence.schema_version == 1
    assert evidence.ready is True
    assert evidence.components["transport"].details["source"] == "synthetic"
    with pytest.raises(TypeError):
        evidence.components["transport"].details["source"] = "changed"

    restored = SessionEvidence.from_json(evidence.to_json())
    assert restored == evidence
    restored_dict = restored.to_dict()
    restored_dict["components"]["transport"]["details"]["source"] = "changed"
    assert evidence.components["transport"].details["source"] == "synthetic"


def test_generation_and_timestamp_validation_fails_closed():
    payload = make_evidence().to_dict()
    payload["generation"] = 0
    with pytest.raises(EvidenceValidationError):
        SessionEvidence.from_dict(payload)

    payload = make_evidence().to_dict()
    payload["observed_at"] = "2026-12-07T12:00:00"
    with pytest.raises(EvidenceValidationError):
        SessionEvidence.from_dict(payload)


def test_secret_fields_are_rejected():
    payload = make_evidence().to_dict()
    payload["provenance"]["login"] = "redacted"
    with pytest.raises(EvidenceValidationError, match="secret"):
        SessionEvidence.from_dict(payload)


def test_store_reads_stale_malformed_and_generation_mismatch_as_unavailable(tmp_path):
    store = EvidenceStore(tmp_path / "session.json", max_age_seconds=30)
    store.publish(make_evidence())
    assert store.load(now=NOW) == make_evidence()
    assert store.load(now=NOW, expected_generation=4) is None
    assert store.load(now=NOW + timedelta(seconds=31)) is None

    store.path.write_text("{not-json", encoding="utf-8")
    assert store.load(now=NOW) is None


def test_store_publish_is_atomic_and_public_json_contains_no_credentials(tmp_path):
    store = EvidenceStore(tmp_path / "session.json")
    evidence = make_evidence()
    store.publish(evidence)
    payload = json.loads(store.path.read_text(encoding="utf-8"))
    assert "password" not in json.dumps(payload).lower()
    assert not list(tmp_path.glob(".*.session.json.*"))

