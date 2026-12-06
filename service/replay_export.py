"""Read-only, session-bound MT5 replay export primitives.

This module deliberately does no file or network I/O.  The command-line worker
owns terminal-mode configuration and serialization; this module owns the MT5
read contract and the canonical, half-open UTC filtering rules.
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
import hashlib
import math
from numbers import Real
from types import SimpleNamespace
from typing import Any

from service.config.time import normalize_mt5_epoch
from service.domain.trades.errors import DealMappingError
from service.trade_query.mt5_deal_mapper import map_mt5_deal


CSV_FIELDS = {
    "deals.csv": (
        "deal_id", "order_id", "position_id", "time", "symbol", "side",
        "entry", "quantity", "price", "profit", "commission", "swap", "fee",
    ),
    "orders.csv": (
        "order_id", "time", "symbol", "side", "quantity", "price", "stop_loss",
    ),
    "bars.csv": (
        "open_time", "close_time", "open", "high", "low", "close", "symbol",
    ),
}

_TIMEFRAME_SECONDS = {
    "M1": 60, "M2": 120, "M3": 180, "M4": 240, "M5": 300,
    "M6": 360, "M10": 600, "M12": 720, "M15": 900, "M20": 1200,
    "M30": 1800, "H1": 3600, "H2": 7200, "H3": 10800, "H4": 14400,
}


class ReplayExportError(ValueError):
    """Safe-to-report failure while building an export bundle."""

    def __init__(self, code: str):
        self.code = code
        super().__init__(code)


def _utc(value: datetime, field: str) -> datetime:
    if not isinstance(value, datetime) or value.tzinfo is None or value.utcoffset() is None:
        raise ReplayExportError(f"invalid_{field}")
    return value.astimezone(timezone.utc)


def _iso(value: datetime) -> str:
    return value.astimezone(timezone.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z")


def _required(raw: object, name: str) -> Any:
    if isinstance(raw, dict):
        try:
            return raw[name]
        except KeyError as exc:
            raise ReplayExportError("invalid_mt5_record") from exc
    try:
        return getattr(raw, name)
    except AttributeError as exc:
        raise ReplayExportError("invalid_mt5_record") from exc


def _optional(raw: object, name: str, default: Any = None) -> Any:
    if isinstance(raw, dict):
        return raw.get(name, default)
    return getattr(raw, name, default)


def _finite(value: Any, code: str = "invalid_mt5_record") -> float:
    if isinstance(value, bool) or not isinstance(value, Real):
        raise ReplayExportError(code)
    result = float(value)
    if not math.isfinite(result):
        raise ReplayExportError(code)
    return result


def _session(client, expected_fingerprint: str) -> tuple[str, int]:
    if not isinstance(expected_fingerprint, str) or not expected_fingerprint.strip():
        raise ReplayExportError("invalid_expected_session")
    if not client.ensure_connected():
        raise ReplayExportError("session_not_ready")
    status = client.session_status()
    fp = status.get("fingerprint") if isinstance(status, dict) else None
    actual = fp.get("id") if isinstance(fp, dict) else None
    generation = status.get("generation") if isinstance(status, dict) else None
    if (not isinstance(status, dict) or not status.get("ready") or actual != expected_fingerprint
            or isinstance(generation, bool) or not isinstance(generation, int) or generation < 1):
        raise ReplayExportError("session_mismatch")
    return actual, generation


def _query_envelope(start: datetime, end: datetime, broker_time) -> tuple[datetime, datetime]:
    """Return a conservative raw MT5 envelope for configured wall offsets."""
    offsets = [0]
    schedule = getattr(broker_time, "schedule", ()) or ()
    offsets.extend(int(item.offset_seconds) for item in schedule)
    # MT5 API boundaries are interpreted as UTC instants by the Python API;
    # querying every documented wall-clock interpretation avoids losing edge
    # rows, and the canonical UTC filter below removes the extra rows.
    return start + timedelta(seconds=min(offsets)), end + timedelta(seconds=max(offsets))


def _timestamp(raw: object, field: str, broker_time, millisecond_field: str | None = None) -> datetime:
    value = _optional(raw, millisecond_field) if millisecond_field else None
    divisor = 1000 if value is not None else 1
    if value is None:
        value = _required(raw, field)
    try:
        return normalize_mt5_epoch(value / divisor, broker_time)
    except (TypeError, ValueError, OverflowError, OSError) as exc:
        raise ReplayExportError("invalid_mt5_timestamp") from exc


def _deal_rows(raw_deals, start, end, broker_time, symbol):
    if raw_deals is None:
        raise ReplayExportError("deals_read_failed")
    rows = []
    order_tickets: set[int] = set()
    excluded_accounting = 0
    try:
        for raw in raw_deals:
            occurred = _timestamp(raw, "time", broker_time, "time_msc")
            if not start <= occurred < end:
                continue
            deal_type_code = _required(raw, "type")
            if deal_type_code not in (0, 1):
                excluded_accounting += 1
                continue
            if _required(raw, "symbol") != symbol:
                continue
            deal = map_mt5_deal(SimpleNamespace(**raw) if isinstance(raw, dict) else raw)
            profit = float(deal.profit)
            commission = float(deal.commission)
            swap = float(deal.swap)
            rows.append({
                "deal_id": deal.deal_id, "order_id": deal.order_id,
                "position_id": deal.position_id, "time": _iso(occurred),
                "symbol": deal.symbol, "side": deal.deal_type,
                "entry": deal.entry_type, "quantity": deal.volume,
                "price": deal.price, "profit": profit,
                "commission": commission, "swap": swap,
                "fee": _finite(_optional(raw, "fee", 0.0)),
            })
            if deal.order_id > 0:
                order_tickets.add(deal.order_id)
    except DealMappingError as exc:
        raise ReplayExportError("invalid_mt5_deal") from exc
    rows.sort(key=lambda row: (row["time"], row["deal_id"]))
    return rows, sorted(order_tickets), excluded_accounting


def _order_rows(client, tickets, symbol, broker_time):
    rows_by_ticket = {}
    missing = 0
    for ticket in tickets:
        records = client.call(lambda mt5, ticket=ticket: _record_snapshots(
            mt5.history_orders_get(ticket=ticket),
            ("ticket", "symbol", "type", "volume_initial", "price_open", "sl", "time_setup", "time_setup_msc"),
        ))
        if records is None:
            raise ReplayExportError("orders_read_failed")
        matched = False
        for raw in records:
            if _required(raw, "ticket") != ticket:
                continue
            native_symbol = _required(raw, "symbol")
            if native_symbol != symbol:
                continue
            setup = _timestamp(raw, "time_setup", broker_time, "time_setup_msc")
            order_type = _optional(raw, "type")
            side = {0: "BUY", 1: "SELL", 2: "BUY", 3: "SELL", 4: "BUY", 5: "SELL", 6: "BUY", 7: "SELL"}.get(order_type)
            quantity = _finite(_required(raw, "volume_initial"))
            price = _finite(_required(raw, "price_open"))
            if side is None or quantity <= 0:
                continue
            if matched:
                raise ReplayExportError("duplicate_referenced_order")
            matched = True
            rows_by_ticket[ticket] = {
                "order_id": ticket, "time": _iso(setup),
                "symbol": native_symbol, "side": side,
                "quantity": quantity,
                "price": price,
                # MT5's final SL has no trustworthy set-time in history.
                "stop_loss": "",
            }
        if not matched:
            missing += 1
    return [rows_by_ticket[t] for t in sorted(rows_by_ticket)], missing


def _bar_rows(raw_bars, symbol, timeframe, start, end, broker_time):
    if raw_bars is None:
        raise ReplayExportError("bars_read_failed")
    duration = timedelta(seconds=_TIMEFRAME_SECONDS[timeframe])
    rows = []
    now = datetime.now(timezone.utc)
    seen = set()
    for raw in raw_bars:
        opened = _timestamp(raw, "time", broker_time)
        closed = opened + duration
        if opened in seen:
            raise ReplayExportError("duplicate_bar_timestamp")
        seen.add(opened)
        # A bar is emitted only when its fixed intraday close is in range and
        # already elapsed.  No calendar is configured to prove session gaps.
        if not (start <= opened < end and closed <= end and closed <= now):
            continue
        o, h, l, c = (_finite(_required(raw, field)) for field in ("open", "high", "low", "close"))
        volume = _finite(_required(raw, "tick_volume"))
        if volume < 0 or h < max(o, c, l) or l > min(o, c, h):
            raise ReplayExportError("invalid_mt5_bar")
        rows.append({
            "open_time": _iso(opened), "close_time": _iso(closed),
            "open": o, "high": h, "low": l, "close": c, "symbol": symbol,
        })
    rows.sort(key=lambda row: row["open_time"])
    return rows


def _record_snapshots(records, fields):
    """Materialize RPyC record proxies while still inside ``MT5Client.call``."""
    if records is None:
        return None
    snapshots = []
    for row in records:
        snapshot = {}
        for field in fields:
            if isinstance(row, dict) and field in row:
                snapshot[field] = row[field]
                continue
            try:
                snapshot[field] = getattr(row, field)
                continue
            except (AttributeError, TypeError):
                pass
            try:
                snapshot[field] = row[field]
            except (KeyError, IndexError, TypeError, ValueError):
                pass
        snapshots.append(snapshot)
    return tuple(snapshots)


def build_bundle(client, *, expected_fingerprint, symbol, start, end, timeframe, broker_time) -> dict:
    """Read and normalize replay evidence from the currently selected MT5 account.

    ``None`` from a required history call means the read failed; an empty
    sequence means the read succeeded and contained no rows.
    """
    start, end = _utc(start, "start"), _utc(end, "end")
    if end <= start or end > datetime.now(timezone.utc):
        raise ReplayExportError("invalid_interval")
    if not isinstance(symbol, str) or not symbol.strip():
        raise ReplayExportError("invalid_symbol")
    if timeframe not in _TIMEFRAME_SECONDS:
        raise ReplayExportError("unsupported_timeframe")

    if start.microsecond % 1000 or end.microsecond % 1000:
        raise ReplayExportError("interval_precision_exceeds_milliseconds")
    if end - start > timedelta(days=7):
        raise ReplayExportError("interval_exceeds_seven_days")
    fingerprint, generation = _session(client, expected_fingerprint)
    catalog = client.call(lambda mt5: tuple(
        getattr(item, "name", "") for item in (mt5.symbols_get() or ())
    ))
    if symbol not in catalog:
        raise ReplayExportError("symbol_not_in_native_catalog")
    native_symbol = symbol

    query_start, query_end = _query_envelope(start, end, broker_time)
    raw_deals = client.call(lambda mt5: _record_snapshots(
        mt5.history_deals_get(query_start, query_end),
        ("ticket", "order", "position_id", "time", "symbol", "type", "entry",
         "time_msc", "volume", "price", "profit", "commission", "swap", "fee", "comment"),
    ))
    deal_rows, order_tickets, excluded_accounting = _deal_rows(
        raw_deals, start, end, broker_time, native_symbol
    )
    order_rows, missing_order_count = _order_rows(client, order_tickets, native_symbol, broker_time)

    def read_bars(mt5):
        timeframe_value = getattr(mt5, f"TIMEFRAME_{timeframe}", None)
        if timeframe_value is None:
            raise ReplayExportError("unsupported_timeframe")
        return _record_snapshots(mt5.copy_rates_range(
            native_symbol, timeframe_value, query_start, query_end
        ), ("time", "open", "high", "low", "close", "tick_volume", "spread", "real_volume"))

    raw_bars = client.call(read_bars)
    bar_rows = _bar_rows(raw_bars, symbol, timeframe, start, end, broker_time)
    if not client.ensure_connected():
        raise ReplayExportError("session_changed_during_export")

    session_status = client.session_status()
    if (not session_status.get("ready")
            or session_status.get("generation") != generation
            or (session_status.get("fingerprint") or {}).get("id") != expected_fingerprint):
        raise ReplayExportError("session_changed_during_export")
    fingerprint_info = session_status.get("fingerprint", {})
    broker = fingerprint_info.get("server")
    time_source = getattr(broker_time, "source", None)
    if not isinstance(broker, str) or not broker.strip():
        raise ReplayExportError("broker_identity_unavailable")
    if not isinstance(time_source, str) or not time_source.strip() or time_source.lower() == "configuration":
        raise ReplayExportError("time_source_unavailable")
    status = "empty" if not deal_rows else "partial"
    opaque_account = hashlib.sha256(fingerprint.encode("utf-8")).hexdigest()[:16]
    manifest = {
        "version": "1",
        "broker": broker,
        "market_broker": broker,
        "market_symbol": symbol,
        "account": opaque_account,
        "symbol": symbol,
        "start": _iso(start),
        "end": _iso(end),
        "time_source": time_source,
        "session_generation": generation,
        "deal_count": len(deal_rows),
        "order_count": len(order_rows),
        "bar_count": len(bar_rows),
        "coverage": {
            "interval": "[start,end)", "closed_bars_only": True,
            "complete": False,
            "limitation": "broker trading calendar completeness is not configured",
        },
        "export_status": status,
        "missing_referenced_orders": missing_order_count,
        "excluded_independent_accounting_deals": excluded_accounting,
    }
    diagnostics = {
        "excluded_independent_accounting_deals": excluded_accounting,
        "missing_referenced_orders": missing_order_count,
        "status": status,
        "session_generation": generation,
        "native_symbol": native_symbol,
        "query_start_utc": _iso(query_start),
        "query_end_utc": _iso(query_end),
        "coverage_code": "calendar_unproven",
    }
    return {
        "manifest.json": manifest,
        "deals.csv": deal_rows,
        "orders.csv": order_rows,
        "bars.csv": bar_rows,
        "diagnostics": diagnostics,
    }


__all__ = ["CSV_FIELDS", "ReplayExportError", "build_bundle"]
