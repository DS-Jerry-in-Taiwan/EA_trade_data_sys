from pathlib import Path

import yaml


# Resolve from this file so the test does not depend on the working directory
# or on a host-specific release directory.
REPO_ROOT = Path(__file__).resolve().parents[3]
COMPOSE_FILES = (REPO_ROOT / "mt5docker" / "compose.yaml",)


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


def test_quote_sessions_mount_follows_mt5_data_dir():
    # Data must read the EA export from the same host directory that
    # mt5-server mounts, never from a host-specific absolute path.
    document = yaml.safe_load(COMPOSE_FILES[0].read_text(encoding="utf-8"))
    server_sources = {
        str(item).rsplit(":/", 1)[0]
        for item in document["services"]["mt5-server"]["volumes"]
        if str(item).startswith("${MT5_DATA_DIR")
    }
    assert server_sources == {"${MT5_DATA_DIR:-./MT5_Data}"}
    mounts = [
        str(item)
        for item in document["services"]["trade-data-service"]["volumes"]
        if ":/run/trade-data/quote-sessions" in str(item)
    ]
    assert mounts == [
        "${MT5_DATA_DIR:-./MT5_Data}/MQL5/Files/QuoteSessions:/run/trade-data/quote-sessions:ro"
    ]
