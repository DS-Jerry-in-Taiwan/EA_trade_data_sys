"""Client-side adapter for the process-local MT5 session owner.

The adapter deliberately exposes the small shape used by existing readers
(``ensure_connected``, ``call``, ``resolve`` and ``session_status``) while
keeping all MT5 transport on the owner Unix socket.  A callable passed to
``call`` is evaluated against a request-building proxy.  It cannot obtain a
local MT5 object or invoke an unallowlisted operation.
"""

from __future__ import annotations

import json
import socket
import hashlib
from datetime import date, datetime
from types import SimpleNamespace
from dataclasses import dataclass
from typing import Any, Mapping

from .session_owner import DEFAULT_SOCKET_PATH, PROTOCOL_VERSION
from .symbol_resolver import SYMBOL_RESOLUTION_REASONS, SymbolResolutionError


MAX_RESPONSE_BYTES = 4 * 1024 * 1024
DEFAULT_TIMEOUT_SECONDS = 5.0


class OwnerClientError(ConnectionError):
    """Fail-closed owner transport or protocol error."""

    def __init__(self, code: str, message: str = "MT5 session owner unavailable"):
        super().__init__(message)
        self.code = code


@dataclass(frozen=True)
class _Operation:
    name: str
    fields: Mapping[str, Any]


class _RemoteMT5:
    """Request-building subset of the MT5 module used by read workers."""

    TIMEFRAME_M5 = 5
    TIMEFRAME_M15 = 15
    TIMEFRAME_H1 = 60
    TIMEFRAME_D1 = 1440
    _CONSTANT_NAMES = frozenset({
        "ACCOUNT_TRADE_MODE_DEMO", "ACCOUNT_TRADE_MODE_REAL",
        "ORDER_TYPE_BUY", "ORDER_TYPE_SELL", "TRADE_ACTION_DEAL",
        "TRADE_ACTION_REMOVE", "ORDER_TIME_GTC", "ORDER_FILLING_IOC",
    })

    @staticmethod
    def account_info():
        return _Operation("account_info", {})

    @staticmethod
    def symbol_info_tick(symbol):
        return _Operation("tick", {"symbol": symbol})

    @staticmethod
    def copy_rates_from_pos(symbol, timeframe, start_pos, count):
        return _Operation(
            "history_read",
            {
                "symbol": symbol,
                "timeframe": timeframe,
                "start_pos": start_pos,
                "count": count,
            },
        )

    @staticmethod
    def copy_rates_range(symbol, timeframe, date_from, date_to):
        return _Operation(
            "history_range",
            {"symbol": symbol, "timeframe": timeframe, "from_dt": date_from, "to_dt": date_to},
        )

    @staticmethod
    def symbol_info(symbol):
        return _Operation("symbol_info", {"symbol": symbol})

    @staticmethod
    def quote_schedule(symbol):
        return _Operation("quote_schedule", {"symbol": symbol})

    @staticmethod
    def positions_get(**kwargs):
        return _Operation("positions_get", {"kwargs": kwargs})

    @staticmethod
    def orders_get(**kwargs):
        return _Operation("orders_get", {"kwargs": kwargs})

    @staticmethod
    def history_deals_get(*args, **kwargs):
        return _Operation("history_deals_get", {"kwargs": {**kwargs, **_date_args(args)}})

    @staticmethod
    def history_orders_get(*args, **kwargs):
        return _Operation("history_orders_get", {"kwargs": {**kwargs, **_date_args(args)}})

    @staticmethod
    def order_calc_margin(*args, **kwargs):
        return _Operation("order_calc_margin", {"args": args, "kwargs": kwargs})

    @staticmethod
    def order_calc_profit(*args, **kwargs):
        return _Operation("order_calc_profit", {"args": args, "kwargs": kwargs})

    def __getattr__(self, name):
        if name in self._CONSTANT_NAMES:
            return _Operation("constant", {"name": name})
        raise OwnerClientError("operation_not_allowed", f"MT5 operation is not allowlisted: {name}")


