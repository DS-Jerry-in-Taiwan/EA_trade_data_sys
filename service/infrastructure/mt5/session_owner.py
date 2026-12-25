"""Single-process owner for the read-only MT5 session.

The owner is deliberately a small transport boundary.  It creates (or is
given) one :class:`MT5Client`, serializes all calls through one executor and
exposes only the read operations needed by the data workers.  The wire format
is newline-delimited JSON so callers can use a container-local Unix socket
without importing the MT5 transport.
"""

from __future__ import annotations

import json
import os
import socket
import stat
import threading
from concurrent.futures import ThreadPoolExecutor, TimeoutError
from datetime import date, datetime
from decimal import Decimal

from .evidence import EvidenceState
from .symbol_resolver import SYMBOL_RESOLUTION_REASONS, SymbolResolutionError


PROTOCOL_VERSION = 1
DEFAULT_SOCKET_PATH = "/run/trade-data/mt5-owner.sock"
DEFAULT_TIMEOUT_SECONDS = 5.0
MAX_REQUEST_BYTES = 16 * 1024
MAX_HISTORY_COUNT = 5_000


class SessionOwnerError(RuntimeError):
    """Expected, fail-closed owner error with a stable wire code."""

    def __init__(self, code: str, message: str = "request rejected"):
        super().__init__(message)
        self.code = code


def _json_value(value):
    """Convert MT5 named tuples and scalar values without leaking secrets."""
    if value is None or isinstance(value, (str, int, float, bool)):
        return value
    if isinstance(value, (datetime, date)):
        return value.isoformat()
    if isinstance(value, Decimal):
        return float(value)
    if isinstance(value, dict):
        return {str(key): _json_value(item) for key, item in value.items()}
    asdict = getattr(value, "_asdict", None)
    if callable(asdict):
        return {str(key): _json_value(item) for key, item in asdict().items()}
    fields = getattr(value, "_fields", ())
    if fields:
        return {field: _json_value(getattr(value, field)) for field in fields}
    if isinstance(value, (list, tuple)):
        return [_json_value(item) for item in value]
    # numpy arrays must be expanded into rows before inspecting record fields.
    ndim = getattr(value, "ndim", None)
    if isinstance(ndim, int) and ndim > 0:
        return [_json_value(row) for row in value]
    item = getattr(value, "item", None)
    if callable(item) and not getattr(getattr(value, "dtype", None), "names", None):
        return _json_value(item())
    # numpy records expose fields rather than _fields.
    names = getattr(getattr(value, "dtype", None), "names", None)
    if names:
        return {name: _json_value(value[name]) for name in names}
    attributes = getattr(value, "__dict__", None)
    if isinstance(attributes, dict):
        blocked = {"login", "password", "passwd", "secret", "credentials", "api_key"}
        return {
            str(name): _json_value(item)
            for name, item in attributes.items()
            if not str(name).startswith("_") and str(name).casefold() not in blocked
        }
    # Never serialize an arbitrary transport object. Its repr may contain
    # account metadata or credentials supplied by an adapter.
    return None


