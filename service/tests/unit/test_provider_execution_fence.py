"""Synthetic tests for grant and native-instrument provider fencing."""
from datetime import datetime, timezone
from types import SimpleNamespace as NS

import pytest

from service.execution.authorization import AuthorizationStore
from service.execution.errors import ExecutionError
from service.execution.mt5_adapter import MT5ExecutionAdapter


SESSION = {"fingerprint": "opaque-demo", "generation": 1, "epoch": "boot-a",
           "account_mode": "DEMO", "ready": True}
ROUTING_A = {"provider": "provider_a", "config_revision": "rev-a",
             "mapping_digest": "map-a", "catalog_digest": "catalog-a",
             "native_symbol": "XAUUSDm"}
ROUTING_B = {"provider": "provider_b", "config_revision": "rev-b",
             "mapping_digest": "map-b", "catalog_digest": "catalog-b",
             "native_symbol": "XAUUSD247m"}
ARTIFACT = {"authorization_id": "grant-a", "account_fingerprint": "opaque-demo",
            "session_generation": 1, "session_epoch": "boot-a", "symbol": "XAUUSDm",
            "minimum_volume": "0.01", "client_order_id": "entry-a",
            "permissions": ["place", "close"],
            "entry_not_before": "2030-01-01T00:00:00Z",
            "entry_expires_at": "2030-01-02T00:00:00Z",
            "recovery_expires_at": "2030-01-03T00:00:00Z", "abort_owner": "operator",
            **ROUTING_A}
PAYLOAD = {"intent": {"symbol": "XAUUSDm", "volume": "0.01", "client_order_id": "entry-a"}}
NOW = datetime(2030, 1, 1, 12, tzinfo=timezone.utc)


def test_routed_grant_is_provider_bound_but_exit_retains_original_native(tmp_path):
    store = AuthorizationStore(tmp_path / "grant.sqlite")
    store.provision(dict(ARTIFACT))
    session_a = dict(SESSION, symbol_routing=ROUTING_A)
    assert store.claim_entry("grant-a", session_a, PAYLOAD, NOW)
    store.bind_exposure("grant-a", session_a, order_id=11, position_id=22, verified=True)

    with pytest.raises(ExecutionError, match="provider"):
        store.claim_entry("grant-a", dict(SESSION, symbol_routing=ROUTING_B), PAYLOAD, NOW)
    # Exits stay bound to the originating account and original exposure. Their
    # adapter scope uses native_symbol from the immutable artifact.
    switched = dict(SESSION, symbol_routing=ROUTING_B)
    store.authorize_exit("grant-a", switched, "close", 22, NOW)
    assert store.scope("grant-a", switched)["native_symbol"] == "XAUUSDm"
    with pytest.raises(ExecutionError, match="session changed"):
        store.scope("grant-a", dict(switched, epoch="boot-b"))


def test_legacy_grant_fails_closed_when_explicit_routing_is_selected(tmp_path):
    store = AuthorizationStore(tmp_path / "legacy.sqlite")
    legacy = {key: value for key, value in ARTIFACT.items() if key not in AuthorizationStore.ROUTING_FIELDS}
    store.provision(legacy)
    with pytest.raises(ExecutionError, match="provider"):
        store.claim_entry("grant-a", dict(SESSION, symbol_routing=ROUTING_A), PAYLOAD, NOW)
    with pytest.raises(ExecutionError, match="provider.*native symbol binding"):
        store.scope("grant-a", dict(SESSION, symbol_routing=ROUTING_B))


def test_routed_grant_without_native_binding_is_rejected_on_exit(tmp_path):
    store = AuthorizationStore(tmp_path / "incomplete.sqlite")
    incomplete = dict(ARTIFACT)
    incomplete.pop("native_symbol")
    with pytest.raises(ValueError):
        store.provision(incomplete)


def test_routed_exit_uses_native_binding_without_resolving_logical_name():
    class Client:
        def call(self, callback):
            return callback(NS(history_deals_get=lambda **kwargs: [],
                               orders_get=lambda **kwargs: [],
                               history_orders_get=lambda **kwargs: []))

        def resolve(self, symbol):
            raise AssertionError("original native symbol must bypass current resolver")

    adapter = MT5ExecutionAdapter(Client())
    observed = []
    adapter._validate_exposure = lambda mt5, scope, *, operation: observed.append(scope["symbol"])
    assert adapter.cancel_scope("entry-a", 11, "XAUUSDm", "0.01",
                                native_symbol="XAUUSDm")["symbol"] == "XAUUSDm"
    assert observed == ["XAUUSDm"]


