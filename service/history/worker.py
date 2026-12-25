import os
import hashlib
import tempfile
import time
import signal
import fcntl
import uuid
import json
import numpy as np
import pandas as pd
from datetime import datetime, timezone
from concurrent.futures import ThreadPoolExecutor, TimeoutError as FutureTimeoutError

from service.config import Settings, load_settings
from service.history.repository import history_storage_id
from service.infrastructure.mt5.client_factory import build_mt5_client
from service.infrastructure.mt5.session_owner import MAX_HISTORY_COUNT
from service.infrastructure.mt5.session import AccountSessionTransition, session_identity
from service.infrastructure.mt5.calendar import CalendarObservation, normalize_utc
from service.infrastructure.status.component_status import (
    atomic_write_status,
)
from service.infrastructure.mt5.evidence import EvidenceState, EvidenceStore
from service.infrastructure.observability import metrics as default_metrics

class HistoryService:
    SUPPORTED_TIMEFRAMES = {
        'M5': pd.Timedelta(minutes=5),
        'M15': pd.Timedelta(minutes=15),
        'H1': pd.Timedelta(hours=1),
        'D1': pd.Timedelta(days=1),
    }
    DEFAULT_MINIMUM_BARS = {
        'M5': 500,
        'M15': 200,
        'H1': 500,
        'D1': 200,
    }
    DEFAULT_FETCH_MARGIN_BARS = 20
    DEFAULT_FETCH_PAGE_SIZE = 500
    DEFAULT_FETCH_TIMEOUT_SECONDS = 10

    def __init__(self, config_path=None, mt5_client=None,
                 settings: Settings | None = None, calendar_adapter=None):
        settings = settings or load_settings(config_path)
        cfg = settings.history_service
        self.symbols = [symbol.as_legacy_dict() for symbol in cfg.symbols]
        self.interval = cfg.update_interval_seconds
        self.data_path = cfg.data_path
        self.status_path = cfg.status_path
        self.evidence_store = EvidenceStore(
            os.environ.get("MT5_EVIDENCE_PATH", "/run/trade-data/mt5-evidence.json")
        )
        self.config_revision = (
            settings.symbol_routing.config_revision
            if settings.symbol_routing is not None else None
        )
        configured_minimums = cfg.minimum_bars
        self.minimum_bars = {
            timeframe: int(configured_minimums.get(timeframe, minimum))
            for timeframe, minimum in self.DEFAULT_MINIMUM_BARS.items()
        }
        self.fetch_margin_bars = int(
            cfg.fetch_margin_bars
        )
        self.retention_margin_bars = int(
            cfg.retention_margin_bars
            if cfg.retention_margin_bars is not None
            else self.fetch_margin_bars
        )
        self.fetch_page_size = int(
            cfg.fetch_page_size
        )
        self.fetch_timeout_seconds = float(
            cfg.fetch_timeout_seconds
        )
        self.full_refresh_interval_seconds = float(
            cfg.full_refresh_interval_seconds
        )
        if self.fetch_margin_bars < 0:
            raise ValueError('fetch_margin_bars must be non-negative')
        if self.retention_margin_bars < 0:
            raise ValueError('retention_margin_bars must be non-negative')
        if self.fetch_page_size <= 0:
            raise ValueError('fetch_page_size must be positive')
        if self.fetch_page_size > MAX_HISTORY_COUNT:
            # The session owner rejects any history read above this count, so
            # a larger page fails every deep read (M5, M15) at runtime.
            raise ValueError(
                f'fetch_page_size must not exceed {MAX_HISTORY_COUNT} '
                '(session owner per-request cap)'
            )
        if self.fetch_timeout_seconds <= 0:
            raise ValueError('fetch_timeout_seconds must be positive')
        if self.full_refresh_interval_seconds <= 0:
            raise ValueError('full_refresh_interval_seconds must be positive')
        if any(value <= 0 for value in self.minimum_bars.values()):
            raise ValueError('minimum_bars values must be positive')
        self.mt5_client = (
            mt5_client if mt5_client is not None
            else build_mt5_client(settings=settings, symbol_aliases=settings.symbol_aliases)
        )
        self.calendar_adapter = calendar_adapter
        # Issue 190: optional prover of retroactive schedule windows. The
        # composition root attaches it; direct construction has none.
        self.retro_prover = None
        self._resolver_initialized = False
        # MT5Client serializes calls with one lock, so multiple executor workers
        # only accumulate blocked retries. Keep exactly one operation in flight
        # and recover after that timed-out operation eventually completes.
        self._executor = ThreadPoolExecutor(max_workers=1)
        self._inflight_future = None
        self._closed = False
        self.sync_status = {}
        # A process-scoped provenance id makes an old publication observable
        # after a worker restart.  The version advances only when a cache is
        # atomically published, while heartbeat status continues independently.
        self.provenance_id = uuid.uuid4().hex
        self.publication_version = 0
        self.last_successful_scan = None
        self.last_successful_publish = None
        self._cycle_published = False
        self._verified_gaps = {}
        self._staged_gaps = {}
        # Issue 204: gaps verified under the current session whose hourly
        # certificate expired and that wait for a bounded recheck.
        self._recheck_gaps = {}
        # Calendar evidence is memoized with the same one-hour horizon as gap
        # certificates so status metadata remains useful on later refreshes.
        self._calendar_gap_evidence = {}
        # Monotonic time of the last full-depth MT5 read per series. A worker
        # restart has none, so its first cycle reads the full depth again.
        self._last_full_fetch = {}
        # Issue 199: gap monitoring. Gaps already reported per series, keyed by
        # (start, end). In memory only: a restart may report a gap once more.
        self.metrics = default_metrics
        self._reported_gaps = {}
        # Issue 211: content fingerprint and file stat of the CSV this worker
        # last wrote, per path. In memory only: a restart writes once more.
        self._csv_written = {}
        os.makedirs(self.data_path, exist_ok=True)

    def _get_timeframe_attr(self, tf_str):
        if tf_str not in self.SUPPORTED_TIMEFRAMES:
            return None
        if not self.mt5_client.mt5:
            return None
        return getattr(self.mt5_client.mt5, f'TIMEFRAME_{tf_str}', None)

    def _fetch_count(self, timeframe):
        """Include one forming bar because MT5 position zero may be incomplete."""
        return self._retention_count(timeframe) + 1

    def _retention_count(self, timeframe):
        return self.minimum_bars[timeframe] + self.retention_margin_bars

    def _tail_fetch_count(self, symbol, timeframe, old_df, cached_source,
                          filepath, now=None):
        """Bars to read when the published cache already holds the full depth.

        Issue 188: a 90-day series is tens of thousands of bars. Reading the
        whole depth every cycle costs about 60 MT5 pages per M5 series. When
        the cache is published (``.ready``), comes from the same broker
        symbol, holds the full retention and had a full read within
        ``full_refresh_interval_seconds``, read only the bars since its last
        bar plus ``fetch_margin_bars``. Return ``None`` to read the full depth.
        """
        if old_df is None or cached_source is None or 'time' not in old_df:
            return None
        if len(old_df.index) < self._retention_count(timeframe):
            return None
        if not os.path.exists(self._ready_path(filepath)):
            return None
        last_full = self._last_full_fetch.get((symbol, timeframe))
        if last_full is None or time.monotonic() - last_full >= self.full_refresh_interval_seconds:
            return None
        parsed = pd.to_datetime(old_df['time'], utc=True, errors='coerce')
        if parsed.isna().any():
            return None
        current = pd.Timestamp(now or datetime.now(timezone.utc))
        current = (current.tz_localize('UTC') if current.tzinfo is None
                   else current.tz_convert('UTC'))
        elapsed = current - parsed.max()
        if elapsed < pd.Timedelta(0):
            return None
        duration = self.SUPPORTED_TIMEFRAMES[timeframe]
        # Bars since the last cached bar, the overlap margin, and one bar that
        # may still be forming (position zero).
        count = int(-(-elapsed // duration)) + self.fetch_margin_bars + 1
        return count if count < self._fetch_count(timeframe) else None

    @staticmethod
    def _tail_overlaps_cache(rates, old_df, source_exhausted, source_identity,
                             cached_source):
        """A tail read is usable only if it reaches back into the cached bars."""
        if rates is None or rates.empty or source_exhausted:
            return False
        if source_identity is None or source_identity[0] != cached_source:
            return False
        fetched = pd.to_datetime(pd.to_numeric(rates['time'], errors='coerce'),
                                 unit='s', utc=True, errors='coerce')
        cached = pd.to_datetime(old_df['time'], utc=True, errors='coerce')
        if fetched.isna().any() or cached.isna().any():
            return False
        # The tail must share at least one actual bar with the cache, so
        # the stitch point is verified rather than inferred from bounds.
        # Issue 211: compare int64 nanoseconds, not a Python set of Timestamps.
        fetched_ns = fetched.dt.as_unit('ns').astype('int64').to_numpy()
        cached_ns = cached.dt.as_unit('ns').astype('int64').to_numpy()
        if cached_ns.size == 0:
            return False
        return bool(fetched_ns.min() <= cached_ns.max()
                    and np.isin(fetched_ns, cached_ns).any())

    def _set_status(self, symbol, timeframe, state, **details):
        generation = details.get('session_generation') or self._session_generation() or 1
        status = {
            'state': state,
            'logical_symbol': symbol,
            'source_symbol': details.get('source_symbol') or symbol,
            'timeframe': timeframe,
            'minimum_bars': self.minimum_bars[timeframe],
            'bars': int(details.get('bars', 0) or 0),
            'source_exhausted': bool(details.get('source_exhausted', False)),
            'session_generation': max(1, int(generation)),
            # Calendar integration is optional; unknown is explicit and
            # clients must not infer a market-open state from cache freshness.
            'session_state': details.get('session_state', 'unknown'),
            'calendar_revision': details.get('calendar_revision', 'unknown'),
            'effective_from': details.get('effective_from'),
            'effective_until': details.get('effective_until'),
            'gaps': details.get('gaps') if isinstance(details.get('gaps'), list) else [],
            'updated_at': datetime.now(timezone.utc).isoformat(),
            'provenance_id': self.provenance_id,
        }
        current_identity = None if self._history_call_running() else self._session_identity()
        if current_identity is not None:
            status['session_fingerprint'] = current_identity['session_fingerprint']
        status.update(details)
        routing = getattr(self.mt5_client, '_symbol_routing', None)
        snapshot = (getattr(self.mt5_client, 'mapping_snapshot', None)
                    if routing is not None and not self._history_call_running() else None)
        if snapshot is not None:
            status.update({key: getattr(snapshot, key) for key in (
                'provider', 'config_revision', 'mapping_digest', 'catalog_digest')})
        self.sync_status[(symbol, timeframe)] = status
        return status

    def get_sync_status(self):
        return {f'{symbol}:{timeframe}': dict(status)
                for (symbol, timeframe), status in self.sync_status.items()}

    def _publish_status(self, state, **details):
        heartbeat_at = datetime.now(timezone.utc).isoformat()
        sync = self.get_sync_status()
        current_identity = None if self._history_call_running() else self._session_identity()
        if current_identity is not None:
            details.setdefault('session_fingerprint', current_identity['session_fingerprint'])
            details.setdefault('session_generation', current_identity['session_generation'])
        routing = getattr(self.mt5_client, '_symbol_routing', None)
        snapshot = (getattr(self.mt5_client, 'mapping_snapshot', None)
                    if routing is not None and not self._history_call_running() else None)
        if routing is not None:
            if snapshot is not None:
                details.update({key: getattr(snapshot, key) for key in (
                    'provider', 'config_revision', 'mapping_digest', 'catalog_digest')})
        try:
            payload = atomic_write_status(
                self.status_path, 'history_service', state,
                # ``heartbeat`` is liveness only.  Consumers must use
                # ``cache_readiness`` for a cache-level readiness decision.
                heartbeat={'state': 'alive', 'updated_at': heartbeat_at},
                sync=sync,
                cache_readiness=sync,
                storage_id=history_storage_id(self.data_path),
                provenance_id=self.provenance_id,
                publication_version=self.publication_version,
                session_epoch=self.provenance_id,
                last_successful_scan=self.last_successful_scan,
                last_successful_publish=self.last_successful_publish,
                **details,
            )
            evidence_state = "ready" if state == "healthy" else (
                "degraded" if state in {"starting", "syncing"} else "error"
            )
            try:
                self.evidence_store.update_component(
                    "history", EvidenceState(
                        state=evidence_state, reason=details.get("detail"),
                        observed_at=payload["updated_at"],
                        details={"publication_version": self.publication_version},
                    ), config_revision=self.config_revision,
                )
            except (OSError, ValueError):
                pass
            return payload
        except OSError as exc:
            # A full/read-only runtime directory degrades observability, not
            # the independent history persistence loop itself.
            print(f'[HistoryService] Status publication failed: {exc}')
            return None

    def _session_generation(self):
        guard = getattr(self.mt5_client, 'session_guard', None)
        if guard is not None:
            return getattr(guard, 'generation', None)
        return getattr(self.mt5_client, 'session_generation', None)

    def _session_identity(self):
        getter = getattr(self.mt5_client, 'session_status', None)
        if callable(getter):
            try:
                status = getter(refresh=False)
            except TypeError:
                status = getter()
            identity = session_identity(status)
            return self._with_mapping_evidence(identity)
        guard = getattr(self.mt5_client, 'session_guard', None)
        status = guard.status() if callable(getattr(guard, 'status', None)) else None
        return self._with_mapping_evidence(session_identity(status))

    def _with_mapping_evidence(self, identity):
        if (identity is None or getattr(self.mt5_client, '_symbol_routing', None) is None
                or self._history_call_running()):
            return identity
        snapshot = getattr(self.mt5_client, 'mapping_snapshot', None)
        if snapshot is None:
            return identity
        identity.update({key: getattr(snapshot, key) for key in (
            'provider', 'config_revision', 'mapping_digest', 'catalog_digest')})
        return identity

    def _history_call_running(self):
        return self._inflight_future is not None and not self._inflight_future.done()

    def _mark_pending_history_call(self, sym_conf):
        for timeframe in sym_conf['timeframes']:
            normalized = str(timeframe).upper()
            if normalized in self.minimum_bars:
                self._set_status(
                    sym_conf['name'], normalized, 'error',
                    detail='previous timed-out MT5 history call is still running',
                )

    def _fetch_pages(self, symbol, timeframe_attr, target_count,
                     filepath=None, cached_source=None):
        """Fetch newest-to-oldest MT5 pages until enough rows or source exhaustion."""
        pages = []
        offset = 0
        source_exhausted = False
        source_identity = None
        deadline = time.monotonic() + self.fetch_timeout_seconds
        while offset < target_count:
            if time.monotonic() >= deadline:
                raise TimeoutError('MT5 positional history budget exhausted')
            requested = min(self.fetch_page_size, target_count - offset)
            if self._inflight_future is not None:
                if not self._inflight_future.done():
                    raise TimeoutError('previous timed-out MT5 history call is still running')
                # Consume a late result/exception before allowing another call.
                try:
                    self._inflight_future.result()
                except Exception:
                    pass
                self._inflight_future = None
            def read_page(mt5, pos=offset, count=requested,
                          expected_identity=source_identity):
                # Resolve only after call() has checked/reconciled the account
                # and while it holds the same lock as the actual MT5 read.
                broker_symbol = self.mt5_client.resolve(symbol)
                identity = (broker_symbol, self._session_generation())
                if expected_identity is not None and identity != expected_identity:
                    raise AccountSessionTransition(
                        'MT5 account session changed between history pages'
                    )
                if filepath is not None and cached_source != broker_symbol:
                    # Revoke another instrument's cache before a network call
                    # that might time out, using the current guarded mapping.
                    self._invalidate_cache(filepath)
                rates = mt5.copy_rates_from_pos(
                    broker_symbol, timeframe_attr, pos, count
                )
                return rates, identity

            future = self._executor.submit(self.mt5_client.call, read_page)
            self._inflight_future = future
            try:
                rates, identity = future.result(timeout=max(0.001, deadline - time.monotonic()))
            except FutureTimeoutError as exc:
                raise TimeoutError(
                    f'MT5 history page timed out after {self.fetch_timeout_seconds:g}s'
                ) from exc
            finally:
                if future.done():
                    self._inflight_future = None

            source_identity = identity
            if rates is None:
                raise ValueError('MT5 history returned None')
            page = pd.DataFrame(rates)
            if len(page) > requested:
                raise ValueError('MT5 history page exceeds requested count')
            if page.empty:
                source_exhausted = True
                break
            pages.append(page)
            offset += len(page.index)

        if not pages:
            return pd.DataFrame(), source_exhausted, source_identity
        return (
            pd.concat(pages, ignore_index=True).iloc[:target_count],
            source_exhausted,
            source_identity,
        )

    def _update_retro_window(self, broker_symbol, timeframe, frame):
        """Re-check the retroactive schedule proof from the fetched bars.

        Issue 190: the proof uses the bars this worker fetched, never MT5
        cache files. It runs before gap classification, so a changed bar
        set replaces or removes the record first. A failure removes the
        record (inside the prover) and never blocks publication.
        """
        prover = getattr(self, 'retro_prover', None)
        if prover is None:
            return
        try:
            prover.update(broker_symbol, timeframe, frame)
        except Exception as exc:
            print(f'[{datetime.now()}] Retro schedule proof failed for '
                  f'{broker_symbol} {timeframe}: {exc}')

    def _verify_gaps(self, symbol, timeframe_attr, timeframe, frame, identity, now):
        """Verify only interior holes, including both closed broker boundaries.

        A range response is authoritative only if its boundaries match the
        positional snapshot. No synthetic bars are ever inserted. Bound work
        per refresh; unfinished verification must not publish readiness.
        """
        key = (symbol, timeframe)
        staged_identity, staged, staged_at = self._staged_gaps.get(key, (None, {}, 0))
        if staged_identity != identity or time.monotonic() - staged_at >= 3600:
            staged, staged_at = {}, time.monotonic()
        # Issue 188: a 90-day series holds tens of thousands of rows. Find the
        # few discontinuities with one vectorized pass and touch only those
        # rows; a per-row ``iloc`` scan costs seconds per series per cycle.
        gap_positions = self._gap_positions(frame, timeframe)
        current_signatures = set()
        for i in gap_positions:
            a, b = frame.iloc[i - 1], frame.iloc[i]
            current_signatures.add(tuple((row['time'], *(row[c] for c in ('open', 'high', 'low', 'close')))
                                         for row in (a, b)))
        staged = {signature: rows for signature, rows in staged.items()
                  if signature in current_signatures}
        self._staged_gaps[key] = (identity, staged, staged_at)
        remembered_identity, remembered, verified_at = self._verified_gaps.get(key, (None, set(), 0))
        remembered_metadata = self._calendar_gap_evidence.get(key, {})
        recheck_identity, recheck = self._recheck_gaps.get(key, (None, set()))
        if recheck_identity != identity:
            recheck = set()
        if remembered_identity != identity or time.monotonic() - verified_at >= 3600:
            # Issue 204: an expired certificate of the same session is due
            # for a recheck, not unverified. A new session voids them all.
            recheck = recheck | remembered if remembered_identity == identity else set()
            remembered = set()
            verified_at = time.monotonic()
            remembered_metadata = {}
        self._recheck_gaps[key] = (identity, recheck)
        active = set()
        deferred = set()
        additions = []
        gap_metadata = []
        duration = self.SUPPORTED_TIMEFRAMES[timeframe]
        deadline = time.monotonic() + self.fetch_timeout_seconds
        calls = 0
        for index in gap_positions:
            left, right = frame.iloc[index - 1], frame.iloc[index]
            signature = tuple((row['time'], *(row[c] for c in ('open', 'high', 'low', 'close')))
                              for row in (left, right))
            active.add(signature)
            if signature in remembered_metadata:
                gap_metadata.append(remembered_metadata[signature])
            if signature in staged:
                additions.append(staged[signature])
                continue
            if signature in remembered:
                continue
            # No calendar seam (direct construction, tests): fall through to
            # bounded MT5 range verification as before. A configured seam that
            # answers ``unknown`` keeps the observed bars and records the gap.
            if self.calendar_adapter is not None:
                left_time = left['time'].to_pydatetime()
                right_time = right['time'].to_pydatetime()
                try:
                    adapter = self.calendar_adapter
                    classify = getattr(adapter, 'classify_gap', None)
                    if classify is None:
                        classify = getattr(adapter, 'classify', None)
                    if classify is None:
                        raise ValueError('calendar adapter does not implement classify_gap')
                    observation = classify(symbol, left_time, right_time, timeframe)
                    if isinstance(observation, dict):
                        observation = CalendarObservation(**observation)
                    if not isinstance(observation, CalendarObservation):
                        raise ValueError('calendar adapter returned invalid observation')
                    if not observation.covers(left_time, right_time):
                        raise ValueError('calendar observation does not cover history gap')
                except Exception as exc:
                    raise ValueError(f'calendar gap classification failed: {exc}') from exc
                evidence = {
                    'start': left_time.isoformat().replace('+00:00', 'Z'),
                    'end': right_time.isoformat().replace('+00:00', 'Z'),
                    'state': observation.state,
                    'reason': observation.reason,
                    'source': observation.source,
                    'revision': observation.revision,
                    'effective_from': observation.effective_from.isoformat().replace('+00:00', 'Z'),
                    'effective_until': observation.effective_until.isoformat().replace('+00:00', 'Z'),
                }
                remembered_metadata[signature] = evidence
                gap_metadata.append(evidence)
                if observation.state == 'unknown':
                    # The bars remain usable as returned by MT5. Without a
                    # calendar answer, range verification cannot prove a closure
                    # and must not prevent publication or consume the per-cycle
                    # MT5 verification budget.
                    continue
                if observation.state == 'closed':
                    remembered.add(signature)
                    self._verified_gaps[key] = (identity, remembered, verified_at)
                    continue
            if calls >= 8 or time.monotonic() >= deadline:
                if signature in recheck:
                    # Already verified under this session: keep it and
                    # recheck it in a later bounded cycle (issue 204).
                    deferred.add(signature)
                    continue
                raise ValueError('history gap verification budget exhausted')
            if right['time'] - left['time'] > duration * self._retention_count(timeframe) * 32:
                raise ValueError('history gap exceeds bounded verification span')
            def read_range(mt5):
                current = (self.mt5_client.resolve(symbol), self._session_generation())
                if current != identity:
                    raise AccountSessionTransition('MT5 account session changed during gap verification')
                return mt5.copy_rates_range(current[0], timeframe_attr,
                                           left['time'].to_pydatetime(), right['time'].to_pydatetime())
            future = self._executor.submit(self.mt5_client.call, read_range)
            self._inflight_future = future
            try:
                rates = future.result(timeout=max(0.001, deadline - time.monotonic()))
            except FutureTimeoutError as exc:
                raise TimeoutError('MT5 history gap verification timed out') from exc
            finally:
                if future.done():
                    self._inflight_future = None
            calls += 1
            if rates is None:
                raise ValueError('MT5 gap verification returned None')
            raw = pd.DataFrame(rates)
            verified = self._validate_bars(raw, timeframe, now)
            if len(verified) != len(raw) or verified.empty or verified.iloc[0]['time'] != left['time'] or verified.iloc[-1]['time'] != right['time']:
                raise ValueError('MT5 gap verification missing closed boundaries')
            # Boundary timestamps must match. Valid broker OHLC revisions are
            # authoritative and replace the older positional/cache snapshot.
            verified['source_symbol'] = identity[0]
            additions.append(verified)
            # Stage actual authoritative bars, never just a filled-hole
            # certificate. This lets the next bounded cycle apply them while
            # leaving the published CSV untouched until all gaps are checked.
            if len(verified) > 2 or any(
                    actual[c] != expected[c]
                    for actual, expected in ((verified.iloc[0], left), (verified.iloc[-1], right))
                    for c in ('open', 'high', 'low', 'close')):
                max_rows = self._retention_count(timeframe) * 32
                if sum(len(rows) for rows in staged.values()) + len(verified) > max_rows:
                    raise ValueError('history gap staging row budget exhausted')
                staged[signature] = verified
                self._staged_gaps[key] = (identity, staged, staged_at)
            # Persist progress between bounded refreshes without publishing an
            # unverified CSV. A failed range never receives a certificate.
            if len(verified) == 2 and all(
                    verified.iloc[i][c] == frame.iloc[index - 1 + i][c]
                    for i in range(2) for c in ('open', 'high', 'low', 'close')):
                remembered.add(signature)
            for i in range(1, len(verified)):
                a, b = verified.iloc[i - 1], verified.iloc[i]
                if b['time'] - a['time'] > duration:
                    remembered.add(tuple((row['time'], *(row[c] for c in ('open', 'high', 'low', 'close')))
                                         for row in (a, b)))
            self._verified_gaps[key] = (identity, remembered, verified_at)
            # Remember each actual remaining broker closure, not a filled hole.
            for i in range(1, len(verified)):
                a, b = verified.iloc[i - 1], verified.iloc[i]
                if b['time'] - a['time'] > duration:
                    active.add(tuple((row['time'], *(row[c] for c in ('open', 'high', 'low', 'close')))
                                     for row in (a, b)))
        self._recheck_gaps[key] = (identity, deferred)
        self._verified_gaps[key] = (identity, active - deferred,
                                    verified_at if remembered else time.monotonic())
        self._calendar_gap_evidence[key] = {
            signature: remembered_metadata[signature]
            for signature in active
            if signature in remembered_metadata
        }
        if not additions:
            return frame
        return self._merge_bars(frame, pd.concat(additions, ignore_index=True), timeframe, now)

    @classmethod
    def _gap_positions(cls, frame, timeframe):
        """Row positions ``i`` where bar ``i`` starts later than one bar after ``i - 1``.

        ``frame`` must be sorted by ``time``. The result is the same set of
        discontinuities a row-by-row comparison finds.
        """
        if frame is None or len(frame) < 2 or 'time' not in frame:
            return []
        times = frame['time']
        if not pd.api.types.is_datetime64_any_dtype(times):
            times = pd.to_datetime(times, utc=True)
        deltas = times.diff().to_numpy()
        duration = cls.SUPPORTED_TIMEFRAMES[timeframe].to_timedelta64()
        return [int(i) for i in np.flatnonzero(deltas > duration)]

    @classmethod
    def _gap_metadata(cls, frame, timeframe, calendar_evidence=None):
        """Serialize observed discontinuities for the public metadata contract."""
        if frame is None or frame.empty or 'time' not in frame:
            return []
        gaps = []
        evidence_by_bounds = {}
        for item in (calendar_evidence or ()):
            if not isinstance(item, dict):
                continue
            try:
                bounds = (normalize_utc(item.get('start'), 'gap start'),
                          normalize_utc(item.get('end'), 'gap end'))
            except (TypeError, ValueError):
                continue
            evidence_by_bounds[bounds] = item
        ordered = frame.sort_values('time').reset_index(drop=True)
        for index in cls._gap_positions(ordered, timeframe):
            left, right = ordered.iloc[index - 1], ordered.iloc[index]
            start = pd.Timestamp(left['time']).isoformat().replace('+00:00', 'Z')
            end = pd.Timestamp(right['time']).isoformat().replace('+00:00', 'Z')
            evidence = evidence_by_bounds.get((
                normalize_utc(start, 'gap start'), normalize_utc(end, 'gap end')
            ))
            classification = 'unknown'
            session_close = session_reopen = None
            if evidence is not None:
                if evidence.get('state') == 'closed':
                    classification = 'expected_session_break'
                    session_close = evidence.get('effective_from')
                    session_reopen = evidence.get('effective_until')
                elif evidence.get('state') == 'open':
                    classification = 'cache_backfill_gap'
            gaps.append({
                'start': start,
                'end': end,
                'session_close': session_close,
                'session_reopen': session_reopen,
                'classification': classification,
            })
        return gaps

    def _report_new_gaps(self, symbol, timeframe, gaps):
        """Alert once per new gap that is not an expected session break.

        Issue 199: a gap is an annotation and an alert. It never changes
        readiness or stops collection. Each gap is reported once per worker
        process: one metric increment and one warning log line. Gaps that
        leave the series (retention, backfill) are forgotten, so the set
        stays bounded. Any failure here is swallowed: monitoring must not
        break the collection cycle.
        """
        try:
            current = {}
            for gap in gaps or ():
                if not isinstance(gap, dict):
                    continue
                current[(gap.get('start'), gap.get('end'))] = gap
            seen = self._reported_gaps.get((symbol, timeframe), set())
            for key, gap in current.items():
                classification = gap.get('classification')
                if key in seen or classification == 'expected_session_break':
                    continue
                seen.add(key)
                try:
                    self.metrics.history_gap_alerts_total.labels(
                        symbol=symbol, timeframe=timeframe,
                        classification=str(classification),
                    ).inc()
                except Exception:
                    pass
                print(
                    f'[{datetime.now()}] WARNING history gap symbol={symbol} '
                    f'timeframe={timeframe} classification={classification} '
                    f'start={key[0]} end={key[1]}'
                )
            self._reported_gaps[(symbol, timeframe)] = seen & set(current)
        except Exception as exc:
            print(f'[{datetime.now()}] Gap monitoring failed for {symbol} {timeframe}: {exc}')

    @classmethod
    def _validate_bars(cls, frame, timeframe, now):
        if frame.empty:
            return frame
        required = ['time', 'open', 'high', 'low', 'close', 'tick_volume']
        if any(c not in frame for c in required):
            raise ValueError('invalid MT5 history columns')
        normalized = cls._keep_closed_bars(frame, timeframe, now)
        # Forming bars are permitted; invalid timestamps and duplicate source
        # rows are not silently repaired by merge/deduplication.
        parsed = pd.to_datetime(pd.to_numeric(frame['time'], errors='coerce'), unit='s', utc=True, errors='coerce')
        if parsed.isna().any() or parsed.duplicated().any():
            raise ValueError('invalid or duplicate MT5 history timestamps')
        seconds = int(cls.SUPPORTED_TIMEFRAMES[timeframe].total_seconds())
        if timeframe != 'D1' and (pd.to_numeric(frame['time'], errors='coerce') % seconds != 0).any():
            raise ValueError('MT5 history timestamps are off grid')
        values = frame[required[1:]].apply(pd.to_numeric, errors='coerce')
        import numpy as np
        if not np.isfinite(values.to_numpy()).all() or (values['tick_volume'] < 0).any():
            raise ValueError('invalid MT5 history values')
        if ((values['high'] < values[['open', 'close', 'low']].max(axis=1)) |
                (values['low'] > values[['open', 'close', 'high']].min(axis=1))).any():
            raise ValueError('invalid MT5 history OHLC')
        return normalized.sort_values('time').reset_index(drop=True)

    @classmethod
    def _keep_closed_bars(cls, dataframe, timeframe, now=None):
        if timeframe not in cls.SUPPORTED_TIMEFRAMES:
            raise ValueError(f'Unsupported timeframe: {timeframe}')
        if dataframe.empty:
            return dataframe.copy()

        result = dataframe.copy()
        numeric_times = (pd.Series(float('nan'), index=result.index)
                         if pd.api.types.is_datetime64_any_dtype(result['time'])
                         else pd.to_numeric(result['time'], errors='coerce'))
        parsed_times = pd.to_datetime(result['time'], utc=True, errors='coerce')
        numeric_mask = numeric_times.notna()
        if numeric_mask.any():
            parsed_times.loc[numeric_mask] = pd.to_datetime(
                numeric_times.loc[numeric_mask], unit='s', utc=True, errors='coerce'
            )
        result['time'] = parsed_times
        result = result.dropna(subset=['time'])

        current_time = pd.Timestamp(now or datetime.now(timezone.utc))
        if current_time.tzinfo is None:
            current_time = current_time.tz_localize('UTC')
        else:
            current_time = current_time.tz_convert('UTC')
        duration = cls.SUPPORTED_TIMEFRAMES[timeframe]
        return result[result['time'] + duration <= current_time]

    @classmethod
    def _merge_bars(cls, old_df, new_df, timeframe, now=None):
        frames = [frame for frame in (old_df, new_df) if frame is not None]
        if not frames:
            return pd.DataFrame()
        merged = pd.concat(frames, ignore_index=True)
        merged = cls._keep_closed_bars(merged, timeframe, now=now)
        return (
            merged.drop_duplicates(subset=['time'], keep='last')
            .sort_values('time')
            .reset_index(drop=True)
        )

    @staticmethod
    def _atomic_write_csv(dataframe, filepath):
        directory = os.path.dirname(filepath) or '.'
        os.makedirs(directory, exist_ok=True)
        temp_path = None
        try:
            with tempfile.NamedTemporaryFile(
                mode='w',
                encoding='utf-8',
                newline='',
                prefix=f'.{os.path.basename(filepath)}.',
                suffix='.tmp',
                dir=directory,
                delete=False,
            ) as temp_file:
                temp_path = temp_file.name
                dataframe.to_csv(temp_file, index=False)
                temp_file.flush()
                os.fsync(temp_file.fileno())
            os.replace(temp_path, filepath)
            temp_path = None
        finally:
            if temp_path and os.path.exists(temp_path):
                os.unlink(temp_path)

    @staticmethod
    def _frame_fingerprint(dataframe):
        """Digest of everything ``to_csv`` writes: columns, dtypes, values."""
        digest = hashlib.sha256()
        digest.update(repr((list(dataframe.columns),
                            [str(dtype) for dtype in dataframe.dtypes])).encode())
        digest.update(pd.util.hash_pandas_object(dataframe, index=True).to_numpy().tobytes())
        return digest.hexdigest()

    @staticmethod
    def _file_stamp(filepath):
        try:
            stat = os.stat(filepath)
        except OSError:
            return None
        return (stat.st_ino, stat.st_size, stat.st_mtime_ns)

    def _write_csv_if_changed(self, dataframe, filepath):
        """Write the CSV unless this worker already wrote these exact bytes.

        Issue 211: ``to_csv`` of the full cache is most of a tail cycle. The
        same frame (columns, dtypes, values) gives the same bytes, so the
        write is skipped only when the fingerprint matches the last write and
        the file still has the stat that write left. Returns True if written.
        """
        fingerprint = self._frame_fingerprint(dataframe)
        last = self._csv_written.get(filepath)
        if last is not None and last == (fingerprint, self._file_stamp(filepath)):
            return False
        self._csv_written.pop(filepath, None)
        self._atomic_write_csv(dataframe, filepath)
        stamp = self._file_stamp(filepath)
        if stamp is not None:
            self._csv_written[filepath] = (fingerprint, stamp)
        return True

    @staticmethod
    def _ready_path(filepath):
        return f'{filepath}.ready'

    @classmethod
    def _invalidate_cache(cls, filepath):
        ready_path = cls._ready_path(filepath)
        if os.path.exists(ready_path):
            os.unlink(ready_path)
        manifest_path = f'{ready_path}.meta'
        if os.path.exists(manifest_path):
            os.unlink(manifest_path)

    def _cache_matches_provider(self, filepath):
        """Only reuse routed cache bytes published for this exact selection."""
        snapshot = getattr(self.mt5_client, 'mapping_snapshot', None)
        if snapshot is None:
            return False
        try:
            with open(f'{self._ready_path(filepath)}.meta', encoding='utf-8') as source:
                manifest = json.load(source)
        except (OSError, TypeError, ValueError, json.JSONDecodeError):
            return False
        expected = {
            'provider': snapshot.provider,
            'config_revision': snapshot.config_revision,
            'mapping_digest': snapshot.mapping_digest,
            'catalog_digest': snapshot.catalog_digest,
            'session_fingerprint': snapshot.session_fingerprint,
        }
        return all(manifest.get(key) == value for key, value in expected.items())

    def _publish_cache(self, filepath, broker_symbol):
        cls = type(self)
        directory = os.path.dirname(filepath) or '.'
        temp_path = None
        manifest_temp = None
        try:
            with tempfile.NamedTemporaryFile(
                mode='w',
                encoding='utf-8',
                prefix=f'.{os.path.basename(filepath)}.ready.',
                suffix='.tmp',
                dir=directory,
                delete=False,
            ) as temp_file:
                temp_path = temp_file.name
                temp_file.write(broker_symbol)
                temp_file.flush()
                os.fsync(temp_file.fileno())
            os.replace(temp_path, cls._ready_path(filepath))
            temp_path = None
            # Keep the legacy source marker stable for existing readers while
            # publishing provenance/version in an atomic sidecar manifest.
            manifest = {
                'schema_version': 1,
                'provenance_id': self.provenance_id,
                'session_epoch': self.provenance_id,
                'publication_version': self.publication_version + 1,
                'source_symbol': broker_symbol,
                'published_at': datetime.now(timezone.utc).isoformat(),
            }
            identity = self._session_identity()
            if identity is not None:
                manifest.update(identity)
            manifest_path = f'{cls._ready_path(filepath)}.meta'
            # Remove a prior manifest before publishing the new one.  If the
            # second atomic replace fails, readers see an unqualified marker
            # and fail closed instead of pairing new CSV bytes with old
            # session provenance.
            try:
                os.unlink(manifest_path)
            except FileNotFoundError:
                pass
            with tempfile.NamedTemporaryFile(mode='w', encoding='utf-8',
                                             prefix=f'.{os.path.basename(manifest_path)}.',
                                             suffix='.tmp', dir=directory, delete=False) as manifest_file:
                manifest_temp = manifest_file.name
                json.dump(manifest, manifest_file, separators=(',', ':'), sort_keys=True)
                manifest_file.flush()
                os.fsync(manifest_file.fileno())
            os.replace(manifest_temp, manifest_path)
            manifest_temp = None
        finally:
            if temp_path and os.path.exists(temp_path):
                os.unlink(temp_path)
            if manifest_temp and os.path.exists(manifest_temp):
                os.unlink(manifest_temp)

    def fetch_incremental(self, now=None):
        self._cycle_published = False
        self._publish_status('syncing')
        if self._history_call_running():
            # A timed-out call can still own MT5Client's lock. Do not block on
            # even its mt5 property/ensure_connected while that call runs.
            for sym_conf in self.symbols:
                self._mark_pending_history_call(sym_conf)
            self._publish_status('degraded')
            return
        was_connected = self.mt5_client.mt5 is not None
        if not self.mt5_client.ensure_connected():
            print(f'[{datetime.now()}] MT5 connection failed')
            for sym_conf in self.symbols:
                for timeframe in sym_conf['timeframes']:
                    normalized = str(timeframe).upper()
                    if normalized in self.minimum_bars:
                        self._invalidate_cache(os.path.join(
                            self.data_path, f"{sym_conf['name']}_{normalized}.csv"
                        ))
                        self._set_status(
                            sym_conf['name'], normalized, 'error',
                            detail='MT5 connection failed',
                        )
            self._publish_status('degraded', detail='MT5 connection failed')
            return

        # Lazy init resolver (第一次成功連線後執行一次)
        if not self._resolver_initialized or not was_connected:
            symbols_list = [s['name'] for s in self.symbols]
            self.mt5_client.init_resolver(symbols_list)
            self._resolver_initialized = True

        for sym_conf in self.symbols:
            symbol = sym_conf['name']
            if self._history_call_running():
                self._mark_pending_history_call(sym_conf)
                continue
            if not self.mt5_client.is_resolved(symbol):
                for timeframe in sym_conf['timeframes']:
                    normalized = str(timeframe).upper()
                    if normalized in self.minimum_bars:
                        filepath = os.path.join(
                            self.data_path, f'{symbol}_{normalized}.csv'
                        )
                        self._invalidate_cache(filepath)
                        self._set_status(
                            symbol,
                            normalized,
                            'error',
                            detail='broker symbol unresolved',
                        )
                continue
            for tf_str in sym_conf['timeframes']:
                tf_str = str(tf_str).upper()
                if self._history_call_running():
                    if tf_str in self.minimum_bars:
                        self._set_status(
                            symbol, tf_str, 'error',
                            detail='previous timed-out MT5 history call is still running',
                        )
                    continue
                tf = self._get_timeframe_attr(tf_str)
                if tf is None:
                    print(f'[{datetime.now()}] Unknown timeframe: {tf_str}')
                    continue

                fetch_count = self._fetch_count(tf_str)

                writer_lock = None
                filepath = None
                try:
                    filepath = os.path.join(self.data_path, f'{symbol}_{tf_str}.csv')
                    writer_lock = open(f'{filepath}.writer.lock', 'a')
                    fcntl.flock(writer_lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    old_df = pd.read_csv(filepath) if os.path.exists(filepath) else None
                    cached_source = None
                    if old_df is not None and getattr(self.mt5_client, '_symbol_routing', None) is not None:
                        if not self._cache_matches_provider(filepath):
                            self._invalidate_cache(filepath)
                            old_df = None
                    elif old_df is not None:
                        try:
                            with open(f'{self._ready_path(filepath)}.meta', encoding='utf-8') as source:
                                prior_manifest = json.load(source)
                        except (OSError, TypeError, ValueError, json.JSONDecodeError):
                            prior_manifest = {}
                        if any(key in prior_manifest for key in (
                                'provider', 'config_revision', 'mapping_digest')):
                            self._invalidate_cache(filepath)
                            old_df = None
                    if old_df is not None:
                        source_values = (
                            old_df['source_symbol']
                            if 'source_symbol' in old_df
                            else pd.Series(dtype=object)
                        )
                        source_symbols = set(source_values.dropna().astype(str))
                        if not source_values.isna().any() and len(source_symbols) == 1:
                            cached_source = next(iter(source_symbols))
                    rates = None
                    tail_count = self._tail_fetch_count(
                        symbol, tf_str, old_df, cached_source, filepath, now
                    )
                    if tail_count is not None:
                        print(
                            f'[{datetime.now()}] Fetching {symbol} {tf_str} '
                            f'(tail {tail_count} bars)...'
                        )
                        rates, source_exhausted, source_identity = self._fetch_pages(
                            symbol, tf, tail_count, filepath, cached_source
                        )
                        if not self._tail_overlaps_cache(
                                rates, old_df, source_exhausted, source_identity,
                                cached_source):
                            # Fall back to the full depth; never stitch a
                            # cache to a read that does not reach it.
                            rates = None
                    if rates is None:
                        print(
                            f'[{datetime.now()}] Fetching {symbol} {tf_str} '
                            f'(latest {fetch_count} bars)...'
                        )
                        self._last_full_fetch.pop((symbol, tf_str), None)
                        rates, source_exhausted, source_identity = self._fetch_pages(
                            symbol, tf, fetch_count, filepath, cached_source
                        )
                        full_fetch_at = time.monotonic()
                    else:
                        full_fetch_at = None
                    broker_symbol, generation = source_identity
                    if rates.empty:
                        raise ValueError('MT5 returned no history bars')
                    self._validate_bars(rates, tf_str, now)
                    if self._session_generation() != generation:
                        raise AccountSessionTransition(
                            'MT5 account session changed before history publication'
                        )
                    if cached_source != broker_symbol:
                        old_df = None
                    new_df = rates if not rates.empty else None
                    if new_df is not None:
                        new_df = new_df.copy()
                        new_df['source_symbol'] = broker_symbol
                    final_df = self._merge_bars(old_df, new_df, tf_str, now=now)
                    final_df = final_df.tail(
                        self._retention_count(tf_str)
                    ).reset_index(drop=True)
                    self._update_retro_window(broker_symbol, tf_str, final_df)
                    final_df = self._verify_gaps(symbol, tf, tf_str, final_df, source_identity, now)
                    final_df = final_df.tail(self._retention_count(tf_str)).reset_index(drop=True)
                    if self._session_generation() != generation:
                        raise AccountSessionTransition('MT5 account session changed before history publication')
                    minimum = self.minimum_bars[tf_str]
                    source_closed = self._keep_closed_bars(rates, tf_str, now=now)
                    source_sufficient = not source_exhausted or len(source_closed) >= minimum
                    status = ('ready' if len(final_df) >= minimum and source_sufficient
                              else 'insufficient')
                    if not final_df.empty:
                        self._write_csv_if_changed(final_df, filepath)
                        if self._session_generation() != generation:
                            raise AccountSessionTransition(
                                'MT5 account session changed before history publication'
                            )
                        if status == 'ready':
                            self._publish_cache(filepath, broker_symbol)
                            self.publication_version += 1
                            self.last_successful_publish = datetime.now(timezone.utc).isoformat()
                            self._cycle_published = True
                            details_version = self.publication_version
                        else:
                            self._invalidate_cache(filepath)
                            details_version = None
                    else:
                        self._invalidate_cache(filepath)
                        details_version = None
                    details = {
                        'bars': len(final_df),
                        'source_exhausted': source_exhausted,
                        'source_symbol': broker_symbol,
                        'gaps': self._gap_metadata(
                            final_df, tf_str,
                            self._calendar_gap_evidence.get((symbol, tf_str), {}).values(),
                        ),
                    }
                    if not final_df.empty:
                        details.update({
                            'effective_from': pd.Timestamp(final_df.iloc[0]['time']).isoformat(),
                            'effective_until': pd.Timestamp(final_df.iloc[-1]['time']).isoformat(),
                        })
                    if self.calendar_adapter is not None:
                        calendar_evidence = list(
                            self._calendar_gap_evidence.get((symbol, tf_str), {}).values()
                        )
                        details['calendar_gaps'] = calendar_evidence
                        if calendar_evidence:
                            # Only known revisions name the schedule. An
                            # ``unknown`` gap answer carries no revision; the
                            # gap itself stays ``unknown`` and still bounds the
                            # verified range (issue 189), so nothing is lost.
                            revisions = sorted({
                                str(item.get('revision')) for item in calendar_evidence
                                if item.get('revision') and item.get('revision') != 'unknown'
                            })
                            details['calendar_revision'] = ','.join(revisions) or 'unknown'
                            # Issue 183: gap evidence describes past gaps. It
                            # must not set the current session state, and the
                            # gap windows must not replace the published bar
                            # span (effective_from/until stay first/last bar).
                        # Issue 183 (extends 179): session_state is the session
                        # state now, from the quote schedule, for every series.
                        # Any failure or unknown schedule leaves it ``unknown``.
                        current = getattr(self.calendar_adapter, 'current_session', None)
                        try:
                            observation = current(symbol) if callable(current) else None
                        except Exception:
                            observation = None
                        if isinstance(observation, CalendarObservation) and observation.state != 'unknown':
                            details['session_state'] = observation.state
                            if details.get('calendar_revision', 'unknown') == 'unknown':
                                # A series with no known gap revision (gap-free,
                                # or only ``unknown`` gaps) names the schedule
                                # in use now.
                                details['calendar_revision'] = observation.revision
                            details['calendar_session'] = {
                                'state': observation.state,
                                'reason': observation.reason,
                                'source': observation.source,
                                'revision': observation.revision,
                                'observed_at': observation.effective_from.isoformat().replace('+00:00', 'Z'),
                            }
                    if details_version is not None:
                        details.update({
                            'provenance_id': self.provenance_id,
                            'publication_version': details_version,
                            'last_successful_publish': self.last_successful_publish,
                        })
                    if generation is not None:
                        details['session_generation'] = generation
                    if rates.empty:
                        details['detail'] = 'MT5 returned no history bars'
                    self._set_status(symbol, tf_str, status, **details)
                    self._report_new_gaps(symbol, tf_str, details.get('gaps'))
                    if full_fetch_at is not None and status == 'ready':
                        self._last_full_fetch[(symbol, tf_str)] = full_fetch_at
                    print(
                        f'[{datetime.now()}] Saved {len(final_df)} closed bars '
                        f'for {symbol} {tf_str} ({status}, minimum={minimum})'
                    )
                except Exception as e:
                    self._last_full_fetch.pop((symbol, tf_str), None)
                    if filepath is not None and not isinstance(e, BlockingIOError):
                        self._invalidate_cache(filepath)
                    self._set_status(
                        symbol, tf_str, 'error', detail=str(e)
                    )
                    print(f'[{datetime.now()}] Error fetching {symbol} {tf_str}: {e}')
                finally:
                    if writer_lock is not None:
                        writer_lock.close()

        states = [item['state'] for item in self.sync_status.values()]
        state = 'healthy' if states and all(item == 'ready' for item in states) else 'degraded'
        # A completed scan is independent of cache readiness: a degraded cycle
        # still records that the worker successfully finished its scan pass.
        self.last_successful_scan = datetime.now(timezone.utc).isoformat()
        self._publish_status(state)

    def run(self):
        print(f'[HistoryService] Started.')
        self._publish_status('starting')
        while True:
            try:
                self.fetch_incremental()
            except Exception as e:
                print(f'[{datetime.now()}] HistoryService error: {e}')
                self.mt5_client.reset()
                self._publish_status('unhealthy', detail=str(e))
            time.sleep(self.interval)

    def close(self):
        """Release resources owned by the History Worker process."""
        if self._closed:
            return
        self._closed = True
        try:
            self._executor.shutdown(wait=False, cancel_futures=True)
        finally:
            self.mt5_client.shutdown()


def _handle_shutdown_signal(signum, _frame):
    """Unwind the worker so its process-owned resources reach ``finally``."""
    raise SystemExit(128 + signum)


def main():
    """Run the process-owned history worker until it receives a stop signal."""
    service = HistoryService()
    signal.signal(signal.SIGTERM, _handle_shutdown_signal)
    signal.signal(signal.SIGINT, _handle_shutdown_signal)
    try:
        service.run()
    finally:
        service.close()


if __name__ == '__main__':
    main()
