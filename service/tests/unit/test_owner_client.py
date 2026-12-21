import json

import pytest

from service.infrastructure.mt5.owner_client import OwnerClient, OwnerClientError


class FakeSocket:
    def __init__(self, response):
        self.response = response
        self.request = None
        self.timeout = None
        self.closed = False

    def settimeout(self, value):
        self.timeout = value

    def connect(self, path):
        self.path = path

    def sendall(self, payload):
        self.request = json.loads(payload.decode().strip())

    def recv(self, _size):
        if isinstance(self.response, BaseException):
            raise self.response
        if self.response is None:
            return b""
        response, self.response = self.response, None
        return response

    def close(self):
        self.closed = True


def socket_factory_for(response, seen):
    def factory(*_args):
        sock = FakeSocket(response)
        seen.append(sock)
        return sock

    return factory


def wire(result, *, ok=True, version=1, error=None):
    payload = {"version": version, "ok": ok}
    if ok:
        payload["result"] = result
    else:
        payload["error"] = error or {"code": "owner_error"}
    return (json.dumps(payload) + "\n").encode()


def test_status_and_ensure_connected_use_owner_socket():
    sockets = []
    client = OwnerClient(
        "/tmp/owner.sock",
        timeout_seconds=0.25,
        socket_factory=socket_factory_for(
            wire({"state": "ready", "ready": True, "generation": 4}), sockets
        ),
    )

    assert client.ensure_connected() is True
    assert sockets[0].timeout == 0.25
    assert sockets[0].request == {"op": "status"}
    assert client.status()["generation"] == 4


def test_call_translates_only_allowlisted_read_operations():
    sockets = []
    client = OwnerClient(
        socket_factory=socket_factory_for(wire({"tick": {"bid": 12.5}}), sockets)
    )

    tick = client.call(lambda mt5: mt5.symbol_info_tick("XAUUSDm"))

    assert tick == {"bid": 12.5}
    assert sockets[0].request == {"op": "tick", "symbol": "XAUUSDm"}
    positions = OwnerClient(
        socket_factory=socket_factory_for(wire([]), [])
    ).call(lambda mt5: mt5.positions_get())
    assert positions == []
    with pytest.raises(OwnerClientError) as error:
        OwnerClient().call(lambda mt5: mt5.order_send({}))
    assert error.value.code == "operation_not_allowed"


def test_resolve_and_history_callable_are_bounded_wire_requests():
    sockets = []
    client = OwnerClient(
        socket_factory=socket_factory_for(
            wire({"logical_symbol": "XAUUSDm", "broker_symbol": "XAUUSD.sim"}), sockets
        )
    )
    assert client.resolve("XAUUSDm") == "XAUUSD.sim"
    assert sockets[0].request == {"op": "symbol_resolve", "symbol": "XAUUSDm"}


def test_history_range_callable_is_translated_to_read_only_request():
    sockets = []
    client = OwnerClient(
        socket_factory=socket_factory_for(wire({"bars": [{"time": 1}]}), sockets)
    )
    result = client.call(lambda mt5: mt5.copy_rates_range(
        "XAUUSDm", mt5.TIMEFRAME_M5, "2026-01-01T00:00:00+00:00", "2026-01-01T01:00:00+00:00"
    ))
    assert result == [{"time": 1}]
    assert sockets[0].request["op"] == "history_range"


def test_execution_read_operations_are_allowlisted_and_mutations_are_not():
    sockets = []
    client = OwnerClient(
        socket_factory=socket_factory_for(wire([]), sockets)
    )
    assert client.call(lambda mt5: mt5.positions_get(symbol="XAUUSDm")) == []
    assert sockets[0].request == {"op": "positions_get", "kwargs": {"symbol": "XAUUSDm"}}
    with pytest.raises(OwnerClientError) as error:
        client.call(lambda mt5: mt5.order_send({}))
    assert error.value.code == "operation_not_allowed"


@pytest.mark.parametrize(
    "response,code",
    [
        (b"not-json\n", "malformed_response"),
        (wire({"ready": True}, version=99), "malformed_response"),
        (wire(None, ok=False, error={"code": "mt5_unavailable"}), "mt5_unavailable"),
    ],
)
def test_malformed_or_owner_error_responses_fail_closed(response, code):
    client = OwnerClient(socket_factory=socket_factory_for(response, []))
    with pytest.raises(OwnerClientError) as error:
        client.call("status")
    assert error.value.code == code
    assert client.status()["ready"] is False


def test_owner_disconnect_fails_closed():
    client = OwnerClient(socket_factory=socket_factory_for(None, []))

    with pytest.raises(OwnerClientError) as error:
        client.call("status")

    assert error.value.code == "owner_disconnected"
    assert client.ensure_connected() is False



def test_owner_rejection_names_the_code_and_reason():
    """A rejected request must not read as an unavailable owner (issue 206)."""
    response = wire(None, ok=False, error={"code": "invalid_request", "message": "invalid count"})
    client = OwnerClient(socket_factory=socket_factory_for(response, []))
    with pytest.raises(OwnerClientError) as error:
        client.call("status")
    assert error.value.code == "invalid_request"
    assert "invalid_request" in str(error.value)
    assert "invalid count" in str(error.value)
    assert "unavailable" not in str(error.value)
