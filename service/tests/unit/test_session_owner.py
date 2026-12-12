import json
import socket
import threading
import time
from collections import namedtuple

import pytest

from service.infrastructure.mt5.session_owner import (
    MAX_REQUEST_BYTES,
    SessionOwner,
)


Account = namedtuple("Account", "login server balance equity margin")
Tick = namedtuple("Tick", "time bid ask last volume")


class FakeMT5:
    TIMEFRAME_M5 = 5

    def __init__(self):
        self.account = Account(12345, "demo", 10.0, 11.0, 1.0)
        self.calls = []

    def account_info(self):
        self.calls.append("account_info")
        return self.account

    def symbol_info_tick(self, symbol):
        self.calls.append(("tick", symbol))
        return Tick(100, 1.1, 1.2, 1.15, 2)

    def copy_rates_from_pos(self, symbol, timeframe, start, count):
        self.calls.append(("history", symbol, timeframe, start, count))
        return [{"time": 100, "close": 1.2}]

    def copy_rates_range(self, symbol, timeframe, date_from, date_to):
        self.calls.append(("history_range", symbol, timeframe, date_from, date_to))
        return [{"time": 100, "close": 1.2}]


class FakeClient:
    def __init__(self, mt5=None):
        self.mt5 = mt5 or FakeMT5()
        self.connected = 0
        self.resolver = False
        self.resolved = []
        self.shutdown_calls = 0

    def ensure_connected(self):
        self.connected += 1
        return True

    def session_status(self):
        return {"state": "ready", "ready": True, "generation": 1}

    def init_resolver(self, symbols):
        self.resolver = True
        self.resolver_symbols = tuple(symbols)

    def resolve(self, symbol):
        self.resolved.append(symbol)
        return f"broker-{symbol}"

    def call(self, function):
        return function(self.mt5)

    def shutdown(self):
        self.shutdown_calls += 1


def request(owner, payload):
    return owner.handle_line(json.dumps(payload).encode())


def test_allowlisted_reads_are_dispatched_without_credentials():
    client = FakeClient()
    owner = SessionOwner(client=client, configured_symbols=("XAUUSDm",))

    assert request(owner, {"op": "status"})["result"]["ready"] is True
    account = request(owner, {"op": "account_info"})
    assert account["ok"] is True
    assert account["result"]["server"] == "demo"
    assert "login" not in account["result"]

    resolved = request(owner, {"op": "symbol_resolve", "symbol": "XAUUSDm"})
    assert resolved["result"] == {
        "logical_symbol": "XAUUSDm", "broker_symbol": "broker-XAUUSDm"
    }
    tick = request(owner, {"op": "tick", "symbol": "XAUUSDm"})
    assert tick["result"]["tick"]["bid"] == 1.1
    history = request(owner, {
        "op": "history_read", "symbol": "XAUUSDm", "timeframe": "M5",
        "start_pos": 0, "count": 2,
    })
    assert history["result"]["bars"] == [{"time": 100, "close": 1.2}]
    assert client.mt5.calls[-1] == ("history", "broker-XAUUSDm", 5, 0, 2)
    ranged = request(owner, {
        "op": "history_range", "symbol": "XAUUSDm", "timeframe": "M5",
        "from_dt": "2026-01-01T00:00:00+00:00", "to_dt": "2026-01-01T01:00:00+00:00",
    })
    assert ranged["ok"] is True
    assert ranged["result"]["bars"] == [{"time": 100, "close": 1.2}]


def test_unknown_malformed_and_oversized_requests_fail_closed():
    owner = SessionOwner(client=FakeClient())
    assert owner.handle_line(b'{"op":"positions"}') ["error"]["code"] == "operation_not_allowed"
    assert owner.handle_line(b"not-json")["error"]["code"] == "malformed_request"
    assert owner.handle_line(b"x" * (MAX_REQUEST_BYTES + 1))["error"]["code"] == "request_too_large"
    assert request(owner, {"op": "tick", "symbol": "XAUUSDm", "unexpected": {"x": 1}})["ok"] is True
    assert request(owner, {"op": "tick"})["error"]["code"] == "invalid_request"


def test_execution_mutation_operations_are_not_allowlisted():
    owner = SessionOwner(client=FakeClient())
    for operation in ("order_check", "order_send", "positions", "cancel"):
        response = owner.handle_line(json.dumps({"op": operation}).encode())
        assert response["error"]["code"] == "operation_not_allowed"


def test_socket_accepts_ndjson_and_removes_only_owned_socket(tmp_path):
    path = tmp_path / "owner.sock"
    client = FakeClient()
    owner = SessionOwner(client=client, socket_path=str(path))
    try:
        owner.start()
    except PermissionError:
        pytest.skip("sandbox does not permit Unix socket bind")
    try:
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as connection:
            connection.settimeout(1)
            connection.connect(str(path))
            connection.sendall(b'{"op":"status"}\n')
            response = json.loads(connection.recv(4096).decode())
        assert response["ok"] is True
        assert response["result"]["state"] == "ready"
    finally:
        owner.stop()
    assert not path.exists()
    assert client.shutdown_calls == 1


def test_slow_call_times_out_and_next_call_is_bounded():
    started = threading.Event()
    release = threading.Event()

    class SlowClient(FakeClient):
        def session_status(self):
            started.set()
            release.wait(2)
            return {"state": "ready"}

    owner = SessionOwner(client=SlowClient(), timeout_seconds=0.02)
    begin = time.monotonic()
    first = request(owner, {"op": "status"})
    elapsed = time.monotonic() - begin
    assert first["error"]["code"] == "timeout"
    assert elapsed < 0.3
    assert started.wait(0.2)
    second = request(owner, {"op": "status"})
    assert second["error"]["code"] == "busy"
    release.set()
    owner.stop()


def test_status_keeps_worker_evidence_components(tmp_path):
    from datetime import datetime, timezone
    from service.infrastructure.mt5.evidence import EvidenceState, EvidenceStore

    store = EvidenceStore(tmp_path / "mt5-evidence.json")
    store.update_component("tick", EvidenceState(
        state="ready", reason=None, observed_at=datetime.now(timezone.utc), details={},
    ))
    owner = SessionOwner(
        FakeClient(), socket_path=str(tmp_path / "owner.sock"), evidence_store=store,
    )

    assert request(owner, {"op": "status"})["ok"] is True

    evidence = store.load()
    assert evidence.components["transport"].state == "ready"
    assert evidence.components["tick"].state == "ready"
