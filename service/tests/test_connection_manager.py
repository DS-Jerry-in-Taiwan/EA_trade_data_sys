import json
from pathlib import Path

import pytest
import yaml


class FakeMT5:
    def __init__(self, initialize_result=True):
        self.initialize_result = initialize_result
        self.initialize_calls = []
        self.shutdown_calls = 0

    def initialize(self, **kwargs):
        self.initialize_calls.append(kwargs)
        return self.initialize_result

    def shutdown(self):
        self.shutdown_calls += 1


class FakeTransport:
    def __init__(self):
        self.close_calls = 0
        self._config = {'sync_request_timeout': 300}

    def close(self):
        self.close_calls += 1


class RealisticPymt5linuxMT5(FakeMT5):
    """Models pymt5linux: shutdown is remote-only; RPyC is private."""

    def __init__(self, initialize_result=True):
        super().__init__(initialize_result=initialize_result)
        self._MetaTrader5__conn = FakeTransport()

    @property
    def transport(self):
        return self._MetaTrader5__conn


class DynamicRemoteAttributeMT5(RealisticPymt5linuxMT5):
    def __init__(self):
        super().__init__()
        self.synthetic_close_calls = 0

    def __getattr__(self, name):
        if name == 'close':
            def synthetic_remote_close():
                self.synthetic_close_calls += 1
            return synthetic_remote_close
        raise AttributeError(name)


@pytest.fixture
def connection_manager():
    from core import connection_manager

    return connection_manager


def test_connector_uses_injected_settings_without_loading_configuration(
    connection_manager, monkeypatch
):
    from service.config.models import Settings

    settings = Settings.from_mapping({"connection": {"port": 8123}}, environ={})

    def forbidden_load(*args, **kwargs):
        raise AssertionError("injected settings must not be reloaded")

    monkeypatch.setattr(connection_manager, "load_settings", forbidden_load)
    connector = connection_manager.MT5Connector(settings=settings)
    assert connector.settings is settings
    assert connector.connection.port == 8123
    assert connector.mode == "terminal"
    assert connector.accounts is None
    with pytest.raises(ValueError, match="Supply settings or settings_path"):
        connection_manager.MT5Connector(settings=settings, settings_path="unused")


@pytest.fixture
def config_files(tmp_path):
    settings_path = tmp_path / 'settings.yaml'
    settings_path.write_text(
        yaml.safe_dump({
            'connection': {
                'default_host': 'mt5-server',
                'port': 8001,
                'timeout': 10,
            },
        })
    )
    accounts_path = tmp_path / 'accounts.json'
    accounts_path.write_text(json.dumps({
        'active_provider': 'test',
        'providers': {
            'test': {
                'login': 123,
                'password': 'test-password',
                'server': 'test-server',
            },
        },
    }))
    return settings_path, accounts_path


def make_connector(connection_manager, config_files):
    settings_path, accounts_path = config_files
    return connection_manager.MT5Connector(
        settings_path=str(settings_path),
        accounts_path=str(accounts_path),
    )


def test_connect_uses_only_configured_docker_dns_host(
    connection_manager, config_files, monkeypatch
):
    resolution_calls = []
    constructor_calls = []
    mt5 = RealisticPymt5linuxMT5()

    monkeypatch.setattr(
        connection_manager.socket,
        'getaddrinfo',
        lambda host, port, **kwargs: resolution_calls.append((host, port)) or [(object(),)],
    )

    def create_mt5(**kwargs):
        constructor_calls.append(kwargs)
        return mt5

    monkeypatch.setattr(connection_manager, 'MetaTrader5', create_mt5)

    result = make_connector(connection_manager, config_files).connect()

    assert result is mt5
    assert resolution_calls == [('mt5-server', 8001)]
    assert constructor_calls == [{'host': 'mt5-server', 'port': 8001}]
    assert mt5.shutdown_calls == 0
    assert mt5.transport._config['sync_request_timeout'] == 10


