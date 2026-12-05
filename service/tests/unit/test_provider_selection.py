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
