from types import SimpleNamespace
from pathlib import Path

from service.infrastructure.mt5.client_factory import build_mt5_client
from service.infrastructure.mt5.owner_client import OwnerClient


def test_owner_socket_selects_owner_client_without_constructing_transport(monkeypatch):
    monkeypatch.setenv("MT5_OWNER_SOCKET", "/run/trade-data/mt5-owner.sock")
    client = build_mt5_client(settings=SimpleNamespace(symbol_aliases={}))
    assert isinstance(client, OwnerClient)


def test_owner_client_rejects_mutating_mt5_method(monkeypatch):
    monkeypatch.setenv("MT5_OWNER_SOCKET", "/run/trade-data/mt5-owner.sock")
    client = build_mt5_client(settings=SimpleNamespace(symbol_aliases={}))
    try:
        client.call(lambda mt5: mt5.order_send({}))
    except Exception as error:
        assert getattr(error, "code", None) == "operation_not_allowed"
    else:
        raise AssertionError("owner client accepted a mutating MT5 operation")


def test_runtime_composition_roots_use_owner_factory():
    for path in (
        Path("service/entrypoints/api_gateway.py"),
        Path("service/entrypoints/execution_server.py"),
        Path("service/realtime/worker.py"),
        Path("service/history/worker.py"),
    ):
        source = path.read_text(encoding="utf-8")
        assert "build_mt5_client" in source
        assert "MT5Client(" not in source