class SessionOwner:
    """Serve one process-local MT5 client over a bounded NDJSON socket."""

    ALLOWED_OPERATIONS = frozenset(
        {
            "status", "account_info", "resolve", "symbol_resolve", "logical_symbol",
            "tick", "history", "history_read", "history_range", "symbol_info", "positions_get",
            "quote_schedule",
            "orders_get", "history_deals_get", "history_orders_get",
            "order_calc_margin", "order_calc_profit", "constant",
        }
    )
    _CONSTANTS = frozenset({
        "ACCOUNT_TRADE_MODE_DEMO", "ACCOUNT_TRADE_MODE_REAL",
        "ORDER_TYPE_BUY", "ORDER_TYPE_SELL", "TRADE_ACTION_DEAL",
        "TRADE_ACTION_REMOVE", "ORDER_TIME_GTC", "ORDER_FILLING_IOC",
    })
    _FILTER_FIELDS = frozenset({"symbol", "ticket", "position", "group"})
    _HISTORY_FILTER_FIELDS = _FILTER_FIELDS | frozenset({"from_dt", "to_dt"})
    _ACCOUNT_FIELDS = (
        "login_hash", "server", "balance", "equity", "margin", "margin_free", "margin_level",
        "currency", "leverage", "trade_mode",
    )

    def __init__(
        self,
        client=None,
        *,
        socket_path: str = DEFAULT_SOCKET_PATH,
        timeout_seconds: float = DEFAULT_TIMEOUT_SECONDS,
        configured_symbols=(),
        socket_mode: int = 0o660,
        evidence_store=None,
        config_revision=None,
        broker_timezone=None,
    ):
        if timeout_seconds <= 0:
            raise ValueError("timeout_seconds must be positive")
        self.client = client if client is not None else self._new_client()
        self.socket_path = socket_path
        self.timeout_seconds = float(timeout_seconds)
        self.configured_symbols = tuple(configured_symbols)
        self.socket_mode = socket_mode
        self._server = None
        self._socket_identity = None
        self._stop_event = threading.Event()
        self._accept_thread = None
        self._executor = ThreadPoolExecutor(max_workers=1, thread_name_prefix="mt5-owner")
        self._inflight = None
        self._inflight_lock = threading.Lock()
        self._resolver_initialized = False
        self.evidence_store = evidence_store
        self.config_revision = config_revision
        self.broker_timezone = broker_timezone

    @staticmethod
    def _new_client():
        from service.infrastructure.mt5.client import MT5Client
        return MT5Client()

    def start(self):
        """Bind the owned Unix socket and start accepting requests."""
        if self._server is not None:
            return
        parent = os.path.dirname(self.socket_path)
        if parent:
            os.makedirs(parent, exist_ok=True)
        self._remove_stale_socket()
        server = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        try:
            server.bind(self.socket_path)
            self._socket_identity = self._identity()
            os.chmod(self.socket_path, self.socket_mode)
            server.listen(1)
            server.settimeout(0.2)
        except Exception:
            server.close()
            self._unlink_owned_socket()
            raise
        self._server = server
        self._stop_event.clear()
        self._accept_thread = threading.Thread(
            target=self._accept_loop, name="mt5-owner-accept", daemon=True
        )
        self._accept_thread.start()
        self._publish_evidence()

    def serve_forever(self):
        self.start()
        while not self._stop_event.wait(0.2):
            pass

    def stop(self):
        self._stop_event.set()
        server, self._server = self._server, None
        if server is not None:
            try:
                server.close()
            except OSError:
                pass
        if self._accept_thread is not None:
            self._accept_thread.join(timeout=1)
            self._accept_thread = None
        self._unlink_owned_socket()
        self._executor.shutdown(wait=False, cancel_futures=True)
        shutdown = getattr(self.client, "shutdown", None)
        if callable(shutdown):
            shutdown()

    close = stop

    def _accept_loop(self):
        while not self._stop_event.is_set():
            try:
                client, _ = self._server.accept()
            except socket.timeout:
                continue
            except (AttributeError, OSError):
                if self._stop_event.is_set():
                    return
                continue
            try:
                self._serve_client(client)
            finally:
                try:
                    client.shutdown(socket.SHUT_RDWR)
                except OSError:
                    pass
                client.close()

    def _serve_client(self, client):
        buffer = bytearray()
        client.settimeout(max(self.timeout_seconds, 0.1))
        while not self._stop_event.is_set():
            try:
                chunk = client.recv(4096)
            except socket.timeout:
                self._send(client, self._error("timeout", "request read timed out"))
                return
            except OSError:
                return
            if not chunk:
                return
            buffer.extend(chunk)
            if len(buffer) > MAX_REQUEST_BYTES:
                self._send(client, self._error("request_too_large"))
                return
            while b"\n" in buffer:
                line, _, remainder = buffer.partition(b"\n")
                buffer = bytearray(remainder)
                if len(line) > MAX_REQUEST_BYTES:
                    self._send(client, self._error("request_too_large"))
                    return
                response = self.handle_line(line)
                self._send(client, response)

    @staticmethod
    def _send(client, response):
        try:
            client.sendall((json.dumps(response, separators=(",", ":")) + "\n").encode())
        except OSError:
            pass

    def handle_line(self, line: bytes):
        """Decode and dispatch one request, returning a JSON-safe response."""
        if len(line) > MAX_REQUEST_BYTES:
            return self._error("request_too_large")
        try:
            request = json.loads(line.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError):
            return self._error("malformed_request")
        if not isinstance(request, dict):
            return self._error("malformed_request")
        operation = request.get("op", request.get("operation"))
        if operation not in self.ALLOWED_OPERATIONS:
            return self._error("operation_not_allowed")
        try:
            result = self._dispatch(operation, request)
            return {"version": PROTOCOL_VERSION, "ok": True, "op": operation, "result": _json_value(result)}
        except SessionOwnerError as exc:
            return self._error(exc.code, str(exc))
        except SymbolResolutionError as exc:
            # Only the fixed reason crosses the wire. The exception text also
            # names broker symbols.
            if exc.reason in SYMBOL_RESOLUTION_REASONS:
                return self._error(exc.reason)
            return self._error("read_failed")
        except Exception:
            # The wire must never expose transport details, account identity or
            # exception text from the RPyC endpoint.
            return self._error("read_failed")

    @staticmethod
    def _error(code, message=None):
        payload = {"version": PROTOCOL_VERSION, "ok": False, "error": {"code": code}}
        if message:
            payload["error"]["message"] = message
        return payload

    def _dispatch(self, operation, request):
        if operation == "status":
            result = self._run(self._status)
            self._publish_evidence(result)
            return result
        if operation == "account_info":
            return self._run(self._account_info)
        if operation in {"resolve", "symbol_resolve", "logical_symbol"}:
            symbol = self._symbol(request)
            return self._run(lambda: self._logical_symbol(symbol) if operation == "logical_symbol" else self._resolve(symbol))
        if operation == "tick":
            symbol = self._symbol(request)
            return self._run(lambda: self._tick(symbol))
        if operation == "symbol_info":
            symbol = self._symbol(request)
            return self._run(lambda: self._symbol_info(symbol))
        if operation == "quote_schedule":
            symbol = self._symbol(request)
            return self._run(lambda: self._quote_schedule(symbol))
        if operation in {"positions_get", "orders_get"}:
            kwargs = self._filters(request, self._FILTER_FIELDS)
            return self._run(lambda: self._collection_read(operation, kwargs))
        if operation in {"history_deals_get", "history_orders_get"}:
            kwargs = self._filters(request, self._HISTORY_FILTER_FIELDS)
            return self._run(lambda: self._collection_read(operation, kwargs, history=True))
        if operation == "history_range":
            symbol = self._symbol(request)
            timeframe = request.get("timeframe")
            if not isinstance(timeframe, str) or timeframe.upper() not in {"M5", "M15", "H1", "D1"}:
                raise SessionOwnerError("invalid_request", "unsupported timeframe")
            from_dt = self._wire_datetime(request.get("from_dt"))
            to_dt = self._wire_datetime(request.get("to_dt"))
            return self._run(lambda: self._history_range(symbol, timeframe.upper(), from_dt, to_dt))
        if operation in {"order_calc_margin", "order_calc_profit"}:
            args = request.get("args", ())
            kwargs = request.get("kwargs", {})
            if not isinstance(args, (list, tuple)) or not isinstance(kwargs, dict):
                raise SessionOwnerError("invalid_request", "invalid calculation arguments")
            return self._run(lambda: self._calculation(operation, args, kwargs))
        if operation == "constant":
            name = request.get("name")
            if name not in self._CONSTANTS:
                raise SessionOwnerError("operation_not_allowed")
            return self._run(lambda: self._constant(name))
        symbol = self._symbol(request)
        timeframe = request.get("timeframe")
        start_pos = request.get("start_pos", 0)
        count = request.get("count", 1)
        if not isinstance(timeframe, str) or timeframe.upper() not in {"M5", "M15", "H1", "D1"}:
            raise SessionOwnerError("invalid_request", "unsupported timeframe")
        if not isinstance(start_pos, int) or start_pos < 0:
            raise SessionOwnerError("invalid_request", "invalid start_pos")
        if not isinstance(count, int) or count <= 0 or count > MAX_HISTORY_COUNT:
            raise SessionOwnerError("invalid_request", "invalid count")
        return self._run(lambda: self._history(symbol, timeframe.upper(), start_pos, count))

    def _status(self):
        """Perform the initial connection handshake before publishing status."""
        status = self.client.session_status()
        if isinstance(status, dict) and status.get("ready") is True:
            return status
        try:
            self.client.ensure_connected()
        except Exception:
            pass
        return self.client.session_status()

    def _publish_evidence(self, status=None):
        if self.evidence_store is None:
            return
        try:
            status = status or self.client.session_status()
            ready = status.get("ready") is True
            state = "ready" if ready else "unavailable"
            reason = None if ready else status.get("error") or status.get("state")
            now = datetime.now().astimezone()
            catalog_ready = ready and self._resolver_initialized
            # The owner writes only the components it observes. Tick, history,
            # calendar and gateway belong to their workers: a full replace here
            # would erase their state on every status request.
            owned = {
                "transport": EvidenceState(state=state, reason=reason, observed_at=now, details={}),
                "account_session": EvidenceState(state=state, reason=reason, observed_at=now, details={}),
                "symbol_catalog": EvidenceState(
                    state="ready" if catalog_ready else "unknown",
                    reason=None if catalog_ready else "catalog_pending",
                    observed_at=now, details={}),
            }
            generation = max(1, int(status.get("generation") or 1))
            for name, component in owned.items():
                self.evidence_store.update_component(
                    name, component, generation=generation,
                    config_revision=self.config_revision,
                )
        except Exception:
            # Evidence publication must never expose transport details or stop
            # the owner. The socket response remains the primary contract.
            return

    @staticmethod
    def _symbol(request):
        symbol = request.get("symbol")
        if not isinstance(symbol, str) or not symbol or len(symbol) > 64:
            raise SessionOwnerError("invalid_request", "symbol is required")
        return symbol

    def _ensure_ready(self):
        if not self.client.ensure_connected():
            raise SessionOwnerError("mt5_unavailable")

    def _ensure_resolver(self, extra=()):
        if self._resolver_initialized:
            return
        symbols = tuple(dict.fromkeys((*self.configured_symbols, *extra)))
        self.client.init_resolver(symbols)
        self._resolver_initialized = True

    def _account_info(self):
        self._ensure_ready()
        info = self.client.call(lambda module: module.account_info())
        if info is None:
            return None
        values = {field: _json_value(getattr(info, field, None)) for field in self._ACCOUNT_FIELDS}
        login = getattr(info, "login", None)
        if login is not None:
            import hashlib
            values["login_hash"] = hashlib.sha256(str(login).encode("utf-8")).hexdigest()
        return values

    @staticmethod
    def _filters(request, allowed):
        kwargs = request.get("kwargs", {})
        if not isinstance(kwargs, dict) or any(key not in allowed for key in kwargs):
            raise SessionOwnerError("invalid_request", "invalid MT5 filters")
        result = dict(kwargs)
        for key in ("ticket", "position"):
            if key in result and (isinstance(result[key], bool) or not isinstance(result[key], int)):
                raise SessionOwnerError("invalid_request", "invalid MT5 ticket filter")
        return result

    def _symbol_info(self, symbol):
        self._ensure_ready()
        return self.client.call(lambda module: module.symbol_info(symbol))

    def _quote_schedule(self, symbol):
        """Read a validated schedule published for this connected terminal."""
        self._ensure_ready()
        self._ensure_resolver((symbol,))
        broker_symbol = self._broker_symbol(symbol)
        account = self.client.call(lambda module: module.account_info())
        server = getattr(account, "server", None) if account is not None else None
        try:
            from .terminal_quote_schedule import read_terminal_quote_schedule
        except ImportError:
            return {
                "state": "unknown", "symbol": broker_symbol,
                "reason": "schedule_reader_unavailable",
            }
        return read_terminal_quote_schedule(
            broker_symbol, server, self.broker_timezone,
        )

    def _collection_read(self, operation, kwargs, *, history=False):
        self._ensure_ready()
        if history:
            kwargs = dict(kwargs)
            for key in ("from_dt", "to_dt"):
                if key in kwargs:
                    kwargs[key] = self._wire_datetime(kwargs[key])
        result = self.client.call(lambda module: getattr(module, operation)(**kwargs))
        return _json_value(result) or []

    def _calculation(self, operation, args, kwargs):
        self._ensure_ready()
        return self.client.call(lambda module: getattr(module, operation)(*args, **kwargs))

    def _constant(self, name):
        self._ensure_ready()
        return self.client.call(lambda module: getattr(module, name, None))

    @staticmethod
    def _wire_datetime(value):
        if isinstance(value, datetime):
            return value
        if isinstance(value, date):
            return datetime.combine(value, datetime.min.time())
        if isinstance(value, str):
            try:
                return datetime.fromisoformat(value)
            except ValueError as exc:
                raise SessionOwnerError("invalid_request", "invalid history datetime") from exc
        raise SessionOwnerError("invalid_request", "invalid history datetime")

    def _resolve(self, symbol):
        self._ensure_ready()
        self._ensure_resolver((symbol,))
        return {"logical_symbol": symbol, "broker_symbol": self.client.resolve(symbol)}

    def _logical_symbol(self, broker_symbol):
        self._ensure_ready()
        self._ensure_resolver(self.configured_symbols)
        return {"broker_symbol": broker_symbol, "logical_symbol": self.client.logical_symbol(broker_symbol)}

    def _broker_symbol(self, symbol):
        """Accept logical names and validated broker names from existing readers."""
        try:
            return self.client.resolve(symbol)
        except SymbolResolutionError as first:
            try:
                logical = self.client.logical_symbol(symbol)
            except SymbolResolutionError:
                # Not a broker name either: keep the logical name's reason.
                raise first from None
            return self.client.resolve(logical)

    def _tick(self, symbol):
        self._ensure_ready()
        self._ensure_resolver((symbol,))
        tick = self.client.call(lambda module: module.symbol_info_tick(self._broker_symbol(symbol)))
        return {"symbol": symbol, "tick": _json_value(tick)}



    def _history(self, symbol, timeframe, start_pos, count):
        self._ensure_ready()
        self._ensure_resolver((symbol,))

        def read(module):
            broker_symbol = self._broker_symbol(symbol)
            timeframe_value = getattr(module, f"TIMEFRAME_{timeframe}", None)
            if timeframe_value is None:
                raise SessionOwnerError("unsupported_operation", "timeframe unavailable")
            return module.copy_rates_from_pos(broker_symbol, timeframe_value, start_pos, count)

        rows = self.client.call(read)
        return {"symbol": symbol, "timeframe": timeframe, "bars": _json_value(rows) or []}

    def _history_range(self, symbol, timeframe, from_dt, to_dt):
        self._ensure_ready()
        self._ensure_resolver((symbol,))

        def read(module):
            broker_symbol = self._broker_symbol(symbol)
            timeframe_value = getattr(module, f"TIMEFRAME_{timeframe}", None)
            if timeframe_value is None:
                raise SessionOwnerError("unsupported_operation", "timeframe unavailable")
            return module.copy_rates_range(broker_symbol, timeframe_value, from_dt, to_dt)

        rows = self.client.call(read)
        return {"symbol": symbol, "timeframe": timeframe, "bars": _json_value(rows) or []}

    def _run(self, operation):
        with self._inflight_lock:
            if self._inflight is not None and not self._inflight.done():
                raise SessionOwnerError("busy", "previous MT5 read is still running")
            self._inflight = self._executor.submit(operation)
            future = self._inflight
        try:
            return future.result(timeout=self.timeout_seconds)
        except TimeoutError as exc:
            raise SessionOwnerError("timeout", "MT5 read timed out") from exc

    def _identity(self):
        current = os.stat(self.socket_path)
        return current.st_dev, current.st_ino

    def _remove_stale_socket(self):
        try:
            mode = os.stat(self.socket_path).st_mode
        except FileNotFoundError:
            return
        if not stat.S_ISSOCK(mode):
            raise RuntimeError(f"owner socket path is not a socket: {self.socket_path}")
        probe = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        try:
            if probe.connect_ex(self.socket_path) == 0:
                raise RuntimeError("MT5 session owner socket is already active")
        finally:
            probe.close()
        os.unlink(self.socket_path)

    def _unlink_owned_socket(self):
        if self._socket_identity is None:
            return
        try:
            current = os.stat(self.socket_path)
            identity = current.st_dev, current.st_ino
            if stat.S_ISSOCK(current.st_mode) and identity == self._socket_identity:
                os.unlink(self.socket_path)
        except FileNotFoundError:
            pass
        finally:
            self._socket_identity = None


MT5SessionOwner = SessionOwner

__all__ = [
    "DEFAULT_SOCKET_PATH", "DEFAULT_TIMEOUT_SECONDS", "MAX_REQUEST_BYTES",
    "PROTOCOL_VERSION", "SessionOwner", "MT5SessionOwner", "SessionOwnerError",
]
