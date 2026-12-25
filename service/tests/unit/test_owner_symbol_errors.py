"""Symbol resolution failures keep their reason across the MT5 session owner.

The requests go through a real ``OwnerClient`` and a real ``SessionOwner``.
Only the socket and the MT5 client behind the owner are fakes.
"""
import json
import re
from pathlib import Path
from types import SimpleNamespace

import pytest

from service.config.models import Settings
from service.infrastructure.mt5 import client as mt5_client_module
from service.infrastructure.mt5 import symbol_resolver
from service.infrastructure.mt5.owner_client import OwnerClient, OwnerClientError
from service.infrastructure.mt5.session_owner import SessionOwner
from service.infrastructure.mt5.symbol_resolver import (
    SYMBOL_RESOLUTION_REASONS, SymbolResolutionError, SymbolResolver,
)
from service.trade_query.account_service import AccountService
from service.trade_query.contracts import TradeQueryError


class CatalogMT5:
    def __init__(self, catalog, positions):
        self.catalog = catalog
        self.positions = positions

    def symbols_get(self):
        return [SimpleNamespace(name=name) for name in self.catalog]

    def positions_get(self, symbol=None):
        return [item for item in self.positions if symbol in (None, item["symbol"])]

    def symbol_info(self, symbol):
        return None


class CatalogClient:
    """In-process client that resolves with the real resolver."""

    def __init__(self, mt5):
        self.mt5 = mt5
        self.resolver = SymbolResolver()

    def ensure_connected(self):
        return True

    def session_status(self):
        return {"state": "ready", "ready": True, "generation": 1}

    def init_resolver(self, symbols):
        self.resolver.initialize(self.mt5, symbols)

    def resolve(self, symbol):
        return self.resolver.resolve(symbol)

    def logical_symbol(self, broker_symbol):
        return self.resolver.logical_for(broker_symbol)

    def call(self, operation):
        return operation(self.mt5)


class OwnerSocket:
    """Socket that hands each request line to a real owner."""

    def __init__(self, owner, responses):
        self.owner = owner
        self.responses = responses
        self.pending = b""

    def settimeout(self, value):
        pass

    def connect(self, path):
        pass

    def sendall(self, payload):
        response = self.owner.handle_line(payload.strip())
        self.responses.append(response)
        self.pending = (json.dumps(response) + "\n").encode()

    def recv(self, _size):
        pending, self.pending = self.pending, b""
        return pending

    def close(self):
        pass


def make_service(catalog=("XAUUSD.sim",), positions=()):
    settings = Settings.from_mapping({
        "tick_service": {"symbols": ["XAUUSDm"]},
        "history_service": {"symbols": [{"name": "XAUUSDm"}]},
    }, environ={})
    owner = SessionOwner(
        client=CatalogClient(CatalogMT5(catalog, list(positions))),
        configured_symbols=("XAUUSDm",),
    )
    responses = []
    client = OwnerClient(socket_factory=lambda *_: OwnerSocket(owner, responses))
    return AccountService(settings=settings, mt5_client=client), client, responses


def position(ticket, symbol):
    return {"ticket": ticket, "symbol": symbol, "type": 0}


def test_unknown_symbol_filter_is_404():
    service, _client, _responses = make_service()

    with pytest.raises(TradeQueryError) as error:
        service.get_positions("NOPE")

    assert (error.value.code, error.value.status) == ("symbol_not_found", 404)


def test_ambiguous_symbol_filter_is_409():
    service, _client, _responses = make_service(catalog=("XAUUSD", "XAUUSD.sim"))

    with pytest.raises(TradeQueryError) as error:
        service.get_positions("XAUUSDm")

    assert (error.value.code, error.value.status) == ("ambiguous_symbol", 409)


def test_position_outside_the_configured_symbols_keeps_its_native_name():
    service, _client, _responses = make_service(
        positions=(position(1, "XAUUSD.sim"), position(2, "US500.cash")),
    )

    result = service.get_positions()

    assert [item["symbol"] for item in result] == ["XAUUSDm", "US500.cash"]


