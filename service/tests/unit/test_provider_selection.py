from types import SimpleNamespace

import pytest

from service.config.models import Settings
from service.infrastructure.mt5.symbol_resolver import SymbolResolutionError, SymbolResolver


class Catalog:
    def __init__(self, *names):
        self.names = names

    def symbols_get(self):
        return [SimpleNamespace(name=name) for name in self.names]


def routing(provider="native", fingerprint="opaque-session", providers=None):
    return {
        "provider": provider,
        "config_revision": "route-7",
        "session_fingerprint": fingerprint,
        "providers": providers or {
            "native": {"XAUUSDm": "XAUUSDm"},
            "247": {"XAUUSDm": "XAUUSD247m"},
        },
    }


@pytest.mark.parametrize(("provider", "native"), [("native", "XAUUSDm"), ("247", "XAUUSD247m")])
def test_selected_provider_is_exact_catalog_validated_and_published(provider, native):
    settings = Settings.from_mapping({"symbol_routing": routing(provider)}, environ={})
    resolver = SymbolResolver(symbol_routing=settings.symbol_routing)
    resolver.initialize(Catalog("XAUUSDm", "XAUUSD247m"), ["XAUUSDm"],
                        session_fingerprint="opaque-session", session_generation=1)
    assert resolver.resolve("XAUUSDm") == native
    snapshot = resolver.snapshot
    assert (snapshot.provider, snapshot.config_revision) == (provider, "route-7")
    assert snapshot.session_fingerprint == "opaque-session"
    assert snapshot.mapping_digest and snapshot.catalog_digest


def test_selected_table_does_not_infer_missing_or_catalog_absent_names():
    settings = Settings.from_mapping({"symbol_routing": routing()}, environ={})
    resolver = SymbolResolver(symbol_routing=settings.symbol_routing)
    resolver.initialize(Catalog("XAUUSD247m"), ["XAUUSDm"],
                        session_fingerprint="opaque-session", session_generation=1)
    with pytest.raises(SymbolResolutionError, match="provider_symbol_unavailable"):
        resolver.resolve("XAUUSDm")


def test_wrong_session_and_incomplete_scope_fail_closed():
    settings = Settings.from_mapping({"symbol_routing": routing()}, environ={})
    resolver = SymbolResolver(symbol_routing=settings.symbol_routing)
    resolver.initialize(Catalog("XAUUSDm", "EURUSDm"), ["XAUUSDm", "EURUSDm"],
                       session_fingerprint="different-session", session_generation=1)
    assert not resolver.snapshot.ready
    with pytest.raises(SymbolResolutionError, match="routing_session_mismatch"):
        resolver.resolve("XAUUSDm")

    resolver.initialize(Catalog("XAUUSDm"), ["XAUUSDm", "EURUSDm"],
                       session_fingerprint="opaque-session", session_generation=1)
    with pytest.raises(SymbolResolutionError, match="provider_mapping_missing"):
        resolver.resolve("EURUSDm")
    with pytest.raises(SymbolResolutionError, match="provider_mapping_incomplete"):
        resolver.resolve("XAUUSDm")
    with pytest.raises(SymbolResolutionError, match="provider_mapping_incomplete"):
        resolver.logical_for("XAUUSDm")


@pytest.mark.parametrize("selection", ["absent", "bad-provider", "partial"])
def test_invalid_selection_configuration_rejected(selection):
    block = routing()
    if selection == "absent":
        block["provider"] = "missing"
    elif selection == "bad-provider":
        block["providers"]["native"]["XAUUSDm"] = " XAUUSDm"
    else:
        del block["session_fingerprint"]
    with pytest.raises(ValueError, match="symbol_routing"):
        Settings.from_mapping({"symbol_routing": block}, environ={})


def test_legacy_settings_keep_resolver_metadata_empty():
    from service.infrastructure.mt5.symbol_resolver import SymbolResolver

    resolver = SymbolResolver()
    resolver.initialize(Catalog("XAUUSDm"), ["XAUUSDm"])
    assert resolver.snapshot.provider is None
    assert resolver.snapshot.config_revision is None


def test_data_and_execution_clients_build_the_same_scope_from_different_subsets():
    from service.infrastructure.mt5.client import MT5Client
    from service.infrastructure.mt5.session import AccountSessionGuard

    info = SimpleNamespace(login=123, server="Synthetic Demo", trade_mode=0)
    guard = AccountSessionGuard()
    status = guard.observe_account_info(info, demo_trade_mode=0, real_trade_mode=2)
    selected = routing(fingerprint=status["fingerprint"]["id"])
    selected["providers"]["native"]["EURUSDm"] = "EURUSDm"
    settings = Settings.from_mapping({
        "symbol_routing": selected,
        "tick_service": {"symbols": ["XAUUSDm"]},
        "history_service": {"symbols": [{"name": "EURUSDm", "timeframes": ["M5"]}]},
    }, environ={})
    terminal = Catalog("XAUUSDm", "EURUSDm")
    terminal.account_info = lambda: info
    connector = SimpleNamespace(connect=lambda: terminal)
    snapshots = []
    for requested in (["XAUUSDm"], ["EURUSDm"]):
        client = MT5Client(settings=settings, connector_factory=lambda **_: connector)
        try:
            assert client.ensure_connected()
            client.init_resolver(requested)
            snapshots.append(client.mapping_snapshot)
        finally:
            client.shutdown()
    assert snapshots[0].mapping_digest == snapshots[1].mapping_digest
    assert dict(snapshots[0].mapping) == {"XAUUSDm": "XAUUSDm", "EURUSDm": "EURUSDm"}


def test_monitor_retries_selected_catalog_without_bumping_the_session():
    # An API process in selected mode relies on the session monitor to build
    # the mapping. A catalog that is unavailable at startup must be retried.
    # The terminal and account stay the same, so the generation must not move.
    from service.infrastructure.mt5.client import MT5Client
    from service.infrastructure.mt5.session import AccountSessionGuard

    account = SimpleNamespace(login=123, server="Synthetic Demo", trade_mode=0)
    fingerprint = AccountSessionGuard().observe_account_info(
        account, demo_trade_mode=0, real_trade_mode=2)["fingerprint"]["id"]
    settings = Settings.from_mapping({
        "symbol_routing": routing(provider="247", fingerprint=fingerprint),
        "tick_service": {"symbols": ["XAUUSDm"]},
        "history_service": {"symbols": [{"name": "XAUUSDm", "timeframes": ["M5"]}]},
    }, environ={})
    catalog = {"names": None}
    terminal = SimpleNamespace(
        account_info=lambda: account, ACCOUNT_TRADE_MODE_DEMO=0, ACCOUNT_TRADE_MODE_REAL=2,
        symbols_get=lambda: (None if catalog["names"] is None
                             else [SimpleNamespace(name=n) for n in catalog["names"]]),
    )
    client = MT5Client(settings=settings, connector_factory=lambda **_: SimpleNamespace(
        connect=lambda: terminal, release=lambda _mt5: None))

    client._monitor_session_once()
    first = client.session_status()
    for _ in range(3):
        client._monitor_session_once()
    assert client.published_mapping is None
    assert client.session_status()["state"] == "ready"
    assert client.session_status()["generation"] == first["generation"]

    catalog["names"] = ["XAUUSD247m"]
    client._monitor_session_once()
    assert client.published_mapping is not None
    assert client.published_mapping.mapping["XAUUSDm"] == "XAUUSD247m"
    assert client.session_status()["generation"] == first["generation"]
