from pathlib import Path

import yaml


COMPOSE_FILES = (
    Path("runtime/releases/exness-59c4c1d/app/mt5docker/compose.yaml"),
    Path("runtime/releases/exness-59c4c1d/site/compose.exness.yaml"),
)


def test_data_and_execution_share_owner_socket_volume():
    for path in COMPOSE_FILES:
        document = yaml.safe_load(path.read_text(encoding="utf-8"))
        assert "trade-data-runtime" in document["volumes"]
        for name in ("trade-data-service", "execution-service"):
            service = document["services"][name]
            environment = service.get("environment", {})
            if isinstance(environment, list):
                environment = dict(
                    item.split("=", 1) if "=" in item else (item, None)
                    for item in environment
                )
            assert environment["MT5_OWNER_SOCKET"] == "/run/trade-data/mt5-owner.sock"
            assert any("trade-data-runtime" in str(item) for item in service["volumes"])


def test_execution_mutation_stays_disabled():
    document = yaml.safe_load(COMPOSE_FILES[0].read_text(encoding="utf-8"))
    assert document["services"]["execution-service"]["environment"]["EXECUTION_MUTATION_ENABLED"] == "false"