def test_adapter_rechecks_exact_selected_mapping_before_send():
    snapshot = NS(valid=True, mapping={"XAUUSDm": "XAUUSD247m"},
                  session_fingerprint="opaque-demo", session_generation=1,
                  provider="provider_b", config_revision="rev-b",
                  mapping_digest="map-b", catalog_digest="catalog-b",
                  bound_to=lambda fp, generation: fp == "opaque-demo" and generation == 1)

    class Client:
        mapping_snapshot = snapshot

        def session_status(self, refresh=False):
            return {"ready": True, "generation": 1,
                    "fingerprint": {"id": "opaque-demo", "account_mode": "DEMO"}}

        def call(self, callback):
            return callback(NS())

    adapter = MT5ExecutionAdapter(Client())
    binding = adapter.entry_routing_binding("XAUUSDm", {"generation": 1, "fingerprint": "opaque-demo"})
    assert binding == ROUTING_B

    sent = []
    module = NS(positions_get=lambda **kwargs: [], orders_get=lambda **kwargs: [],
                symbol_info=lambda symbol: NS(volume_min="0.01"),
                order_send=lambda request: sent.append(request))
    adapter.client.call = lambda callback: callback(module)
    adapter._fresh_mutation_status = lambda _mt5: {
        "ready": True, "generation": 1,
        "fingerprint": {"id": "opaque-demo", "account_mode": "DEMO"}}
    adapter._validate_session_status = lambda expected, status: None
    with pytest.raises(ExecutionError, match="provider"):
        adapter.send_once({"symbol": "XAUUSD247m", "volume": "0.01"},
                          expected_session={"generation": 1, "fingerprint": "opaque-demo"},
                          expected_mapping_binding=dict(ROUTING_A, logical_symbol="XAUUSDm"))
    assert sent == []



def test_exit_rebind_and_policy_use_original_exposure_after_switch(tmp_path):
    store = AuthorizationStore(tmp_path / "policy.sqlite")
    store.provision(dict(ARTIFACT))
    original = dict(SESSION, symbol_routing=ROUTING_A)
    switched = dict(SESSION, symbol_routing=ROUTING_B)
    assert store.policy(original, NOW)["entry"]["enabled"]
    assert not store.policy(switched, NOW)["entry"]["enabled"]
    store.claim_entry("grant-a", original, PAYLOAD, NOW)
    store.bind_exposure("grant-a", original, order_id=11, verified=True)
    store.bind_exposure("grant-a", switched, position_id=22, verified=True)
    assert store.policy(switched, NOW)["exit"]["enabled"]
    assert store.scope("grant-a", switched)["position_id"] == "22"


def test_routed_positions_use_the_same_logical_symbol_as_deals():
    # TradeBot compares Position.symbol with OrderIntent.symbol and Deal.symbol.
    opened = int(datetime(2026, 12, 1, tzinfo=timezone.utc).timestamp())
    module = NS(
        positions_get=lambda **kwargs: [NS(ticket=9, symbol="XAUUSD247m", type=0, volume=.01,
                                           price_open=2001, price_current=2002, sl=0, time=opened)],
        history_deals_get=lambda *args, **kwargs: [NS(
            ticket=8, order=7, position_id=9, symbol="XAUUSD247m", type=0, entry=0,
            volume=.01, price=2001, time=opened, time_msc=opened * 1000, magic=0, reason=0,
            commission=0, swap=0, profit=0, fee=0, comment="", external_id="")],
    )

    class Client:
        _symbol_routing = NS(provider="provider_b")
        _resolver = object()

        def call(self, callback):
            return callback(module)

        def logical_symbol(self, native):
            return {"XAUUSD247m": "XAUUSDm"}[native]

    adapter = MT5ExecutionAdapter(Client())
    assert adapter.deals()[0]["symbol"] == "XAUUSDm"
    assert adapter.positions()[0]["symbol"] == "XAUUSDm"
