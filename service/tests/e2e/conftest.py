"""
Shared test fixtures for E2E tests.

All fixtures detect whether they run inside the trade-data-service container
(no docker CLI available) or from the host, adapting subprocess calls accordingly.
"""

import os
import shutil
import subprocess
import pytest
import requests

_IN_CONTAINER = shutil.which("docker") is None


@pytest.fixture(scope="session")
def api_base() -> str:
    """Return the base URL for the API Gateway."""
    host = "localhost" if _IN_CONTAINER else "localhost"
    return f"http://{host}:8090/api/v1"


@pytest.fixture
def api(api_base):
    """Shortcut to make GET requests to the API Gateway."""
    def _get(path, headers=None):
        return requests.get(f"{api_base}{path}", headers=headers, timeout=10)
    return _get


@pytest.fixture(scope="session")
def history_session_states(api_base) -> dict:
    """Map ``SYMBOL_TF`` to the series ``session_state`` the service reports.

    The history worker derives ``session_state`` from the broker quote
    schedule. A series missing from the answer is not in the map, so the
    caller applies the open-market rule (fail closed).
    """
    try:
        payload = requests.get(f"{api_base}/rates/status", timeout=10).json()
    except (requests.RequestException, ValueError):
        return {}
    states = {}
    for key, entry in (payload.get("history") or {}).items():
        history = entry.get("history") if isinstance(entry, dict) else None
        if isinstance(history, dict) and isinstance(history.get("session_state"), str):
            states[key.replace(":", "_")] = history["session_state"]
    return states


@pytest.fixture
def readonly_headers():
    """Return readonly API headers when READONLY_API_KEY is configured."""
    key = os.getenv("READONLY_API_KEY")
    return {"X-API-Key": key} if key else {}


@pytest.fixture(scope="session")
def settings() -> dict:
    """Read key fields from /app/service/config/settings.yaml (inside container)."""
    import yaml
    try:
        with open("/app/service/config/settings.yaml") as f:
            cfg = yaml.safe_load(f)
    except FileNotFoundError:
        cfg = {}
    return cfg


@pytest.fixture
def docker_exec():
    """Run a bash command inside the trade-data-service container.

    Returns a function: docker_exec(cmd) -> subprocess.CompletedProcess
    """
    def _exec(cmd):
        if _IN_CONTAINER:
            return subprocess.run(
                ["bash", "-c", cmd],
                capture_output=True, text=True, timeout=15
            )
        else:
            return subprocess.run(
                ["docker", "exec", "trade-data-service", "bash", "-c", cmd],
                capture_output=True, text=True, timeout=15
            )
    return _exec


@pytest.fixture(scope="session")
def csv_paths(settings) -> dict:
    """Discover available history CSV files."""
    import glob
    base = "/app/service/data/history"
    paths = glob.glob(f"{base}/*.csv")
    if not paths:
        return {}
    result = {}
    for p in sorted(paths):
        name = os.path.basename(p).replace(".csv", "")
        parts = name.split("_")
        sym = parts[0]
        tf = parts[1] if len(parts) > 1 else "unknown"
        result.setdefault(sym, []).append(p)
    return result
