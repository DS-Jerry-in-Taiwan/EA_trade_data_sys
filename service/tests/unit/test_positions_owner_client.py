"""`/positions` through the MT5 session owner client.

The owner client translates the callable given to ``call`` into one wire
request. The callable gets a request builder, not the MT5 module, so it must
return the operation and not use its result.
"""
import json

from service.config.models import Settings
from service.infrastructure.mt5.owner_client import OwnerClient
from service.trade_query.account_service import AccountService


class FakeOwnerClient(OwnerClient):
    """Owner client that answers wire requests from a table."""

    def __init__(self, positions):
        super().__init__("/tmp/unused-owner.sock")
        self.positions = positions
        self.requests = []

    def _exchange(self, request):
        self.requests.append(dict(request))
        operation = request["op"]
        if operation == "status":
            result = {"state": "ready", "ready": True, "generation": 1}
        elif operation == "symbol_resolve":
            result = {"logical_symbol": request["symbol"], "broker_symbol": "XAUUSD.sim"}
        elif operation == "logical_symbol":
            result = {"broker_symbol": request["symbol"], "logical_symbol": "XAUUSDm"}
        elif operation == "positions_get":
            result = self.positions
        else:
            raise AssertionError(f"unexpected request {operation}")
        return (json.dumps({"version": 1, "ok": True, "result": result}) + "\n").encode()


def make_service(positions):
    settings = Settings.from_mapping({
        "tick_service": {"symbols": ["XAUUSDm"]},
        "history_service": {"symbols": [{"name": "XAUUSDm"}]},
    }, environ={})
    client = FakeOwnerClient(positions)
    return AccountService(settings=settings, mt5_client=client), client


POSITION = {
    "ticket": 7, "symbol": "XAUUSD.sim", "type": 1, "volume": 0.1,
    "price_open": 2000.0, "price_current": 1990.0, "sl": 0.0, "tp": 0.0,
    "profit": 10.004, "swap": -0.5, "time": 1_700_000_000, "comment": "",
}


def test_unfiltered_positions_read_through_the_owner():
    service, client = make_service([POSITION])

    result = service.get_positions()

    assert isinstance(result, list)
    assert result[0]["ticket"] == 7
    assert result[0]["symbol"] == "XAUUSDm"
    assert result[0]["type"] == "SELL"
    assert result[0]["profit"] == 10.0
    reads = [request for request in client.requests if request["op"] == "positions_get"]
    assert reads == [{"op": "positions_get", "kwargs": {}}]


def test_filtered_positions_resolve_the_broker_symbol_through_the_owner():
    service, client = make_service([POSITION])

    result = service.get_positions("XAUUSDm")

    assert [position["ticket"] for position in result] == [7]
    reads = [request for request in client.requests if request["op"] == "positions_get"]
    assert reads == [{"op": "positions_get", "kwargs": {"symbol": "XAUUSD.sim"}}]


def test_no_open_positions_is_an_empty_list():
    service, _client = make_service([])

    assert service.get_positions() == []
