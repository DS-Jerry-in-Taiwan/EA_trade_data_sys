from types import SimpleNamespace

from service.infrastructure.mt5.mapping_evidence import (
    evidence_stable, publish_and_check_peer, snapshot_evidence,
)
from mt5docker.probe_provider_health import run as run_provider_probe


class Snapshot:
    provider = "native"
    config_revision = "route-7"
    mapping_digest = "mapping-digest"
    catalog_digest = "catalog-digest"
    session_fingerprint = "opaque-session"
    session_generation = 4
    mapping = {"XAUUSDm": "XAUUSDm"}
    ready = True

    def bound_to(self, fingerprint, generation):
        return self.session_fingerprint == fingerprint and self.session_generation == generation


def evidence(epoch="data-epoch", fingerprint="opaque-session", generation=4):
    return snapshot_evidence(
        Snapshot(), generation=generation, epoch=epoch, fingerprint=fingerprint,
        selected_provider="native", config_revision="route-7", expected_scope=("XAUUSDm",),
    )


def test_snapshot_evidence_is_bound_to_selected_session_and_scope():
    assert evidence()
    assert evidence(fingerprint="other") is None
    assert evidence(generation=5) is None
    assert snapshot_evidence(
        Snapshot(), generation=4, epoch="data", fingerprint="opaque-session",
        selected_provider="247", config_revision="route-7", expected_scope=("XAUUSDm",),
    ) is None
    assert snapshot_evidence(
        Snapshot(), generation=4, epoch="data", fingerprint="opaque-session",
        selected_provider="native", config_revision="route-7", expected_scope=("XAUUSDm", "EURUSDm"),
    ) is None


def test_data_and_execution_evidence_compare_shared_scope_not_process_epoch(tmp_path):
    data = evidence("data-epoch")
    execution = evidence("execution-epoch")
    assert data["epoch"] != execution["epoch"]
    assert not evidence_stable(data, execution)  # epochs must be stable locally, not cross-equal
    compare = ("provider", "config_revision", "mapping_digest", "catalog_digest", "session_fingerprint")
    assert all(data[key] == execution[key] for key in compare)
    assert not publish_and_check_peer("data", data, directory=tmp_path, now=100)
    assert publish_and_check_peer("execution", execution, directory=tmp_path, now=101)
    mismatch = dict(execution, provider="247")
    assert not publish_and_check_peer("execution", mismatch, directory=tmp_path, now=102)


def test_missing_or_stale_peer_fails_and_failed_observation_withdraws(tmp_path):
    data = evidence()
    assert not publish_and_check_peer("data", data, directory=tmp_path, now=100)
    assert not publish_and_check_peer("execution", data, directory=tmp_path, now=200)
    assert not publish_and_check_peer("data", None, directory=tmp_path, now=201)
    assert not (tmp_path / "data.json").exists()


def test_dual_get_probe_checks_each_process_stability_and_shared_selection():
    def health(evidence_value, *, ready=True, wrapped=False):
        data = {"status": "healthy" if ready else "not-ready", "ready": ready, "account_session": {
            "ready": True, "generation": evidence_value["generation"], "epoch": evidence_value["epoch"],
            "fingerprint": {"id": evidence_value["session_fingerprint"]}},
            "symbol_provider": {"mode": "selected", "ready": ready,
                "peer_match": ready, "stable": True, "evidence": evidence_value}}
        return {"schema_version": 1, "data": data} if wrapped else data
    responses = {
        "data": [health(evidence("data-epoch"), ready=False),
                 health(evidence("data-epoch")), health(evidence("data-epoch"))],
        "execution": [health(evidence("exec-epoch"), ready=False, wrapped=True),
                      health(evidence("exec-epoch"), wrapped=True),
                      health(evidence("exec-epoch"), wrapped=True)],
    }
    counts = {"data": 0, "execution": 0}
    def fetch(identity):
        index = counts[identity]
        counts[identity] += 1
        return 200, responses[identity][index]
    result = run_provider_probe(fetch, "native", "route-7")
    assert result["read_only_contract_pass"] is True
    assert result["process_local_evidence_stable"] is True
    assert result["provider_scope_matches"] is True
    assert sum(counts.values()) == 6
