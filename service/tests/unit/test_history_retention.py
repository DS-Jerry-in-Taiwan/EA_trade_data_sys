"""Issue 188: 90-day retention, deep backfill, tail reads and fail-closed gaps."""
import json
from datetime import datetime, timedelta, timezone
from pathlib import Path

import numpy as np
import pandas as pd
import pytest
import yaml

from service.config import load_settings
from service.history.worker import HistoryService
from service.infrastructure.mt5.calendar import UnconfiguredCalendar
from service.infrastructure.mt5.calendar_composer import CalendarEvidenceComposer
from service.infrastructure.mt5.mt5_session_calendar import MT5SessionCalendarAdapter
from service.infrastructure.mt5.quote_session_calendar import (
    QuoteScheduleSessionProvider,
    QuoteScheduleWindowStore,
)

REPO_SETTINGS = Path(__file__).resolve().parents[2] / 'config' / 'settings.yaml'
NOW = datetime(2026, 12, 14, 12, 0, 30, tzinfo=timezone.utc)
STEP = {'M5': 300, 'M15': 900, 'H1': 3600, 'D1': 86400}
DTYPE = [('time', 'i8'), ('open', 'f8'), ('high', 'f8'), ('low', 'f8'),
         ('close', 'f8'), ('tick_volume', 'i8')]


def _rates(times):
    out = np.zeros(len(times), dtype=DTYPE)
    out['time'] = times
    out['open'] = out['close'] = 100.0
    out['high'], out['low'] = 101.0, 99.0
    out['tick_volume'] = 10
    return out


def _series(timeframe, count, end=NOW, closed=None):
    """``count`` bars ending at the last closed bar before ``end``, oldest first."""
    step = STEP[timeframe]
    last = int(end.timestamp()) // step * step - step
    times = []
    t = last
    while len(times) < count:
        if closed is None or not closed(t):
            times.append(t)
        t -= step
    return _rates(np.array(times[::-1], dtype='i8'))


class PositionalMT5:
    """``copy_rates_from_pos`` like MT5: position 0 is the newest bar."""
    TIMEFRAME_M5, TIMEFRAME_M15, TIMEFRAME_H1, TIMEFRAME_D1 = 5, 15, 60, 1440

    def __init__(self, rates):
        self.rates = rates
        self.requests = []
        self.range_requests = []

    def copy_rates_from_pos(self, symbol, timeframe, pos, count):
        self.requests.append((pos, count))
        end = len(self.rates) - pos
        return self.rates[max(0, end - count):max(0, end)]

    def copy_rates_range(self, symbol, timeframe, start, end):
        self.range_requests.append((start, end))
        sel = (self.rates['time'] >= start.timestamp()) & (self.rates['time'] <= end.timestamp())
        return self.rates[sel]


class Client:
    def __init__(self, rates):
        self.mt5 = PositionalMT5(rates)

    def ensure_connected(self):
        return True

    def init_resolver(self, symbols):
        pass

    def resolve(self, symbol):
        return 'BTCUSDm'

    def is_resolved(self, symbol):
        return True

    def call(self, operation):
        return operation(self.mt5)


def _service(tmp_path, client, timeframe='M5', minimum=600, **overrides):
    history = {
        'symbols': [{'name': 'BTC', 'timeframes': [timeframe]}],
        'data_path': str(tmp_path / 'history'),
        'status_path': str(tmp_path / 'status.json'),
        'minimum_bars': {timeframe: minimum},
        'fetch_page_size': 250,
    }
    history.update(overrides)
    config = tmp_path / 'settings.yaml'
    config.write_text(yaml.safe_dump({'history_service': history}), encoding='utf-8')
    return HistoryService(config_path=config, mt5_client=client)


