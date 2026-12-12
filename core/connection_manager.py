import os
import json
import socket
from pymt5linux import MetaTrader5
from service.config import load_settings


_CLOSED_MARKER = '_trade_data_connection_closed'


def close_mt5_connection(mt5, *, shutdown_terminal=True):
    """Close the pymt5linux transport and shut down MT5 if owned.

    pymt5linux's ``shutdown()`` only invokes the remote MetaTrader5 shutdown;
    it does not close the private RPyC connection. Prefer a public ``close``
    method when the installed wrapper provides one, otherwise close the
    name-mangled transport used by current pymt5linux releases.
    """
    if mt5 is None:
        return

    # Mark first so cleanup remains idempotent even when either close operation
    # raises. MetaTrader5 is a local wrapper, so this does not invoke RPyC.
    try:
        local_state = object.__getattribute__(mt5, '__dict__')
        if local_state.get(_CLOSED_MARKER, False):
            return
        local_state[_CLOSED_MARKER] = True
    except Exception:
        pass

    if shutdown_terminal:
        try:
            shutdown = getattr(mt5, 'shutdown', None)
            if callable(shutdown):
                shutdown()
        except Exception:
            pass

    # Inspect the wrapper class first. Some RPC proxies synthesize arbitrary
    # instance attributes, so getattr(mt5, 'close') alone is not proof that a
    # public local transport close API exists.
    public_close = getattr(type(mt5), 'close', None)
    if callable(public_close):
        try:
            public_close(mt5)
        except Exception:
            pass
        return

    try:
        transport = object.__getattribute__(mt5, '_MetaTrader5__conn')
    except (AttributeError, TypeError):
        transport = None
    transport_close = getattr(transport, 'close', None)
    if callable(transport_close):
        try:
            transport_close()
        except Exception:
            pass


def configure_mt5_transport_timeout(mt5, timeout):
    """Override pymt5linux's 300s RPyC sync timeout on its real transport."""
    try:
        timeout = float(timeout)
    except (TypeError, ValueError) as exc:
        raise ValueError('connection.timeout must be a positive number') from exc
    if timeout <= 0:
        raise ValueError('connection.timeout must be a positive number')

    try:
        transport = object.__getattribute__(mt5, '_MetaTrader5__conn')
        config = object.__getattribute__(transport, '_config')
    except (AttributeError, TypeError) as exc:
        raise ConnectionError('Unable to configure MT5 transport timeout') from exc
    config['sync_request_timeout'] = timeout


class MT5Connector:
    """Create an MT5 RPC client using an explicit account connection mode.

    In ``terminal`` mode the terminal selected in the desktop is authoritative:
    no account file is opened and ``initialize`` is called without credentials.
    ``managed`` mode is deliberately opt-in and loads the private account
    profile only after the mode has been validated.
    """

    def __init__(self, settings_path=None, accounts_path=None, *, settings=None):
        if settings is not None and settings_path is not None:
            raise ValueError('Supply settings or settings_path, not both')
        self.settings = settings if settings is not None else load_settings(settings_path)
        self.connection = self.settings.connection
        self.timeout = self.connection.timeout

        # Keep the profile path lazy. In terminal mode merely constructing a
        # connector must never touch accounts.json (or any other credential
        # source), even when MT5_ACCOUNTS_PATH is set in the environment.
        self.mode = self.connection.mode
        self.accounts_path = accounts_path or os.getenv(
            'MT5_ACCOUNTS_PATH', '/app/service/config/accounts.json'
        )
        self.accounts = None
        if self.mode == 'managed':
            self.accounts = self._load_managed_accounts()

    def _load_managed_accounts(self):
        """Load and validate a private account profile without exposing it."""
        if not self.accounts_path or not os.path.isfile(self.accounts_path):
            raise FileNotFoundError(f"Accounts file not found: {self.accounts_path}")
        try:
            with open(self.accounts_path, 'r', encoding='utf-8') as f:
                accounts = json.load(f)
        except json.JSONDecodeError as exc:
            raise ValueError("Managed account configuration is invalid JSON") from exc
        except OSError as exc:
            raise FileNotFoundError(
                f"Unable to read managed account configuration: {self.accounts_path}"
            ) from exc

        if not isinstance(accounts, dict):
            raise ValueError("Managed account configuration must be an object")
        active = accounts.get('active_provider')
        providers = accounts.get('providers')
        if not isinstance(active, str) or not active or not isinstance(providers, dict):
            raise ValueError("Managed account configuration is missing providers")
        account = providers.get(active)
        if not isinstance(account, dict):
            raise ValueError("Managed account configuration has no active provider")
        required = ('login', 'password', 'server')
        if any(key not in account for key in required):
            raise ValueError("Managed account configuration is missing required fields")
        if not isinstance(account['password'], str) or not account['password']:
            raise ValueError("Managed account password must be a non-empty string")
        if not isinstance(account['server'], str) or not account['server']:
            raise ValueError("Managed account server must be a non-empty string")
        if isinstance(account['login'], bool) or not isinstance(
            account['login'], (int, str)
        ) or not str(account['login']):
            raise ValueError("Managed account login must be a non-empty identifier")
        return accounts

    def get_active_account(self):
        if self.mode != 'managed' or self.accounts is None:
            raise RuntimeError(
                "active account is unavailable in terminal connection mode"
            )
        active = self.accounts['active_provider']
        return self.accounts['providers'][active]

    def release(self, mt5):
        """Release this connector's transport using its account mode."""
        close_mt5_connection(mt5, shutdown_terminal=self.mode == 'managed')

    def connect(self):
        host = self.connection.default_host
        port = self.connection.port

        try:
            socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)
        except OSError as exc:
            raise ConnectionError(
                f"Unable to resolve MT5 host {host}:{port}"
            ) from exc

        mt5 = None
        initialized = False
        try:
            mt5 = MetaTrader5(host=host, port=port)
            configure_mt5_transport_timeout(mt5, self.timeout)
            if self.mode == 'managed':
                account = self.get_active_account()
                initialized = mt5.initialize(
                    login=account['login'],
                    password=account['password'],
                    server=account['server'],
                )
            else:
                # The GUI-selected terminal session is the single source of
                # truth in terminal mode. Never pass login/password/server.
                initialized = mt5.initialize()
            if not initialized:
                raise ConnectionError(
                    f"MT5 initialization failed for {host}:{port}"
                )
            return mt5
        except ConnectionError:
            raise
        except Exception as exc:
            raise ConnectionError(
                f"Unable to connect to MT5 at {host}:{port}"
            ) from exc
        finally:
            if mt5 is not None and not initialized:
                self.release(mt5)
