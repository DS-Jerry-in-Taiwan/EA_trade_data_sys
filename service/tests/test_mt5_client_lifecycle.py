import threading
import time

import pytest

from service.infrastructure.mt5.client import MT5Client


class FakeMT5:
    def __init__(self):
        self.shutdown_calls = 0

    def shutdown(self):
        self.shutdown_calls += 1


class FakeTransport:
    def __init__(self):
        self.close_calls = 0

    def close(self):
        self.close_calls += 1


class RealisticPymt5linuxMT5(FakeMT5):
    def __init__(self):
        super().__init__()
        self._MetaTrader5__conn = FakeTransport()

    @property
    def transport(self):
        return self._MetaTrader5__conn


class SessionMT5(RealisticPymt5linuxMT5):
    ACCOUNT_TRADE_MODE_DEMO = 0
    ACCOUNT_TRADE_MODE_REAL = 2

    def __init__(self, info):
        super().__init__()
        self.info = info

    def account_info(self):
        return self.info


class BlockingSessionMT5(SessionMT5):
    def __init__(self, info):
        super().__init__(info)
        self.account_info_started = threading.Event()
        self.account_info_release = threading.Event()
        self.account_info_calls = 0
        self._account_info_lock = threading.Lock()

    def account_info(self):
        with self._account_info_lock:
            self.account_info_calls += 1
        self.account_info_started.set()
        self.account_info_release.wait(timeout=5)
        return self.info


class Resolver:
    def __init__(self, unresolved=()):
        self.unresolved = list(unresolved)
        self.mapping = {}
        self.initialized_with = []

    def initialize(self, mt5, symbols):
        self.initialized_with.append((mt5, tuple(symbols)))
        self.mapping = {symbol: symbol for symbol in symbols if symbol not in self.unresolved}

    def refresh(self, mt5, symbols):
        self.initialize(mt5, symbols)

    def resolve(self, name):
        return self.mapping.get(name, name)


class FakeConnector:
    def __init__(self, connection):
        self.connection = connection
        self.connect_calls = 0
        self.close_calls = 0

    def connect(self):
        self.connect_calls += 1
        return self.connection

    def close(self):
        self.close_calls += 1


class FailingConnector(FakeConnector):
    def connect(self):
        self.connect_calls += 1
        raise OSError('connection lost')


class ExpectedFailingConnector(FakeConnector):
    def connect(self):
        self.connect_calls += 1
        raise ConnectionError('MT5 unavailable')


class ConnectorFactory:
    def __init__(self, connections):
        self.connections = iter(connections)
        self.created = []

    def __call__(self):
        connector = FakeConnector(next(self.connections))
        self.created.append(connector)
        return connector


def test_reconnect_retains_injected_settings_without_reloading():
    settings = object()
    received = []

    def factory(*, settings):
        received.append(settings)
        return FakeConnector(FakeMT5())

    client = MT5Client(factory, settings=settings)
    assert client.ensure_connected()
    client.reset()
    assert client.ensure_connected()
    assert received == [settings, settings]
    client.shutdown()