class OwnerClient:
    """Bounded Unix-socket client for :class:`SessionOwner`."""

    def __init__(
        self,
        socket_path: str = DEFAULT_SOCKET_PATH,
        *,
        settings=None,
        timeout_seconds: float = DEFAULT_TIMEOUT_SECONDS,
        socket_factory=None,
        max_response_bytes: int = MAX_RESPONSE_BYTES,
    ):
        if timeout_seconds <= 0:
            raise ValueError("timeout_seconds must be positive")
        if max_response_bytes <= 0:
            raise ValueError("max_response_bytes must be positive")
        self.socket_path = socket_path
        self._settings = settings
        self._symbol_routing = getattr(settings, "symbol_routing", None)
        self.timeout_seconds = float(timeout_seconds)
        self.max_response_bytes = int(max_response_bytes)
        self._socket_factory = socket_factory or socket.socket
        self._last_status = {
            "state": "disconnected",
            "ready": False,
            "generation": 0,
            "error": "owner_unavailable",
        }
        self._mt5 = _RemoteMT5()

    @property
    def mapping_snapshot(self):
        """Expose immutable routing evidence obtained from shared settings.

        The owner validates the active session. The adapter supplies the
        configured logical-to-native table so existing provider-fence readers
        can keep their interface without opening a second MT5 connection.
        """
        routing = self._symbol_routing
        if routing is None:
            return None
        status = self.status()
        fingerprint = (status.get("fingerprint") or {}).get("id")
        if not status.get("ready") or fingerprint != routing.session_fingerprint:
            return None
        from .symbol_resolver import SymbolMappingSnapshot
        mapping = dict(routing.providers[routing.provider])
        digest = lambda value: hashlib.sha256(
            json.dumps(value, sort_keys=True, separators=(",", ":")).encode("utf-8")
        ).hexdigest()
        return SymbolMappingSnapshot(
            mapping_revision=int(status.get("generation") or 1),
            session_fingerprint=fingerprint,
            session_generation=int(status.get("generation") or 1),
            catalog_digest=digest(sorted(mapping.values())),
            mapping_digest=digest(sorted(mapping.items())),
            mapping=mapping,
            reverse_mapping={native: logical for logical, native in mapping.items()},
            provider=routing.provider,
            config_revision=routing.config_revision,
        )

    @property
    def published_mapping(self):
        """Compatibility alias for provider evidence consumers."""
        return self.mapping_snapshot

    @property
    def mt5(self):
        """A request-building MT5 facade for constants and ``call``."""
        return self._mt5

    def status(self, *, refresh=False):
        """Return owner status, degrading safely when the owner is absent."""
        try:
            result = self._request("status")
        except OwnerClientError as exc:
            self._last_status = {
                "state": "disconnected",
                "ready": False,
                "generation": self._last_status.get("generation", 0),
                "error": exc.code,
            }
        else:
            if (
                not isinstance(result, Mapping)
                or not isinstance(result.get("ready"), bool)
                or not isinstance(result.get("state"), str)
                or isinstance(result.get("generation"), bool)
                or not isinstance(result.get("generation"), int)
            ):
                self._last_status = {
                    "state": "error", "ready": False,
                    "generation": self._last_status.get("generation", 0),
                    "error": "malformed_response",
                }
            else:
                self._last_status = dict(result)
        return dict(self._last_status)

    session_status = status

    def ensure_connected(self):
        """Check owner readiness without attempting credentials or reconnects."""
        return bool(self.status().get("ready") is True)

    def resolve(self, logical_name):
        result = self._request("symbol_resolve", symbol=logical_name)
        if not isinstance(result, Mapping) or not isinstance(result.get("broker_symbol"), str):
            raise OwnerClientError("malformed_response", "owner returned an invalid symbol mapping")
        return result["broker_symbol"]

    def init_resolver(self, symbols=()):
        """Compatibility hook. Resolver initialization belongs to the owner."""
        return None

    def _resolver_scope(self, configured_symbols=()):
        """Return the configured logical scope used by provider evidence."""
        settings = self._settings
        if settings is None:
            return tuple(dict.fromkeys(configured_symbols))
        return tuple(dict.fromkeys((
            *settings.tick_service.symbols,
            *(item.name for item in settings.history_service.symbols),
        )))

    def is_resolved(self, logical_name):
        try:
            self.resolve(logical_name)
        except (OwnerClientError, SymbolResolutionError):
            return False
        return True

    def logical_symbol(self, broker_symbol):
        result = self._request("logical_symbol", symbol=broker_symbol)
        if not isinstance(result, Mapping) or not isinstance(result.get("logical_symbol"), str):
            raise OwnerClientError("malformed_response")
        return result["logical_symbol"]

    def reset(self):
        # The owner owns reconnect and reset. This hook preserves the worker
        # interface without allowing a caller to create a second connection.
        return None

    @property
    def session_generation(self):
        return self.status().get("generation")

    def call(self, operation):
        """Execute one allowlisted read through the owner.

        ``operation`` may be a wire operation name, a request mapping, or a
        callable such as ``lambda mt5: mt5.symbol_info_tick(symbol)``.
        """
        if isinstance(operation, str):
            return self._request(operation)
        if isinstance(operation, Mapping):
            payload = dict(operation)
            name = payload.pop("op", payload.pop("operation", None))
            if not isinstance(name, str):
                raise OwnerClientError("malformed_request", "operation name is required")
            return self._request(name, **payload)
        if not callable(operation):
            raise OwnerClientError("unsupported_operation", "operation must be callable or named")
        try:
            request = operation(self._mt5)
        except (OwnerClientError, SymbolResolutionError):
            # The callable may resolve a symbol first. Keep that failure.
            raise
        except Exception as exc:
            raise OwnerClientError("unsupported_operation", "operation could not be translated") from exc
        if request is None:
            return None
        if isinstance(request, tuple) and request and isinstance(request[0], _Operation):
            result = self.call(lambda _module: request[0])
            return (result, *request[1:])
        if not isinstance(request, _Operation):
            raise OwnerClientError("unsupported_operation", "operation is not allowlisted")
        result = self._request(request.name, **dict(request.fields))
        if request.name == "account_info" and isinstance(result, Mapping):
            # The owner only publishes a one-way login hash.  Supplying it as
            # ``login`` preserves the adapter's existing account contract
            # without exposing the broker login.
            result = _namespace(dict(result, login=result.get("login_hash")))
        elif request.name in {"positions_get", "orders_get", "history_deals_get", "history_orders_get"}:
            result = _namespace(result)
        if request.name == "tick" and isinstance(result, Mapping):
            return _attr_mapping(result.get("tick"))
        if request.name == "symbol_info" and isinstance(result, Mapping):
            result = _namespace(result)
        if request.name == "quote_schedule" and isinstance(result, Mapping):
            return dict(result)
        if request.name in {"history", "history_read", "history_range"} and isinstance(result, Mapping):
            return result.get("bars", [])
        return result

    def shutdown(self):
        """Compatibility hook. The owner owns the MT5 lifecycle."""
        return None

    def _request(self, operation: str, **fields):
        if operation not in {
            "status", "account_info", "resolve", "symbol_resolve", "logical_symbol", "tick",
            "history", "history_read", "history_range", "symbol_info", "positions_get", "orders_get",
            "quote_schedule",
            "history_deals_get", "history_orders_get", "order_calc_margin", "order_calc_profit", "constant",
        }:
            raise OwnerClientError("operation_not_allowed", "operation is not allowlisted")
        if operation in {"history", "history_read", "history_range"}:
            timeframe = fields.get("timeframe")
            if isinstance(timeframe, int):
                fields["timeframe"] = {
                    5: "M5", 15: "M15", 60: "H1", 1440: "D1",
                }.get(timeframe, timeframe)
        request = {"op": operation, **fields}
        try:
            raw = self._exchange(request)
        except OwnerClientError:
            raise
        except (OSError, socket.timeout) as exc:
            raise OwnerClientError("owner_unavailable") from exc
        return self.handle_line(raw, symbol=fields.get("symbol"))

    def _exchange(self, request):
        try:
            sock = self._socket_factory(socket.AF_UNIX, socket.SOCK_STREAM)
        except TypeError:
            # Small test doubles commonly expose a zero-argument factory.
            sock = self._socket_factory()
        try:
            sock.settimeout(self.timeout_seconds)
            sock.connect(self.socket_path)
            sock.sendall((json.dumps(request, default=_wire_value, separators=(",", ":")) + "\n").encode("utf-8"))
            chunks = bytearray()
            while b"\n" not in chunks:
                chunk = sock.recv(4096)
                if not chunk:
                    raise OwnerClientError("owner_disconnected")
                chunks.extend(chunk)
                if len(chunks) > self.max_response_bytes:
                    raise OwnerClientError("response_too_large")
            return bytes(chunks.split(b"\n", 1)[0])
        except OwnerClientError:
            raise
        except socket.timeout as exc:
            raise OwnerClientError("timeout") from exc
        except OSError as exc:
            raise OwnerClientError("owner_unavailable") from exc
        finally:
            try:
                sock.close()
            except Exception:
                pass

    def handle_line(self, line, *, symbol=None):
        """Validate one owner response line and return its result payload."""
        if not isinstance(line, (bytes, bytearray)) or len(line) > self.max_response_bytes:
            raise OwnerClientError("malformed_response")
        try:
            response = json.loads(bytes(line).decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise OwnerClientError("malformed_response") from exc
        if not isinstance(response, Mapping) or response.get("version") != PROTOCOL_VERSION:
            raise OwnerClientError("malformed_response")
        if response.get("ok") is not True:
            error = response.get("error")
            code = error.get("code") if isinstance(error, Mapping) else "owner_error"
            code = code or "owner_error"
            if isinstance(code, str) and code in SYMBOL_RESOLUTION_REASONS:
                # Same exception as the in-process client raises.
                raise SymbolResolutionError(symbol, code)
            # Name the owner's code (and its fixed-text reason) so a rejected
            # request is not reported as an unavailable owner.
            reason = error.get("message") if isinstance(error, Mapping) else None
            message = f"MT5 session owner rejected the request: {code}"
            if isinstance(reason, str) and reason:
                message = f"{message} ({reason})"
            raise OwnerClientError(code, message)
        if "result" not in response:
            raise OwnerClientError("malformed_response")
        return response["result"]


MT5OwnerClient = OwnerClient
OwnerMT5Client = OwnerClient
SessionOwnerClient = OwnerClient

__all__ = [
    "DEFAULT_TIMEOUT_SECONDS", "MAX_RESPONSE_BYTES", "MT5OwnerClient",
    "OwnerClient", "OwnerClientError", "OwnerMT5Client", "SessionOwnerClient",
]


def _date_args(args):
    if not args:
        return {}
    if len(args) == 1:
        return {"ticket": args[0]}
    if len(args) == 2:
        return {"from_dt": args[0], "to_dt": args[1]}
    raise OwnerClientError("unsupported_operation", "too many positional arguments")


def _namespace(value):
    if isinstance(value, Mapping):
        return SimpleNamespace(**{str(key): _namespace(item) for key, item in value.items()})
    if isinstance(value, list):
        return [_namespace(item) for item in value]
    return value


class _AttrMapping(dict):
    """Mapping that preserves MT5's attribute-read shape for callers."""

    def __getattr__(self, name):
        try:
            return self[name]
        except KeyError as exc:
            raise AttributeError(name) from exc


def _attr_mapping(value):
    if isinstance(value, Mapping):
        return _AttrMapping({str(key): _attr_mapping(item) for key, item in value.items()})
    if isinstance(value, list):
        return [_attr_mapping(item) for item in value]
    return value


def _wire_value(value):
    if isinstance(value, (datetime, date)):
        return value.isoformat()
    raise TypeError(f"unsupported wire value: {type(value).__name__}")
