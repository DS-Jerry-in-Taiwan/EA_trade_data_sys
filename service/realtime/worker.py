"""Exclusive owner of periodic MT5 Tick acquisition."""

import os
import threading
import uuid
from datetime import datetime, timezone

from service.config import Settings, load_settings
from service.infrastructure.ipc.tick_protocol import DEFAULT_SOCKET_PATH, PROTOCOL_VERSION
from service.infrastructure.mt5.client_factory import build_mt5_client
from service.infrastructure.mt5.session import session_identity
from service.infrastructure.mt5.symbol_resolver import SymbolResolutionError
from service.infrastructure.mt5.evidence import EvidenceState, EvidenceStore
from service.infrastructure.status.component_status import atomic_write_status
from service.config.time import normalize_mt5_epoch
from service.realtime.publisher import TickPublisher
from service.realtime.snapshot_store import TickSnapshotStore


class TickService:
    """Poll MT5, normalize Tick events, and publish them to local consumers."""

    def __init__(self, config_path=None, mt5_client=None,
                 publisher=None, snapshot_store=None, stop_event=None,
                 settings: Settings | None = None):
        settings = settings or load_settings(config_path)
        cfg = settings.tick_service
        self.symbols = list(cfg.symbols)
        self.broker_time = settings.broker_time
        self.interval = cfg.update_interval_seconds
        self.output_dir = cfg.output_dir
        self.socket_path = cfg.socket_path or DEFAULT_SOCKET_PATH
        self.max_retry_seconds = cfg.max_retry_seconds
        self.status_path = cfg.status_path
        self.evidence_store = EvidenceStore(
            os.environ.get("MT5_EVIDENCE_PATH", "/run/trade-data/mt5-evidence.json")
        )
        self.config_revision = (
            settings.symbol_routing.config_revision
            if settings.symbol_routing is not None else None
        )
        self.mt5_client = (
            mt5_client if mt5_client is not None
            else build_mt5_client(settings=settings, symbol_aliases=settings.symbol_aliases)
        )
        self.publisher = publisher if publisher is not None else TickPublisher(self.socket_path)
        self.snapshot_store = (
            snapshot_store if snapshot_store is not None
            else TickSnapshotStore(self.output_dir)
        )
        self.stop_event = stop_event if stop_event is not None else threading.Event()
        self._resolver_initialized = False
        # Every worker process gets a fresh epoch.  Downstream consumers can
        # therefore invalidate a snapshot even when the broker account and its
        # local generation happen to start at the same values after restart.
        self.session_epoch = uuid.uuid4().hex
        self._last_session_identity = None

    def _session_identity(self):
        getter = getattr(self.mt5_client, 'session_status', None)
        if callable(getter):
            try:
                status = getter(refresh=False)
            except TypeError:
                status = getter()
        else:
            status = None
        identity = session_identity(status)
        if identity is None:
            return None
        identity['session_epoch'] = self.session_epoch
        evidence = self._routing_evidence()
        if evidence is not None:
            identity.update(evidence)
        self._last_session_identity = identity
        return identity

    def _routing_evidence(self):
        routing = getattr(self.mt5_client, '_symbol_routing', None)
        if routing is None:
            return None
        snapshot = getattr(self.mt5_client, 'mapping_snapshot', None)
        if snapshot is None:
            return None
        return {
            'provider': snapshot.provider,
            'config_revision': snapshot.config_revision,
            'mapping_digest': snapshot.mapping_digest,
            'catalog_digest': snapshot.catalog_digest,
        }

    def _publish_status(self, state, **details):
        try:
            identity = self._session_identity()
            if identity is not None:
                details.update({key: identity[key] for key in (
                    'session_fingerprint', 'session_generation', 'provider',
                    'config_revision', 'mapping_digest', 'catalog_digest')
                    if key in identity})
            payload = atomic_write_status(
                self.status_path, 'tick_service', state, symbols=self.symbols, **details
            )
            evidence_state = "ready" if state == "healthy" else (
                "degraded" if state in {"starting", "syncing"} else "error"
            )
            try:
                self.evidence_store.update_component(
                    "tick", EvidenceState(
                        state=evidence_state, reason=details.get("detail"),
                        observed_at=payload["updated_at"],
                        details={"published_symbols": details.get("published_symbols", [])},
                    ), config_revision=self.config_revision,
                )
            except (OSError, ValueError):
                pass
            return payload
        except OSError as exc:
            print(f'[TickService] Status publication failed: {exc}')
            return None

    def fetch_ticks(self):
        if not self.mt5_client.ensure_connected():
            print(f'[{datetime.now()}] MT5 connection failed, retrying...')
            self._resolver_initialized = False
            return {}, False
        if not self._resolver_initialized:
            try:
                self.mt5_client.init_resolver(self.symbols)
            except SymbolResolutionError as exc:
                print(f'[TickService] Resolver initialization failed: {exc}')
                return {}, False
            self._resolver_initialized = True
            resolver = getattr(self.mt5_client, '_resolver', None)
            if resolver and resolver.unresolved:
                print(f'[TickService] WARNING: Unresolved symbols: {resolver.unresolved}')
        identity = self._session_identity()
        if getattr(self.mt5_client, '_symbol_routing', None) is not None and (
                identity is None or any(key not in identity for key in (
                    'provider', 'config_revision', 'mapping_digest', 'catalog_digest'))):
            return {}, False
        result = {}
        for symbol in self.symbols:
            try:
                # Resolve after the account guard runs and under the same
                # client lock as the read, so a reconciled account cannot use
                # the previous account's broker alias.
                tick = self.mt5_client.call(
                    lambda mt5: mt5.symbol_info_tick(self.mt5_client.resolve(symbol))
                )
                if tick:
                    source_timestamp = getattr(tick, 'time_msc', None)
                    if source_timestamp:
                        source_timestamp /= 1000
                    else:
                        source_timestamp = getattr(tick, 'time', None)
                    received_at = datetime.now(timezone.utc).isoformat()
                    source_time = (
                        normalize_mt5_epoch(source_timestamp, self.broker_time).isoformat()
                        if source_timestamp else received_at
                    )
                    result[symbol] = {
                        'version': PROTOCOL_VERSION, 'type': 'tick', 'symbol': symbol,
                        'bid': tick.bid, 'ask': tick.ask, 'last': tick.last,
                        'volume': tick.volume, 'source_time': source_time,
                        'received_at': received_at,
                    }
                    if identity is not None:
                        result[symbol].update(identity)
                    print(f'[{datetime.now()}] {symbol}: Bid={tick.bid}, Ask={tick.ask}')
            except SymbolResolutionError as exc:
                print(f'[{datetime.now()}] Error fetching {symbol}: {exc}')
                self._resolver_initialized = False
                return {}, False
            except Exception as exc:
                print(f'[{datetime.now()}] Error fetching {symbol}: {exc}')
                self.mt5_client.reset()
                self._resolver_initialized = False
                return result, False
        # MT5Client performs the same guarded identity check around each read;
        # retain an explicit boundary for injected clients and future adapters.
        if identity is not None and self._session_identity() != identity:
            return {}, False
        return result, True

    def save_ticks(self, ticks, identity=None):
        self.snapshot_store.save(ticks, session_identity=identity)

    @staticmethod
    def _ticks_identity(ticks):
        first = next(iter(ticks.values()), None)
        if not isinstance(first, dict):
            return None
        return {
            key: first[key]
            for key in ('session_fingerprint', 'session_generation', 'session_epoch',
                        'provider', 'config_revision', 'mapping_digest', 'catalog_digest')
            if key in first
        } or None

    def run(self):
        print(f'[TickService] Started. Symbols: {self.symbols}, Interval: {self.interval}s')
        retry_delay = min(1, self.max_retry_seconds)
        self.publisher.start()
        self._publish_status('starting')
        try:
            while not self.stop_event.is_set():
                try:
                    ticks, healthy = self.fetch_ticks()
                    snapshot_identity = self._ticks_identity(ticks)
                    if snapshot_identity is None and not healthy:
                        snapshot_identity = self._last_session_identity
                        invalidate = getattr(self.publisher, 'invalidate', None)
                        if callable(invalidate):
                            invalidate(snapshot_identity)
                    self.snapshot_store.save(ticks, session_identity=snapshot_identity)
                    for event in ticks.values():
                        self.publisher.publish(event)
                    self._publish_status(
                        'healthy' if healthy and len(ticks) == len(self.symbols) else 'unhealthy',
                        connected=healthy, published_symbols=sorted(ticks),
                    )
                    delay = self.interval if healthy else retry_delay
                    retry_delay = min(self.max_retry_seconds, retry_delay * 2 if not healthy else 1)
                except Exception as exc:
                    print(f'[{datetime.now()}] TickService error: {exc}')
                    self.mt5_client.reset()
                    self._resolver_initialized = False
                    self._publish_status('unhealthy', connected=False, detail=str(exc))
                    delay = retry_delay
                    retry_delay = min(self.max_retry_seconds, retry_delay * 2)
                self.stop_event.wait(delay)
        finally:
            self._publish_status('stopped', connected=False)
            self.publisher.stop()
            self.mt5_client.shutdown()

    def stop(self):
        self.stop_event.set()


__all__ = ["TickService"]
