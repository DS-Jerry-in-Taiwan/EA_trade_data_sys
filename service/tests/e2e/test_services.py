"""
Layer B: Background Service Verification (8 tests)
====================================================
Verify the three background services (tick_service, history_service,
api_gateway) are running, their logs are error-free, and data is fresh.
"""
import json
import pytest
import pandas as pd
from datetime import datetime, timezone
from pathlib import Path
from service.config import load_settings


SERVICES = ["tick_service", "history_service", "api_gateway"]
LOGS = {s: f"/app/service/logs/{s}.log" for s in SERVICES}
PROCESS_MODULES = {
    "tick_service": "service.entrypoints.tick_worker",
    "history_service": "service.entrypoints.history_worker",
    "api_gateway": "service.entrypoints.api_gateway",
}


def _service_pid(docker_exec, module):
    """Get PID of the process containing the exact ``-m <module>`` pair."""
    r = docker_exec("ps -eo pid=,args=")
    stdout = r.stdout
    if not stdout:
        return ""
    for line in stdout.splitlines():
        parts = line.strip().split()
        if not parts:
            continue
        argv = parts[1:]
        if any(argv[index:index + 2] == ["-m", module]
               for index in range(len(argv) - 1)):
            return parts[0]
    return ""


def test_tick_service_running(docker_exec):
    """tick_service background process must have a PID"""
    pid = _service_pid(docker_exec, PROCESS_MODULES["tick_service"])
    assert pid, "tick_service is not running (no PID found)"


def test_history_service_running(docker_exec):
    """history_service background process must have a PID"""
    pid = _service_pid(docker_exec, PROCESS_MODULES["history_service"])
    assert pid, "history_service is not running (no PID found)"


def test_api_gateway_running(docker_exec):
    """api_gateway background process must have a PID"""
    pid = _service_pid(docker_exec, PROCESS_MODULES["api_gateway"])
    assert pid, "api_gateway is not running (no PID found)"


@pytest.mark.parametrize("svc", SERVICES)
def test_service_log_no_errors(docker_exec, svc):
    """Check that service logs contain no ERROR/Traceback keywords (last 100 lines)"""
    r = docker_exec(f"tail -100 {LOGS[svc]} 2>/dev/null || echo 'LOG_NOT_FOUND'")
    if "LOG_NOT_FOUND" in r.stdout:
        pytest.skip(f"Log file {LOGS[svc]} not found")
    errors = []
    for line in r.stdout.split("\n"):
        if any(kw in line for kw in ["ERROR", "Traceback", "Error", "traceback"]):
            errors.append(line.strip())
    errors = [e for e in errors if "DeprecationWarning" not in e]
    assert len(errors) == 0, f"{svc} log contains errors: {errors[:5]}"


def test_tick_data_freshness(docker_exec):
    """Latest tick data must have been updated within the last 120 seconds"""
    r = docker_exec("cat /app/service/data/ticks/latest.json 2>/dev/null || echo '{}'")
    data = json.loads(r.stdout) if r.stdout.strip() else {}
    if not data:
        pytest.skip("No tick data yet (latest.json empty)")
    first_key = list(data.keys())[0]
    ts_str = data[first_key].get("time", "")
    if not ts_str:
        pytest.skip("No timestamp in tick data")
    ts = datetime.fromisoformat(ts_str.replace("Z", "+00:00"))
    delta = (datetime.now(timezone.utc) - ts).total_seconds()
    assert delta < 120, \
        f"Tick data is {delta:.0f}s old (threshold: 120s). " \
        f"Symbol={first_key}, time={ts_str}"


# Bound for a series whose broker session is closed (weekend or holiday).
CLOSED_SESSION_MAX_AGE_SECONDS = 259200


def test_history_data_freshness(history_session_states):
    """Latest history CSV entry must be within the last 900 seconds.

    M5 bars complete 5 min after their timestamp + cycle timing,
    so data up to 10-12 min old is expected during normal operation.
    When the service reports the series ``session_state`` as ``closed``,
    the bound is 3 days instead.
    """
    history = load_settings().history_service
    paths = [Path(history.data_path) / f"{item.name}_M5.csv"
             for item in history.symbols if "M5" in item.timeframes]
    assert paths, "No M5 history caches configured"
    for path in paths:
        df = pd.read_csv(path)
        assert not df.empty, f"Configured cache is empty: {path.name}"
        last_time = pd.to_datetime(df["time"].iloc[-1], utc=True)
        delta = (datetime.now(timezone.utc) - last_time).total_seconds()
        closed = history_session_states.get(path.stem) == "closed"
        maximum_age = CLOSED_SESSION_MAX_AGE_SECONDS if closed else 900
        assert delta < maximum_age, (
            f"Configured history {path.name} is {delta:.0f}s old "
            f"(session {'closed' if closed else 'open'}, limit {maximum_age}s)")