def test_symbol_listing_reports_an_unknown_symbol_and_continues():
    service, _client, _responses = make_service()

    result = service.get_symbols(["NOPE", "XAUUSDm"])

    assert [item["name"] for item in result["symbols"]] == ["NOPE", "XAUUSDm"]
    assert result["symbols"][0]["code"] == "symbol_not_found"


def test_wire_error_carries_the_reason_and_no_exception_text():
    _service, client, responses = make_service(catalog=("XAUUSD", "XAUUSD.sim"))

    with pytest.raises(SymbolResolutionError) as error:
        client.resolve("XAUUSDm")

    assert error.value.reason == "ambiguous_broker_symbol"
    assert responses[-1] == {
        "version": 1, "ok": False, "error": {"code": "ambiguous_broker_symbol"},
    }
    assert client.is_resolved("XAUUSDm") is False


@pytest.mark.parametrize("reason", [
    "mapping_session_mismatch", "routing_session_mismatch",
    "resolver_not_initialized", "symbol_catalog_unavailable",
])
def test_session_state_reasons_stay_503(reason):
    # These describe the MT5 session, not the symbol. Before this change the
    # owner sent them as read_failed, so the API answered 503.
    class Unbound(CatalogClient):
        def resolve(self, symbol):
            raise SymbolResolutionError(symbol, reason)

    settings = Settings.from_mapping({
        "tick_service": {"symbols": ["XAUUSDm"]},
        "history_service": {"symbols": [{"name": "XAUUSDm"}]},
    }, environ={})
    owner = SessionOwner(client=Unbound(CatalogMT5((), [])), configured_symbols=("XAUUSDm",))
    client = OwnerClient(socket_factory=lambda *_: OwnerSocket(owner, []))
    service = AccountService(settings=settings, mt5_client=client)

    with pytest.raises(TradeQueryError) as error:
        service.get_positions("XAUUSDm")

    assert (error.value.code, error.value.status) == ("mt5_unavailable", 503)


def test_unlisted_reason_stays_read_failed():
    class Broken(CatalogClient):
        def resolve(self, symbol):
            raise SymbolResolutionError(symbol, "account 12345 /app/secret")

    owner = SessionOwner(client=Broken(CatalogMT5((), [])))
    responses = []
    client = OwnerClient(socket_factory=lambda *_: OwnerSocket(owner, responses))

    with pytest.raises(OwnerClientError) as error:
        client.resolve("XAUUSDm")

    assert error.value.code == "read_failed"
    assert responses[-1]["error"] == {"code": "read_failed"}


def test_every_raised_reason_has_a_wire_code():
    raised = set()
    for module in (symbol_resolver, mt5_client_module):
        source = Path(module.__file__).read_text(encoding="utf-8")
        raised.update(re.findall(r'SymbolResolutionError\([^,()]+, "(\w+)"', source))
        raised.update(re.findall(r'\("(\w+)", (?:\(\)|broker_names)\)', source))

    assert raised == SYMBOL_RESOLUTION_REASONS


class TickMT5(CatalogMT5):
    def symbol_info_tick(self, symbol):
        return SimpleNamespace(bid=1.0, ask=2.0, last=0.0, volume=0, time=1)


@pytest.mark.parametrize("catalog,symbol,reason", [
    (("XAUUSD", "XAUUSD.sim"), "XAUUSDm", "ambiguous_broker_symbol"),
    (("XAUUSD.sim",), "NOPE", "unsupported_symbol"),
])
def test_named_read_keeps_the_logical_reason(catalog, symbol, reason):
    owner = SessionOwner(client=CatalogClient(TickMT5(catalog, [])), configured_symbols=("XAUUSDm",))
    client = OwnerClient(socket_factory=lambda *_: OwnerSocket(owner, []))

    with pytest.raises(SymbolResolutionError) as error:
        client.call(lambda mt5: mt5.symbol_info_tick(symbol))

    assert error.value.reason == reason