def test_repository_minimums_cover_90_days_of_a_7_day_market():
    """minimum_bars x bar length >= 90 calendar days for M5, M15 and H1."""
    cfg = load_settings(REPO_SETTINGS).history_service
    for timeframe in ('M5', 'M15', 'H1'):
        span = pd.Timedelta(seconds=STEP[timeframe]) * cfg.minimum_bars[timeframe]
        assert span >= pd.Timedelta(days=90), timeframe
        # Margin above 90 days, and below the terminal MaxBars (100000).
        assert span >= pd.Timedelta(days=99), timeframe
        assert cfg.minimum_bars[timeframe] + cfg.fetch_margin_bars + 1 <= 100_000
    assert cfg.minimum_bars['D1'] == 200
    assert cfg.full_refresh_interval_seconds > 0
    # The full M5 depth is a few MT5 pages, not dozens.
    assert -(-cfg.minimum_bars['M5'] // cfg.fetch_page_size) <= 10


def test_repository_page_size_is_within_the_session_owner_cap():
    """The owner rejects a read above MAX_HISTORY_COUNT bars (issue 206)."""
    from service.infrastructure.mt5.session_owner import MAX_HISTORY_COUNT

    cfg = load_settings(REPO_SETTINGS).history_service
    assert 0 < cfg.fetch_page_size <= MAX_HISTORY_COUNT


def test_page_size_above_the_owner_cap_is_refused(tmp_path):
    from service.infrastructure.mt5.session_owner import MAX_HISTORY_COUNT

    with pytest.raises(ValueError, match='fetch_page_size'):
        _service(tmp_path, Client(_series('M5', 10)), minimum=5,
                 fetch_page_size=MAX_HISTORY_COUNT + 1)


def test_cold_cycle_backfills_full_depth_in_pages(tmp_path):
    client = Client(_series('M5', 2000))
    service = _service(tmp_path, client, minimum=600)

    service.fetch_incremental(now=NOW)

    status = service.get_sync_status()['BTC:M5']
    assert status['state'] == 'ready'
    assert status['bars'] == 620 >= status['minimum_bars'] == 600
    assert status['source_exhausted'] is False
    assert client.mt5.requests == [(0, 250), (250, 250), (500, 121)]
    assert (tmp_path / 'history' / 'BTC_M5.csv.ready').exists()


def test_short_source_at_new_depth_is_insufficient_and_exhausted(tmp_path):
    client = Client(_series('M5', 400))
    service = _service(tmp_path, client, minimum=600)

    service.fetch_incremental(now=NOW)

    status = service.get_sync_status()['BTC:M5']
    assert status['state'] == 'insufficient'
    assert status['bars'] == 400
    assert status['source_exhausted'] is True
    assert not (tmp_path / 'history' / 'BTC_M5.csv.ready').exists()


def test_steady_cycle_reads_only_new_bars_and_keeps_depth(tmp_path):
    client = Client(_series('M5', 2000))
    service = _service(tmp_path, client, minimum=600)
    service.fetch_incremental(now=NOW)
    # Three new closed bars arrive.
    client.mt5.rates = _series('M5', 2003, end=NOW + timedelta(minutes=15))
    client.mt5.requests.clear()

    service.fetch_incremental(now=NOW + timedelta(minutes=15))

    # The last cached bar opened at 11:55; 20.5 min later that is 5 bar
    # periods + fetch_margin_bars (20) + 1 forming bar, in one page.
    assert client.mt5.requests == [(0, 26)]
    status = service.get_sync_status()['BTC:M5']
    assert status['state'] == 'ready'
    assert status['bars'] == 620
    assert status['source_exhausted'] is False
    saved = pd.read_csv(tmp_path / 'history' / 'BTC_M5.csv')
    expected = pd.to_datetime(client.mt5.rates['time'][-620:], unit='s', utc=True)
    assert pd.to_datetime(saved['time'], utc=True).tolist() == list(expected)


def test_tail_read_that_does_not_reach_the_cache_reads_full_depth(tmp_path):
    client = Client(_series('M5', 2000))
    service = _service(tmp_path, client, minimum=600)
    service.fetch_incremental(now=NOW)
    # The source runs 3 h ahead of the worker clock: the 26-bar tail read
    # cannot reach the cached bars, so the worker must re-read the full depth.
    client.mt5.rates = _series('M5', 2000, end=NOW + timedelta(hours=3))
    client.mt5.requests.clear()

    service.fetch_incremental(now=NOW + timedelta(minutes=15))

    assert client.mt5.requests[0] == (0, 26)
    assert client.mt5.requests[1:] == [(0, 250), (250, 250), (500, 121)]


@pytest.mark.parametrize('reason', ['interval', 'not_ready', 'short_cache', 'restart'])
def test_full_depth_is_read_again_when_tail_is_not_safe(tmp_path, monkeypatch, reason):
    client = Client(_series('M5', 2000))
    service = _service(tmp_path, client, minimum=600)
    service.fetch_incremental(now=NOW)
    client.mt5.requests.clear()
    csv = tmp_path / 'history' / 'BTC_M5.csv'
    if reason == 'interval':
        service.full_refresh_interval_seconds = 0.000001
    elif reason == 'not_ready':
        (tmp_path / 'history' / 'BTC_M5.csv.ready').unlink()
    elif reason == 'short_cache':
        pd.read_csv(csv).tail(100).to_csv(csv, index=False)
    elif reason == 'restart':
        service = _service(tmp_path, client, minimum=600)

    service.fetch_incremental(now=NOW + timedelta(minutes=5))

    assert client.mt5.requests[0] == (0, 250)
    assert service.get_sync_status()['BTC:M5']['bars'] == 620


def test_failed_cycle_forces_a_full_read_next_time(tmp_path):
    client = Client(_series('M5', 2000))
    service = _service(tmp_path, client, minimum=600)
    service.fetch_incremental(now=NOW)
    good = client.mt5.rates
    client.mt5.rates = None  # MT5 returns None: the cycle fails closed.
    service.fetch_incremental(now=NOW)
    assert service.get_sync_status()['BTC:M5']['state'] == 'error'
    client.mt5.rates = good
    client.mt5.requests.clear()

    service.fetch_incremental(now=NOW)

    assert client.mt5.requests[0] == (0, 250)
    assert service.get_sync_status()['BTC:M5']['state'] == 'ready'


def _xau_closed(ts):
    """5-day market, daily break 21:00-22:00 UTC (synthetic schedule)."""
    dt = datetime.fromtimestamp(ts, timezone.utc)
    sec = dt.hour * 3600 + dt.minute * 60
    weekday = dt.weekday()
    if weekday == 5 or (weekday == 6 and sec < 79200) or (weekday == 4 and sec >= 75600):
        return True
    return 75600 <= sec < 79200


def _schedule(_symbol):
    sessions = [{'weekday': 6, 'start': 79200, 'end': 86400}]
    for day in range(4):
        sessions += [{'weekday': day, 'start': 0, 'end': 75600},
                     {'weekday': day, 'start': 79200, 'end': 86400}]
    sessions.append({'weekday': 4, 'start': 0, 'end': 75600})
    return {'state': 'known', 'server': 'synthetic', 'revision': 'rev-1',
            'timezone': 'UTC', 'sessions': sessions}


def test_backfilled_gaps_before_the_observed_window_stay_unknown(tmp_path):
    """Old gaps are ``unknown``; only gaps inside the window are classified."""
    window_start = datetime(2026, 12, 9, 0, tzinfo=timezone.utc)
    windows = tmp_path / 'windows.json'
    windows.write_text(json.dumps({'synthetic|BTCUSDm': [{
        'revision': 'rev-1', 'first_seen': '2026-12-09T00:00:00Z',
        'last_seen': NOW.isoformat().replace('+00:00', 'Z')}]}))
    # 90+ days of H1 with daily and weekend breaks.
    client = Client(_series('H1', 2200, closed=_xau_closed))
    service = _service(tmp_path, client, timeframe='H1', minimum=2000)
    provider = QuoteScheduleSessionProvider(
        _schedule, QuoteScheduleWindowStore(windows), clock=lambda: NOW)
    service.calendar_adapter = CalendarEvidenceComposer(
        mt5_sessions=MT5SessionCalendarAdapter(client, client, session_provider=provider),
        broker_calendar=UnconfiguredCalendar(),
    )

    service.fetch_incremental(now=NOW)
    service.fetch_incremental(now=NOW + timedelta(minutes=1))

    status = service.get_sync_status()['BTC:H1']
    assert status['state'] == 'ready'
    assert pd.Timestamp(status['effective_from']) <= pd.Timestamp(NOW - timedelta(days=90))
    gaps = status['gaps']
    old = [g for g in gaps if pd.Timestamp(g['start']) < pd.Timestamp(window_start)]
    recent = [g for g in gaps if pd.Timestamp(g['start']) >= pd.Timestamp(window_start)]
    assert len(old) > 80  # daily breaks and weekends of about three months
    assert {g['classification'] for g in old} == {'unknown'}
    assert all(g['session_close'] is None and g['session_reopen'] is None for g in old)
    # Schedule evidence exists inside the window, so those breaks qualify.
    assert recent and {g['classification'] for g in recent} == {'expected_session_break'}
    # Unknown gaps never trigger MT5 range verification.
    assert client.mt5.range_requests == []


@pytest.mark.parametrize('seed', range(5))
def test_vectorized_gap_positions_match_row_scan(seed):
    rng = np.random.default_rng(seed)
    steps = rng.choice([300, 300, 300, 600, 3600, 172800], size=400)
    times = pd.to_datetime(np.cumsum(steps) + 1_780_000_000, unit='s', utc=True)
    frame = pd.DataFrame({'time': times})
    expected = [i for i in range(1, len(frame))
                if frame.iloc[i]['time'] - frame.iloc[i - 1]['time'] > pd.Timedelta(minutes=5)]

    assert HistoryService._gap_positions(frame, 'M5') == expected
    as_text = frame.assign(time=frame['time'].astype(str))
    assert HistoryService._gap_positions(as_text, 'M5') == expected
    assert [g['start'] for g in HistoryService._gap_metadata(frame, 'M5')] == [
        frame.iloc[i - 1]['time'].isoformat().replace('+00:00', 'Z') for i in expected]


def test_tail_must_share_an_actual_bar_with_the_cache():
    base = pd.Timestamp('2026-12-08T00:00:00Z')
    cached = pd.DataFrame({'time': [base + pd.Timedelta(minutes=5 * i) for i in range(10)]})
    # Same span as the cache tail, but every bar is shifted: no shared bar.
    shifted = [int((base + pd.Timedelta(minutes=5 * i + 2)).timestamp()) for i in range(8, 14)]
    aligned = [int((base + pd.Timedelta(minutes=5 * i)).timestamp()) for i in range(8, 14)]
    identity = ('BTCUSDm',)
    check = HistoryService._tail_overlaps_cache
    assert check(pd.DataFrame({'time': shifted}), cached, False, identity, 'BTCUSDm') is False
    assert check(pd.DataFrame({'time': aligned}), cached, False, identity, 'BTCUSDm') is True


# Issue 211: tail cycle cost.

def _set_overlap_reference(rates, old_df):
    """The pre-211 rule: a Python set of cached Timestamps."""
    fetched = pd.to_datetime(pd.to_numeric(rates['time'], errors='coerce'),
                             unit='s', utc=True, errors='coerce')
    cached = pd.to_datetime(old_df['time'], utc=True, errors='coerce')
    if fetched.isna().any() or cached.isna().any():
        return False
    return bool(fetched.min() <= cached.max() and fetched.isin(set(cached)).any())


def _overlap_frames(fetched_seconds, cached_seconds):
    rates = pd.DataFrame({'time': fetched_seconds})
    cached = pd.to_datetime(pd.Series(cached_seconds, dtype='int64'), unit='s', utc=True)
    old_df = pd.DataFrame({'time': cached.map(lambda t: t.isoformat())})
    return rates, old_df


@pytest.mark.parametrize('seed', range(20))
def test_tail_overlap_int64_matches_the_set_rule(seed):
    rng = np.random.default_rng(seed)
    base = 1_780_000_000 // 300 * 300
    cached = np.sort(rng.choice(np.arange(0, 3000) * 300 + base, size=500, replace=False))
    shift = int(rng.integers(-40, 3100)) * 300
    fetched = np.arange(23) * 300 + base + shift
    rates, old_df = _overlap_frames(fetched, cached)
    expected = _set_overlap_reference(rates, old_df)
    got = HistoryService._tail_overlaps_cache(rates, old_df, False, ('BTCUSDm', 1), 'BTCUSDm')
    assert got is expected


@pytest.mark.parametrize('case', ['one_shared_bar', 'adjacent_no_shared_bar', 'all_after',
                                  'nat_in_cache', 'nat_in_tail', 'empty_cache'])
def test_tail_overlap_int64_edge_cases_match_the_set_rule(case):
    step = 300
    base = 1_780_000_000 // step * step
    cached = list(np.arange(100) * step + base)
    fetched = {
        'one_shared_bar': np.arange(23) * step + cached[-1],
        'adjacent_no_shared_bar': np.arange(23) * step + cached[-1] + step,
        'all_after': np.arange(23) * step + cached[-1] + 10 * step,
        'nat_in_cache': np.arange(23) * step + cached[-5],
        'nat_in_tail': np.arange(23) * step + cached[-5],
        'empty_cache': np.arange(23) * step + base,
    }[case]
    rates, old_df = _overlap_frames(fetched, [] if case == 'empty_cache' else cached)
    if case == 'nat_in_cache':
        old_df.loc[3, 'time'] = 'not-a-time'
    if case == 'nat_in_tail':
        rates = rates.astype({'time': object})
        rates.loc[2, 'time'] = 'x'
    expected = False if case == 'empty_cache' else _set_overlap_reference(rates, old_df)
    got = HistoryService._tail_overlaps_cache(rates, old_df, False, ('BTCUSDm', 1), 'BTCUSDm')
    assert got is expected
    assert got is (case == 'one_shared_bar')


def _stamp(path):
    stat = path.stat()
    return (stat.st_ino, stat.st_size, stat.st_mtime_ns)


def test_tail_cycle_without_a_new_bar_does_not_rewrite_the_csv(tmp_path):
    client = Client(_series('M5', 2000))
    service = _service(tmp_path, client, minimum=600)
    csv = tmp_path / 'history' / 'BTC_M5.csv'
    service.fetch_incremental(now=NOW)
    first_bytes = csv.read_bytes()
    # The first tail cycle may write once: a full read and a merge from the
    # CSV can differ in dtype (datetime unit) while the bytes are the same.
    service.fetch_incremental(now=NOW + timedelta(minutes=1))
    assert csv.read_bytes() == first_bytes
    steady = _stamp(csv)

    service.fetch_incremental(now=NOW + timedelta(minutes=2))

    status = service.get_sync_status()['BTC:M5']
    assert status['state'] == 'ready'
    assert _stamp(csv) == steady
    assert csv.read_bytes() == first_bytes
    # The cache is still published, and its manifest matches the status.
    manifest = json.loads((tmp_path / 'history' / 'BTC_M5.csv.ready.meta').read_text())
    assert manifest['publication_version'] == status['publication_version'] == 3


def test_tail_cycle_with_a_new_bar_writes_the_same_bytes_as_a_full_write(tmp_path):
    client = Client(_series('M5', 2000))
    service = _service(tmp_path, client, minimum=600)
    csv = tmp_path / 'history' / 'BTC_M5.csv'
    service.fetch_incremental(now=NOW)
    service.fetch_incremental(now=NOW + timedelta(minutes=1))
    first = _stamp(csv)

    later = NOW + timedelta(minutes=5)
    client.mt5.rates = _series('M5', 2001, end=later)
    service.fetch_incremental(now=later)

    assert _stamp(csv) != first
    status = service.get_sync_status()['BTC:M5']
    assert status['state'] == 'ready'
    written = pd.read_csv(csv)
    assert len(written) == status['bars']
    # A fresh worker (empty fingerprint memory) writes identical bytes.
    fresh_bytes = csv.read_bytes()
    (tmp_path / 'fresh').mkdir()
    other = _service(tmp_path / 'fresh', Client(client.mt5.rates), minimum=600)
    other.fetch_incremental(now=later)
    assert (tmp_path / 'fresh' / 'history' / 'BTC_M5.csv').read_bytes() == fresh_bytes


def test_csv_changed_by_someone_else_is_written_again(tmp_path):
    client = Client(_series('M5', 2000))
    service = _service(tmp_path, client, minimum=600)
    csv = tmp_path / 'history' / 'BTC_M5.csv'
    service.fetch_incremental(now=NOW)
    service.fetch_incremental(now=NOW + timedelta(minutes=1))
    good = csv.read_bytes()
    # Another process replaces the file (same bytes, new inode and mtime).
    replacement = csv.with_name('replacement.tmp')
    replacement.write_bytes(good)
    replacement.replace(csv)
    outside = _stamp(csv)

    service.fetch_incremental(now=NOW + timedelta(minutes=1))

    # The stat no longer matches the worker's last write, so it writes again.
    assert _stamp(csv) != outside
    assert csv.read_bytes() == good
