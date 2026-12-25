import os
import hashlib
import json
import fcntl
import threading

import pandas as pd


class HistoryStorageError(Exception):
    """Base error for completed history storage reads."""


class HistoryNotFoundError(HistoryStorageError):
    pass


class HistoryNotReadyError(HistoryStorageError):
    pass


class HistoryReadError(HistoryStorageError):
    pass


def history_storage_id(data_path):
    """Compare effective storage roots without publishing filesystem paths."""
    return hashlib.sha256(os.path.realpath(data_path).encode()).hexdigest()


class HistoryRepository:
    """Read-only access to atomically published history CSV files."""

    def __init__(self, data_path='/app/service/data/history', publication_status=None,
                 expected_provider_selection=None, expected_provider_evidence=None):
        self.data_path = data_path
        self.publication_status = publication_status
        self.expected_provider_selection = expected_provider_selection
        self.expected_provider_evidence = expected_provider_evidence
        # Parsed CSV per file, keyed on the file identity and the published
        # marker and manifest.  The worker replaces files atomically, so a
        # new publication always gets a new inode.  The frames are shared:
        # callers must treat them as read-only.
        self._frames = {}
        self._frames_lock = threading.Lock()

    def read(self, symbol, timeframe):
        filepath = os.path.join(self.data_path, f'{symbol}_{timeframe}.csv')
        lock = None
        if self.expected_provider_selection is not None:
            if not os.path.isfile(filepath):
                raise HistoryNotFoundError
            try:
                lock = open(f'{filepath}.writer.lock', 'a')
                fcntl.flock(lock, fcntl.LOCK_SH | fcntl.LOCK_NB)
            except OSError as exc:
                if lock is not None:
                    lock.close()
                raise HistoryNotReadyError from exc
        try:
            return self._read_unlocked(symbol, timeframe)
        finally:
            if lock is not None:
                fcntl.flock(lock, fcntl.LOCK_UN)
                lock.close()

    def _read_unlocked(self, symbol, timeframe):
        filepath = os.path.join(self.data_path, f'{symbol}_{timeframe}.csv')
        if self.publication_status is not None:
            status = self.publication_status()
            if self.expected_provider_selection is None and 'provider' in status:
                raise HistoryNotReadyError
            if not status.get('fresh') or status.get('storage_id') != history_storage_id(self.data_path):
                raise HistoryNotReadyError
            if self.expected_provider_selection is not None:
                required = ('provider', 'config_revision', 'session_fingerprint')
                if (any(not isinstance(status.get(key), str) or not status[key].strip()
                        for key in required)
                        or any(status.get(key) != self.expected_provider_selection.get(key)
                               for key in required)):
                    raise HistoryNotReadyError
                if any(not isinstance(status.get(key), str) or not status[key].strip()
                       for key in ('mapping_digest', 'catalog_digest')):
                    raise HistoryNotReadyError
                if self.expected_provider_evidence is not None:
                    expected = self.expected_provider_evidence()
                    if not isinstance(expected, dict) or any(
                            status.get(key) != expected.get(key) for key in (
                                'provider', 'config_revision', 'mapping_digest',
                                'catalog_digest', 'session_fingerprint')):
                        raise HistoryNotReadyError
            # New workers publish a process-scoped provenance id and expose
            # cache readiness separately from their heartbeat.  If that
            # manifest is present, reject a stale .ready marker left by a
            # previous process or a cache that was not published this cycle.
            readiness = status.get('cache_readiness', status.get('sync'))
            if self.expected_provider_selection is not None and not isinstance(readiness, dict):
                raise HistoryNotReadyError
            if isinstance(readiness, dict):
                cache = readiness.get(f'{symbol}:{timeframe}')
                if not isinstance(cache, dict) or cache.get('state') != 'ready':
                    raise HistoryNotReadyError
                if self.expected_provider_selection is not None and any(
                        cache.get(key) != status.get(key) for key in (
                            'provider', 'config_revision', 'mapping_digest',
                            'catalog_digest', 'session_fingerprint')):
                    raise HistoryNotReadyError
                publisher = status.get('provenance_id')
                if publisher is not None and cache.get('provenance_id') != publisher:
                    raise HistoryNotReadyError
        if not os.path.exists(filepath):
            raise HistoryNotFoundError
        try:
            with open(f'{filepath}.ready', encoding='utf-8') as ready_file:
                published_source = ready_file.read().strip()
        except OSError as exc:
            raise HistoryNotReadyError from exc
        if not published_source:
            raise HistoryNotReadyError
        manifest_path = f'{filepath}.ready.meta'
        try:
            with open(manifest_path, encoding='utf-8') as manifest_file:
                manifest = json.load(manifest_file)
        except (OSError, TypeError, ValueError, json.JSONDecodeError):
            # Legacy markers remain readable when no publication contract was
            # supplied by the worker, but a provenance-aware status must fail
            # closed when its manifest is missing or malformed.
            if self.expected_provider_selection is not None:
                raise HistoryNotReadyError
            if self.publication_status is not None:
                status = self.publication_status()
                if status.get('provenance_id') is not None:
                    raise HistoryNotReadyError
            manifest = None
        if manifest is not None and not isinstance(manifest, dict):
            raise HistoryNotReadyError
        if self.expected_provider_selection is not None and manifest is None:
            raise HistoryNotReadyError
        if manifest is not None and self.publication_status is not None:
            status = self.publication_status()
            if (self.expected_provider_selection is None
                    and any(key in manifest for key in (
                        'provider', 'config_revision', 'mapping_digest'))
                    and not any(key in status for key in (
                        'provider', 'config_revision', 'mapping_digest'))):
                raise HistoryNotReadyError
            if self.expected_provider_selection is not None and (
                    not status.get('fresh')
                    or status.get('storage_id') != history_storage_id(self.data_path)):
                raise HistoryNotReadyError
            if self.expected_provider_selection is not None and any(
                    status.get(key) != self.expected_provider_selection.get(key)
                    for key in ('provider', 'config_revision', 'session_fingerprint')):
                raise HistoryNotReadyError
            if self.expected_provider_selection is not None and self.expected_provider_evidence is not None:
                expected = self.expected_provider_evidence()
                if not isinstance(expected, dict) or any(
                        status.get(key) != expected.get(key) for key in (
                            'provider', 'config_revision', 'mapping_digest',
                            'catalog_digest', 'session_fingerprint')):
                    raise HistoryNotReadyError
            if status.get('provenance_id') is not None and manifest.get('provenance_id') != status.get('provenance_id'):
                raise HistoryNotReadyError
            if status.get('session_epoch') is not None and manifest.get('session_epoch') != status.get('session_epoch'):
                raise HistoryNotReadyError
            if status.get('session_fingerprint') is not None and manifest.get('session_fingerprint') != status.get('session_fingerprint'):
                raise HistoryNotReadyError
            if status.get('session_generation') is not None and manifest.get('session_generation') != status.get('session_generation'):
                raise HistoryNotReadyError
            if self.expected_provider_selection is not None:
                if not isinstance(manifest.get('provenance_id'), str) or not manifest.get('provenance_id'):
                    raise HistoryNotReadyError
                if any(manifest.get(key) != status.get(key) for key in (
                        'provider', 'config_revision', 'mapping_digest', 'catalog_digest',
                        'session_fingerprint')):
                    raise HistoryNotReadyError
            readiness = status.get('cache_readiness', status.get('sync', {}))
            cache = readiness.get(f'{symbol}:{timeframe}') if isinstance(readiness, dict) else None
            if isinstance(cache, dict) and cache.get('publication_version') is not None:
                if manifest.get('publication_version') != cache.get('publication_version'):
                    raise HistoryNotReadyError

        try:
            dataframe = self._read_csv_cached(filepath, published_source, manifest)
        except Exception as exc:
            raise HistoryReadError from exc
        return dataframe, published_source

    def _read_csv_cached(self, filepath, published_source, manifest):
        with open(filepath, 'rb') as handle:
            stat = os.fstat(handle.fileno())
            key = (stat.st_dev, stat.st_ino, stat.st_size, stat.st_mtime_ns,
                   published_source,
                   None if manifest is None else json.dumps(manifest, sort_keys=True))
            with self._frames_lock:
                cached = self._frames.get(filepath)
            if cached is not None and cached[0] == key:
                return cached[1]
            dataframe = pd.read_csv(handle)
        with self._frames_lock:
            self._frames[filepath] = (key, dataframe)
        return dataframe
