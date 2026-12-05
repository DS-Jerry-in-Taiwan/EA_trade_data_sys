"""Run the two production Flask composition roots in separate OS processes."""

import json
import multiprocessing
import os
import sys
import time
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace

import yaml


def _serve(role, settings_file, runtime, pipe):
    # Imports below load settings and construct the actual entrypoint singletons.
    os.environ.update(TRADE_DATA_CONFIG=str(settings_file),
                      MT5_SETTINGS_PATH=str(settings_file),
                      PROVIDER_EVIDENCE_DIR=str(runtime / "peer"),
                      READONLY_API_KEY="synthetic-readonly",
                      EXECUTION_AUTHORIZATION_DB=str(runtime / "auth.sqlite"),
                      EXECUTION_IDEMPOTENCY_DB=str(runtime / "orders.sqlite"))
    from service.infrastructure.status.component_status import atomic_write_status
    if role == "data":
        from service.entrypoints import api_gateway as server
    else:
        from service.entrypoints import execution_server as server

    terminal = SimpleNamespace(
        account_info=lambda: SimpleNamespace(login=123, server="Synthetic Demo", trade_mode=0),
        symbols_get=lambda: [SimpleNamespace(name=s) for s in ("XAUUSDm", "XAUUSD247m")],
    )
    client = server.mt5_client
    if role == "execution":
        # This process has seen an unavailable terminal before the same Demo
        # appears. Its local generation legitimately differs from Data's.
        client.session_guard.observe_account_info(None)
    client._connector_factory = lambda **_: SimpleNamespace(connect=lambda: terminal)
    transport = server.app.test_client()
    try:
        while True:
            command = pipe.recv()
            if command == "stop":
                break
            if command == "workers":
                # Supply matching fresh worker status and an IPC observation.
                assert client.ensure_connected()
                client.init_resolver(["XAUUSDm"])
                snap = client.mapping_snapshot
                evidence = {k: getattr(snap, k) for k in (
                    "provider", "config_revision", "mapping_digest", "catalog_digest",
                    "session_fingerprint", "session_generation")}
                evidence["session_epoch"] = "tick-worker-boot"
                ctx = server.gateway.context
                atomic_write_status(ctx.tick_status_path, "tick_service", "healthy", **evidence)
                atomic_write_status(ctx.history_status_path, "history_service", "healthy",
                                    storage_id=ctx.history_storage_id, **evidence)
                now = datetime.now(timezone.utc).isoformat()
                consumer = ctx.tick_consumer
                consumer._connected = True
                event = dict(evidence, version=1, type="tick", symbol="XAUUSDm", bid=1, ask=2,
                             last=1, volume=1, received_at=now, source_time=now)
                consumer._accept_line(json.dumps(event).encode())
                pipe.send(True)
            else:
                response = transport.get("/api/v1/health",
                                         headers={"X-API-Key": "synthetic-readonly"})
                body = response.get_json()
                if command == "wire-health":
                    pipe.send((response.status_code, body))
                    continue
                body = body.get("data", body)
                pipe.send((response.status_code, body["ready"], body["symbol_provider"]))
    finally:
        client.shutdown()
        pipe.close()


@contextmanager
def _process(role, settings_file, runtime):
    context = multiprocessing.get_context("spawn")
    parent, child = context.Pipe()
    process = context.Process(target=_serve, args=(role, settings_file, runtime, child))
    # spawn re-imports this module as ``tests.unit...`` from the parent's sys.path.
    # Put the directory that holds this ``tests`` package first, so another
    # ``tests`` package (the TradeBot contract root) cannot shadow it.
    test_root = str(Path(__file__).resolve().parents[2])
    sys.path.insert(0, test_root)
    try:
        process.start()
    finally:
        sys.path.remove(test_root)
    child.close()

    def command(value):
        parent.send(value)
        assert parent.poll(10), f"{role} timeout"
        return parent.recv()

    try:
        yield command
    finally:
        if process.is_alive():
            parent.send("stop")
        process.join(5)
        if process.is_alive():
            process.terminate()
            process.join()
        parent.close()
        assert process.exitcode == 0


def _settings(root, provider):
    from service.infrastructure.mt5.session import AccountSessionGuard
    status = AccountSessionGuard().observe_account_info(
        {"login": 123, "server": "Synthetic Demo", "trade_mode": 0},
        demo_trade_mode=0, real_trade_mode=2,
    )
    path = root / f"{provider}.yaml"
    path.write_text(yaml.safe_dump({
        "symbol_routing": {"provider": provider, "config_revision": f"rev-{provider}",
                           "session_fingerprint": status["fingerprint"]["id"],
                           "providers": {"A": {"XAUUSDm": "XAUUSDm"},
                                         "B": {"XAUUSDm": "XAUUSD247m"}}},
        "tick_service": {"symbols": ["XAUUSDm"], "status_path": str(root / "ticks.json")},
        "history_service": {"symbols": [{"name": "XAUUSDm", "timeframes": ["M5"]}],
                            "status_path": str(root / "history.json"), "data_path": str(root)},
    }))
    return path


def _both_ready(data, execution):
    deadline = time.monotonic() + 6
    while True:
        left, right = data("health"), execution("health")
        if left[0] == right[0] == 200:
            break
        assert time.monotonic() < deadline, (left, right)
        time.sleep(0.1)
    assert left[1] and right[1]
    for key in ("provider", "config_revision", "mapping_digest", "catalog_digest",
                "session_fingerprint"):
        assert left[2]["evidence"][key] == right[2]["evidence"][key]
    assert left[2]["evidence"]["generation"] != right[2]["evidence"]["generation"]
    assert left[2]["evidence"]["epoch"] != right[2]["evidence"]["epoch"]
    from mt5docker.probe_provider_health import run
    checks = run(lambda role: (data if role == "data" else execution)("wire-health"),
                 left[2]["evidence"]["provider"], left[2]["evidence"]["config_revision"])
    assert checks["read_only_contract_pass"], checks
    return left[2]["evidence"]


def test_same_account_rolling_provider_switch(tmp_path):
    a, b = (_settings(tmp_path, provider) for provider in ("A", "B"))
    with _process("execution", a, tmp_path) as old_execution:
        with _process("data", a, tmp_path) as old_data:
            old_data("workers")
            first = _both_ready(old_data, old_execution)
        with _process("data", b, tmp_path) as new_data:
            new_data("workers")
            assert new_data("health")[0] == 503
            assert old_execution("health")[0] == 503
    with _process("data", b, tmp_path) as new_data, _process("execution", b, tmp_path) as new_exec:
        new_data("workers")
        second = _both_ready(new_data, new_exec)
    assert first["session_fingerprint"] == second["session_fingerprint"]
    assert first["mapping_digest"] != second["mapping_digest"]


def test_spawned_process_survives_a_shadowing_tests_package(tmp_path, monkeypatch):
    # The TradeBot checkout used by EXECUTION_BOT_CONTRACT_ROOT has its own
    # top-level ``tests`` package. test_execution_api puts it first on sys.path.
    shadow = tmp_path / "shadow"
    (shadow / "tests").mkdir(parents=True)
    (shadow / "tests" / "__init__.py").write_text("")
    monkeypatch.syspath_prepend(str(shadow))
    with _process("data", _settings(tmp_path, "A"), tmp_path) as data:
        assert data("workers") is True