def test_terminal_mode_does_not_read_accounts_file_or_pass_credentials(
    connection_manager, config_files, monkeypatch
):
    settings_path, accounts_path = config_files
    accounts_path.unlink()
    constructor_calls = []
    mt5 = RealisticPymt5linuxMT5()

    monkeypatch.setattr(
        connection_manager.socket,
        'getaddrinfo',
        lambda *args, **kwargs: [(object(),)],
    )
    monkeypatch.setattr(
        connection_manager,
        'MetaTrader5',
        lambda **kwargs: constructor_calls.append(kwargs) or mt5,
    )

    connector = connection_manager.MT5Connector(
        settings_path=str(settings_path), accounts_path=str(accounts_path)
    )
    assert connector.mode == 'terminal'
    assert connector.connect() is mt5
    assert mt5.initialize_calls == [{}]
    assert constructor_calls == [{'host': 'mt5-server', 'port': 8001}]


def test_managed_mode_is_explicit_and_initializes_with_private_profile(
    connection_manager, config_files, monkeypatch
):
    settings_path, accounts_path = config_files
    settings = yaml.safe_load(settings_path.read_text())
    settings['connection']['mode'] = 'managed'
    settings_path.write_text(yaml.safe_dump(settings))
    mt5 = RealisticPymt5linuxMT5()

    monkeypatch.setattr(
        connection_manager.socket,
        'getaddrinfo',
        lambda *args, **kwargs: [(object(),)],
    )
    monkeypatch.setattr(connection_manager, 'MetaTrader5', lambda **kwargs: mt5)

    connector = connection_manager.MT5Connector(
        settings_path=str(settings_path), accounts_path=str(accounts_path)
    )
    assert connector.mode == 'managed'
    assert connector.connect() is mt5
    assert mt5.initialize_calls == [
        {'login': 123, 'password': 'test-password', 'server': 'test-server'}
    ]


def test_managed_mode_missing_profile_fails_closed(
    connection_manager, config_files
):
    settings_path, accounts_path = config_files
    settings = yaml.safe_load(settings_path.read_text())
    settings['connection']['mode'] = 'managed'
    settings_path.write_text(yaml.safe_dump(settings))
    accounts_path.unlink()

    with pytest.raises(FileNotFoundError, match='Accounts file not found'):
        connection_manager.MT5Connector(
            settings_path=str(settings_path), accounts_path=str(accounts_path)
        )


@pytest.mark.parametrize('mode', ['invalid', '', None, 1])
def test_invalid_connection_mode_fails_closed(
    connection_manager, config_files, mode
):
    settings_path, _ = config_files
    settings = yaml.safe_load(settings_path.read_text())
    settings['connection']['mode'] = mode
    settings_path.write_text(yaml.safe_dump(settings))

    with pytest.raises(ValueError, match="connection.mode"):
        connection_manager.MT5Connector(settings_path=str(settings_path))


@pytest.mark.parametrize('timeout', [0, -1, 'invalid', None])
def test_invalid_transport_timeout_is_rejected(
    connection_manager, config_files, timeout
):
    settings_path, accounts_path = config_files
    settings = yaml.safe_load(settings_path.read_text())
    settings['connection']['timeout'] = timeout
    settings_path.write_text(yaml.safe_dump(settings))

    with pytest.raises(ValueError, match='connection.timeout must be a positive number'):
        connection_manager.MT5Connector(
            settings_path=str(settings_path),
            accounts_path=str(accounts_path),
        )


def test_resolution_failure_does_not_attempt_another_host(
    connection_manager, config_files, monkeypatch
):
    attempts = []

    def fail_resolution(host, port, **kwargs):
        attempts.append((host, port))
        raise OSError('not resolvable')

    monkeypatch.setattr(connection_manager.socket, 'getaddrinfo', fail_resolution)
    monkeypatch.setattr(
        connection_manager,
        'MetaTrader5',
        lambda **kwargs: pytest.fail('client must not be created after DNS failure'),
    )

    with pytest.raises(ConnectionError, match='Unable to resolve MT5 host mt5-server:8001'):
        make_connector(connection_manager, config_files).connect()

    assert attempts == [('mt5-server', 8001)]


@pytest.mark.parametrize(('mode', 'shutdown_calls'), [('terminal', 0), ('managed', 1)])
def test_initialization_failure_closes_partial_client(
    connection_manager, config_files, monkeypatch, mode, shutdown_calls
):
    settings_path, _ = config_files
    settings = yaml.safe_load(settings_path.read_text())
    settings['connection']['mode'] = mode
    settings_path.write_text(yaml.safe_dump(settings))
    mt5 = RealisticPymt5linuxMT5(initialize_result=False)
    monkeypatch.setattr(
        connection_manager.socket, 'getaddrinfo', lambda *args, **kwargs: [(object(),)]
    )
    monkeypatch.setattr(connection_manager, 'MetaTrader5', lambda **kwargs: mt5)

    with pytest.raises(ConnectionError, match='MT5 initialization failed for mt5-server:8001'):
        make_connector(connection_manager, config_files).connect()

    assert mt5.shutdown_calls == shutdown_calls
    assert mt5.transport.close_calls == 1