def test_concurrent_lazy_connect_creates_one_session():
    factory = ConnectorFactory([FakeMT5()])
    client = MT5Client(factory)
    barrier = threading.Barrier(8)

    def connect():
        barrier.wait()
        assert client.ensure_connected()

    threads = [threading.Thread(target=connect) for _ in range(8)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()

    assert len(factory.created) == 1
    assert factory.created[0].connect_calls == 1


def test_concurrent_recovery_creates_one_replacement_session():
    first, replacement = FakeMT5(), FakeMT5()
    factory = ConnectorFactory([first, replacement])
    client = MT5Client(factory)
    assert client.ensure_connected()
    client.reset()
    barrier = threading.Barrier(8)

    def recover():
        barrier.wait()
        assert client.ensure_connected()

    threads = [threading.Thread(target=recover) for _ in range(8)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()

    assert len(factory.created) == 2
    assert factory.created[1].connect_calls == 1
    assert client.mt5 is replacement


def test_reset_and_shutdown_close_once_and_are_idempotent():
    mt5 = RealisticPymt5linuxMT5()
    factory = ConnectorFactory([mt5])
    client = MT5Client(factory)
    assert client.ensure_connected()
    client.reset()
    client.shutdown()
    assert mt5.shutdown_calls == 1
    assert mt5.transport.close_calls == 1
    assert factory.created[0].close_calls == 1


def test_failed_call_closes_session_and_next_call_reconnects():
    first, second = FakeMT5(), FakeMT5()
    factory = ConnectorFactory([first, second])
    client = MT5Client(factory)
    with pytest.raises(RuntimeError, match='broken transport'):
        client.call(lambda _: (_ for _ in ()).throw(RuntimeError('broken transport')))
    assert first.shutdown_calls == 1
    assert client.call(lambda mt5: mt5) is second
    assert len(factory.created) == 2


def test_failed_connect_cleans_connector_and_can_retry():
    factory = ConnectorFactory([None, FakeMT5()])
    client = MT5Client(factory)
    assert client.ensure_connected() is False
    assert factory.created[0].close_calls == 1
    assert client.ensure_connected() is True


def test_unexpected_connect_exception_still_raises_and_cleans_connector():
    connector = FailingConnector(None)
    client = MT5Client(lambda: connector)
    with pytest.raises(OSError, match='connection lost'):
        client.ensure_connected()
    assert connector.close_calls == 1


def test_expected_connection_error_returns_false_and_cleans_connector():
    connector = ExpectedFailingConnector(None)
    client = MT5Client(lambda: connector)

    assert client.ensure_connected() is False
    assert connector.close_calls == 1


def test_resolver_configuration_is_refreshed_after_reconnect(monkeypatch):
    first, second = FakeMT5(), FakeMT5()
    factory = ConnectorFactory([first, second])
    client = MT5Client(factory)
    events = []

    class FakeResolver:
        def initialize(self, mt5, symbols):
            events.append(('initialize', mt5, tuple(symbols)))

        def refresh(self, mt5, symbols):
            events.append(('refresh', mt5, tuple(symbols)))

        def resolve(self, name):
            return name

    monkeypatch.setattr('service.infrastructure.mt5.symbol_resolver.SymbolResolver', FakeResolver)
    assert client.ensure_connected()
    client.init_resolver(['XAUUSDm', 'BTC'])
    client.reset()
    assert client.ensure_connected()
    assert events == [
        ('initialize', first, ('XAUUSDm', 'BTC')),
        ('refresh', second, ('XAUUSDm', 'BTC')),
    ]


def test_client_blocks_account_switch_until_session_reconciliation():
    from types import SimpleNamespace

    first = SessionMT5(SimpleNamespace(login=123, server='Demo', trade_mode=0))
    client = MT5Client(ConnectorFactory([first]))
    assert client.ensure_connected()
    first.info = SimpleNamespace(login=456, server='Demo', trade_mode=0)

    with pytest.raises(ConnectionError, match='transition requires reconciliation'):
        client.call(lambda current: current)
    status = client.session_status()
    assert status['state'] == 'ready'
    assert status['ready'] is True
    assert status['generation'] == 2

    assert client.ensure_connected() is True


def test_client_marks_unknown_account_mode_not_ready():
    from types import SimpleNamespace

    mt5 = SessionMT5(SimpleNamespace(login=123, server='Demo', trade_mode=99))
    client = MT5Client(ConnectorFactory([mt5]))

    assert client.ensure_connected() is False
    status = client.session_status()
    assert status['state'] == 'unknown'
    assert status['ready'] is False
    assert status['error'] == 'account_mode_unknown'


def test_account_switch_invalidates_resolver_and_rebuilds_before_ready():
    from types import SimpleNamespace

    mt5 = SessionMT5(SimpleNamespace(login=123, server='Demo', trade_mode=0))
    old_resolver, new_resolver = Resolver(), Resolver()
    resolvers = iter([old_resolver, new_resolver])
    client = MT5Client(ConnectorFactory([mt5]), resolver_factory=lambda: next(resolvers))
    assert client.ensure_connected()
    client.init_resolver(['XAUUSDm'])
    assert client._resolver is old_resolver

    mt5.info = SimpleNamespace(login=456, server='OANDA-Demo-1', trade_mode=0)
    assert client.ensure_connected() is False
    assert client._resolver is new_resolver
    assert client.session_status()['ready'] is True
    assert new_resolver.initialized_with == [(mt5, ('XAUUSDm',))]
    assert client.call(lambda current: current) is mt5


def test_client_discards_read_that_spans_account_generation_change():
    from types import SimpleNamespace

    mt5 = SessionMT5(SimpleNamespace(login=123, server='Demo', trade_mode=0))
    client = MT5Client(ConnectorFactory([mt5]))
    assert client.ensure_connected()

    def read_and_switch(current):
        current.info = SimpleNamespace(login=456, server='OANDA-Demo-1', trade_mode=0)
        return "stale-read"

    with pytest.raises(ConnectionError, match='transition'):
        client.call(read_and_switch)
    assert client.session_status()['state'] == 'ready'
    assert client.call(lambda current: current) is mt5


def test_session_status_refresh_recovers_switch_without_manual_reconcile():
    from types import SimpleNamespace

    mt5 = SessionMT5(SimpleNamespace(login=123, server='Demo', trade_mode=0))
    client = MT5Client(ConnectorFactory([mt5]))
    assert client.ensure_connected()
    mt5.info = SimpleNamespace(login=456, server='OANDA-Demo-1', trade_mode=0)

    status = client.session_status(refresh=True)
    deadline = time.monotonic() + 1
    while time.monotonic() < deadline and status['generation'] != 2:
        time.sleep(0.01)
        status = client.session_status()
    assert status['state'] == 'ready'
    assert status['ready'] is True
    assert status['generation'] == 2


def test_session_refresh_is_bounded_and_single_flight_when_rpyc_hangs():
    from types import SimpleNamespace

    mt5 = BlockingSessionMT5(
        SimpleNamespace(login=123, server='Demo', trade_mode=0)
    )
    client = MT5Client(ConnectorFactory([mt5]))

    started = time.monotonic()
    first = client.session_status(refresh=True)
    elapsed = time.monotonic() - started
    assert elapsed < 0.2
    assert first['ready'] is False
    assert mt5.account_info_started.wait(timeout=1)

    second = client.session_status(refresh=True)
    assert second['ready'] is False
    assert second['state'] == 'refreshing'
    time.sleep(0.05)
    assert mt5.account_info_calls == 1

    mt5.account_info_release.set()
    deadline = time.monotonic() + 1
    status = client.session_status()
    while time.monotonic() < deadline and not status['ready']:
        time.sleep(0.01)
        status = client.session_status()
    assert status['ready'] is True
    client.shutdown()


def test_reconnect_to_new_account_keeps_session_for_reconciliation():
    from types import SimpleNamespace

    first = SessionMT5(SimpleNamespace(login=123, server='Demo', trade_mode=0))
    replacement = SessionMT5(
        SimpleNamespace(login=456, server='OANDA-Demo-1', trade_mode=0)
    )
    old_resolver, new_resolver = Resolver(), Resolver()
    resolvers = iter([old_resolver, new_resolver])
    client = MT5Client(
        ConnectorFactory([first, replacement]),
        resolver_factory=lambda: next(resolvers),
    )
    assert client.ensure_connected()
    client.init_resolver(['XAUUSDm'])
    client.reset()

    assert client.ensure_connected() is False
    assert client.mt5 is replacement
    assert client.session_status()['state'] == 'ready'
    assert client.session_status()['ready'] is True
    assert client._resolver is new_resolver


def test_reconciliation_missing_symbols_keeps_reads_not_ready():
    from types import SimpleNamespace

    mt5 = SessionMT5(SimpleNamespace(login=123, server='Demo', trade_mode=0))
    old_resolver, missing_resolver = Resolver(), Resolver(['BTC'])
    resolvers = iter([old_resolver, missing_resolver])
    client = MT5Client(ConnectorFactory([mt5]), resolver_factory=lambda: next(resolvers))
    assert client.ensure_connected()
    client.init_resolver(['BTC'])

    mt5.info = SimpleNamespace(login=456, server='OANDA-Demo-1', trade_mode=0)
    assert client.ensure_connected() is False
    status = client.reconcile_session()
    assert status['ready'] is False
    assert status['state'] == 'switch_detected'
    assert status['error'] == 'account_symbols_unavailable'
    assert client._resolver is None
    assert client.ensure_connected() is False
    assert client.session_status()['error'] == 'account_symbols_unavailable'


def test_reconciliation_failure_keeps_transition_blocked():
    from types import SimpleNamespace

    mt5 = SessionMT5(SimpleNamespace(login=123, server='Demo', trade_mode=0))
    old_resolver = Resolver()

    class FailingResolver(Resolver):
        def initialize(self, mt5, symbols):
            raise RuntimeError('symbols unavailable')

    resolvers = iter([old_resolver, FailingResolver()])
    client = MT5Client(ConnectorFactory([mt5]), resolver_factory=lambda: next(resolvers))
    assert client.ensure_connected()
    client.init_resolver(['BTC'])
    mt5.info = SimpleNamespace(login=456, server='OANDA-Demo-1', trade_mode=0)
    assert client.ensure_connected() is False

    status = client.reconcile_session()
    assert status['ready'] is False
    assert status['error'] == 'account_reconciliation_failed'
    with pytest.raises(ConnectionError, match='transition requires reconciliation'):
        client.call(lambda current: current)


def test_real_resolver_rebuilds_forward_and_reverse_names_after_account_switch():
    from types import SimpleNamespace
    from service.infrastructure.mt5.symbol_resolver import SymbolResolutionError

    mt5 = SessionMT5(SimpleNamespace(login=123, server='Demo', trade_mode=0))
    mt5.catalog = ['XAUUSD.sim', 'BTCUSDm']
    mt5.symbols_get = lambda: [SimpleNamespace(name=name) for name in mt5.catalog]
    client = MT5Client(ConnectorFactory([mt5]))
    assert client.ensure_connected()
    client.init_resolver(['XAUUSDm', 'BTC'])
    assert client.resolve('XAUUSDm') == 'XAUUSD.sim'
    assert client.logical_symbol('BTCUSDm') == 'BTC'

    mt5.info = SimpleNamespace(login=456, server='Other-Demo', trade_mode=0)
    mt5.catalog = ['XAU_USD', 'BTC_USD']
    assert client.ensure_connected() is False
    assert client.session_status()['ready'] is True
    assert client.ensure_connected() is True
    assert client.resolve('XAUUSDm') == 'XAU_USD'
    assert client.logical_symbol('BTC_USD') == 'BTC'
    with pytest.raises(SymbolResolutionError, match='unsupported_broker_symbol'):
        client.logical_symbol('BTCUSDm')


def test_real_resolver_missing_configured_alias_blocks_new_account():
    from types import SimpleNamespace
    from service.infrastructure.mt5.symbol_resolver import SymbolResolutionError

    mt5 = SessionMT5(SimpleNamespace(login=123, server='Demo', trade_mode=0))
    mt5.catalog = ['XAU_USD']
    mt5.symbols_get = lambda: [SimpleNamespace(name=name) for name in mt5.catalog]
    client = MT5Client(ConnectorFactory([mt5]), symbol_aliases={'XAUUSDm': 'XAU_USD'})
    assert client.ensure_connected()
    client.init_resolver(['XAUUSDm'])
    assert client.resolve('XAUUSDm') == 'XAU_USD'

    mt5.info = SimpleNamespace(login=456, server='Other-Demo', trade_mode=0)
    mt5.catalog = ['XAUUSDm']
    assert client.ensure_connected() is False
    assert client.session_status()['ready'] is False
    assert client.session_status()['error'] == 'account_symbols_unavailable'
    with pytest.raises(SymbolResolutionError, match='resolver_not_initialized'):
        client.resolve('XAUUSDm')


def test_disconnected_client_does_not_expose_cached_symbol_mapping():
    from types import SimpleNamespace
    from service.infrastructure.mt5.symbol_resolver import SymbolResolutionError

    first, second = FakeMT5(), FakeMT5()
    first.symbols_get = lambda: [SimpleNamespace(name='BTCUSDm')]
    second.symbols_get = lambda: [SimpleNamespace(name='BTCUSD.sim')]
    client = MT5Client(ConnectorFactory([first, second]))
    assert client.ensure_connected()
    client.init_resolver(['BTC'])
    client.reset()

    assert client.is_resolved('BTC') is False
    with pytest.raises(SymbolResolutionError, match='resolver_not_initialized'):
        client.resolve('BTC')
    with pytest.raises(SymbolResolutionError, match='resolver_not_initialized'):
        client.logical_symbol('BTCUSDm')
    assert client.ensure_connected()
    assert client.resolve('BTC') == 'BTCUSD.sim'


@pytest.mark.parametrize('failure', ['missing_alias', 'missing_catalog', 'incomplete_provider'])
def test_tick_mapping_failure_preserves_worker_and_peer_sessions(tmp_path, failure):
    from types import SimpleNamespace
    from service.config.models import Settings
    from service.realtime.worker import TickService

    account = SimpleNamespace(login=123, server='Synthetic Demo', trade_mode=0)
    terminal = SimpleNamespace(
        account=account,
        catalog=None if failure == 'missing_catalog' else ['XAUUSDm'],
        tick_requests=[],
    )

    class AttachedMT5(RealisticPymt5linuxMT5):
        def account_info(self):
            return terminal.account

        def symbols_get(self):
            if terminal.catalog is None:
                return None
            return [SimpleNamespace(name=symbol) for symbol in terminal.catalog]

        def symbol_info_tick(self, name):
            terminal.tick_requests.append(name)
            return SimpleNamespace(bid=100, ask=101, last=100, volume=1)

        def shutdown(self):
            super().shutdown()
            terminal.account = None

    worker_mt5, peer_mt5 = AttachedMT5(), AttachedMT5()
    peer = MT5Client(ConnectorFactory([peer_mt5]))
    assert peer.ensure_connected()
    config = {
        "tick_service": {"symbols": ["XAUUSDm"], "output_dir": str(tmp_path)},
        "history_service": {"symbols": [{"name": "BTC", "timeframes": ["M5"]}]},
        "symbol_aliases": {"XAUUSDm": "XAU_USD"},
    }
    if failure == 'incomplete_provider':
        config["symbol_routing"] = {
            "provider": "synthetic",
            "config_revision": "v1",
            "session_fingerprint": peer.session_status()["fingerprint"]["id"],
            "providers": {"synthetic": {"XAUUSDm": "XAUUSDm", "BTC": "BTC_USD"}},
        }
    settings = Settings.from_mapping(config, environ={})
    worker = MT5Client(
        lambda **_: FakeConnector(worker_mt5),
        symbol_aliases=settings.symbol_aliases,
        settings=settings,
    )
    service = TickService(settings=settings, mt5_client=worker)
    assert worker.ensure_connected()
    before = worker.session_status(), peer.session_status()

    assert service.fetch_ticks() == ({}, False)

    assert terminal.tick_requests == []
    assert worker_mt5.shutdown_calls == 0
    assert worker_mt5.transport.close_calls == 0
    assert peer.call(lambda mt5: mt5.account_info().server) == 'Synthetic Demo'
    assert (worker.session_status(), peer.session_status()) == before

    terminal.catalog = ['XAUUSDm', 'BTC_USD', 'XAU_USD']
    ticks, healthy = service.fetch_ticks()

    assert healthy is True
    assert list(ticks) == ['XAUUSDm']
    expected_alias = 'XAUUSDm' if failure == 'incomplete_provider' else 'XAU_USD'
    assert terminal.tick_requests == [expected_alias]
    assert worker_mt5.shutdown_calls == 0
    assert worker_mt5.transport.close_calls == 0
    assert (worker.session_status(), peer.session_status()) == before


def test_client_reconnects_after_account_info_transport_failure():
    from types import SimpleNamespace

    account = SimpleNamespace(login=123, server='Synthetic Demo', trade_mode=0)

    class InterruptibleMT5(SessionMT5):
        broken = False

        def account_info(self):
            if self.broken:
                raise EOFError('broken RPC stream')
            return super().account_info()

    first, second = InterruptibleMT5(account), SessionMT5(account)
    client = MT5Client(ConnectorFactory([first, second]))
    assert client.ensure_connected()

    first.info = None
    assert not client.ensure_connected()
    assert first.transport.close_calls == 0
    first.info = account
    assert client.ensure_connected()

    first.broken = True
    assert not client.ensure_connected()
    assert first.transport.close_calls == 1
    assert client.call(lambda mt5: mt5.account_info().server) == 'Synthetic Demo'
    client.shutdown()


def test_reconnect_keeps_transport_when_catalog_is_unavailable():
    from types import SimpleNamespace
    from service.infrastructure.mt5.symbol_resolver import SymbolResolutionError

    account = SimpleNamespace(login=123, server='Synthetic Demo', trade_mode=0)
    first, second = SessionMT5(account), SessionMT5(account)
    first.symbols_get = lambda: [SimpleNamespace(name='XAUUSDm')]
    second.symbols_get = lambda: None
    factory = ConnectorFactory([first, second])
    client = MT5Client(factory)
    assert client.ensure_connected()
    client.init_resolver(['XAUUSDm'])
    client.reset()

    assert client.ensure_connected()
    assert client.mapping_snapshot is None
    with pytest.raises(SymbolResolutionError):
        client.call(lambda mt5: client.resolve('XAUUSDm'))
    assert client.call(lambda mt5: mt5.account_info().server) == 'Synthetic Demo'
    assert second.transport.close_calls == 0

    second.symbols_get = lambda: [SimpleNamespace(name='XAUUSDm')]
    client.init_resolver(['XAUUSDm'])
    assert client.call(lambda mt5: client.resolve('XAUUSDm')) == 'XAUUSDm'
    assert len(factory.created) == 2
    client.shutdown()
    assert second.transport.close_calls == 1