def test_compatibility_close_is_idempotent_for_private_rpyc_transport(
    connection_manager,
):
    mt5 = RealisticPymt5linuxMT5()

    connection_manager.close_mt5_connection(mt5)
    connection_manager.close_mt5_connection(mt5)

    assert mt5.shutdown_calls == 1
    assert mt5.transport.close_calls == 1


def test_compatibility_close_ignores_synthetic_remote_close_attribute(
    connection_manager,
):
    mt5 = DynamicRemoteAttributeMT5()

    connection_manager.close_mt5_connection(mt5)

    assert mt5.synthetic_close_calls == 0
    assert mt5.transport.close_calls == 1


def test_proxy_connection_failure_is_reported_for_only_configured_host(
    connection_manager, config_files, monkeypatch
):
    attempts = []
    monkeypatch.setattr(
        connection_manager.socket, 'getaddrinfo', lambda *args, **kwargs: [(object(),)]
    )

    def fail_connection(**kwargs):
        attempts.append(kwargs)
        raise OSError('connection refused')

    monkeypatch.setattr(connection_manager, 'MetaTrader5', fail_connection)

    with pytest.raises(ConnectionError, match='Unable to connect to MT5 at mt5-server:8001'):
        make_connector(connection_manager, config_files).connect()

    assert attempts == [{'host': 'mt5-server', 'port': 8001}]


def test_production_settings_have_no_fixed_ip_or_fallback_hosts():
    settings_path = Path(__file__).parents[1] / 'config' / 'settings.yaml'
    raw_settings = settings_path.read_text()
    settings = yaml.safe_load(raw_settings)

    assert settings['connection']['default_host'] == 'mt5-server'
    assert settings['connection']['port'] == 8001
    assert 'fallback_hosts' not in settings['connection']
    assert '172.21.0.' not in raw_settings


def test_terminal_client_transport_failure_reconnects_without_interrupting_peer(
    connection_manager, monkeypatch
):
    from types import SimpleNamespace

    from service.config.models import Settings
    from service.infrastructure.mt5.client import MT5Client

    account = SimpleNamespace(login=123, server='Synthetic Demo', trade_mode=0)
    terminal = SimpleNamespace(account=account)

    class AttachedMT5(RealisticPymt5linuxMT5):
        def account_info(self):
            return terminal.account

        def symbol_info_tick(self, name):
            raise OSError('broken RPC stream')

        def shutdown(self):
            super().shutdown()
            terminal.account = None

    first, peer_transport, replacement = (AttachedMT5() for _ in range(3))
    transports = iter((first, peer_transport, replacement))
    monkeypatch.setattr(
        connection_manager.socket, 'getaddrinfo', lambda *args, **kwargs: [(object(),)]
    )
    monkeypatch.setattr(connection_manager, 'MetaTrader5', lambda **kwargs: next(transports))
    settings = Settings.from_mapping({}, environ={})
    worker = MT5Client(connection_manager.MT5Connector, settings=settings)
    peer = MT5Client(connection_manager.MT5Connector, settings=settings)
    assert worker.ensure_connected() and peer.ensure_connected()
    peer_before = peer.session_status()

    with pytest.raises(OSError, match='broken RPC stream'):
        worker.call(lambda mt5: mt5.symbol_info_tick('XAUUSDm'))

    assert first.transport.close_calls == 1
    assert first.shutdown_calls == 0
    assert peer.call(lambda mt5: mt5.account_info().server) == 'Synthetic Demo'
    assert peer.session_status() == peer_before
    assert worker.call(lambda mt5: mt5.account_info().server) == 'Synthetic Demo'
    worker.shutdown()
    assert replacement.transport.close_calls == 1
    assert replacement.shutdown_calls == 0
    assert peer.call(lambda mt5: mt5.account_info().server) == 'Synthetic Demo'
    peer.shutdown()
