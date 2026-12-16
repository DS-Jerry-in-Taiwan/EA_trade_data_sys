import time
import threading
import fcntl
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace

import pandas as pd
import numpy as np
import pytest
import yaml

from service.history.worker import HistoryService
from service.infrastructure.mt5.client import MT5Client


def _bar(timestamp, close=100.0):
    return {
        'time': int(pd.Timestamp(timestamp).timestamp()),
        'open': close,
        'high': close + 1,
        'low': close - 1,
        'close': close,
        'tick_volume': 10,
    }


class FakeMT5:
    TIMEFRAME_M5 = 5
    TIMEFRAME_M15 = 15
    TIMEFRAME_H1 = 60
    TIMEFRAME_D1 = 1440

    def __init__(self, rates):
        self.rates = rates
        self.requests = []

    def copy_rates_from_pos(self, symbol, timeframe, position, count):
        self.requests.append((symbol, timeframe, position, count))
        return self.rates[position:position + count]

    def copy_rates_range(self, symbol, timeframe, start, end):
        return [row for row in self.rates
                if start.timestamp() <= row['time'] <= end.timestamp()]


class FakeMT5Client:
    def __init__(self, rates):
        self.mt5 = FakeMT5(rates)
        self.initialized_symbols = None

    def ensure_connected(self):
        return True

    def init_resolver(self, symbols):
        self.initialized_symbols = symbols

    def resolve(self, symbol):
        return f'broker-{symbol}'

    def is_resolved(self, symbol):
        return True

    def call(self, operation):
        return operation(self.mt5)


class AccountMT5(FakeMT5):
    """A terminal whose catalog and history change with its current account."""

    def __init__(self, aliases=('BTCUSDm', 'BTC_USD')):
        super().__init__([_bar('2026-09-08T10:00:00Z')])
        self.login = 1
        self.aliases = aliases
        self.read_accounts = []

    def account_info(self):
        return SimpleNamespace(login=self.login, server='test-demo', trade_mode=0)

    def symbols_get(self):
        return [SimpleNamespace(name=self.aliases[self.login - 1])]

    def copy_rates_from_pos(self, symbol, timeframe, position, count):
        self.requests.append((symbol, timeframe, position, count))
        self.read_accounts.append(self.login)
        close = 100 * self.login if symbol == self.aliases[self.login - 1] else 999
        bars = [
            _bar('2026-09-08T10:00:00Z', close=close),
            _bar('2026-09-08T10:15:00Z', close=close),
        ]
        return bars[position:position + count]

    def shutdown(self):
        pass


def _account_client(mt5, client_type=MT5Client):
    return client_type(connector_factory=lambda: SimpleNamespace(
        connect=lambda: mt5, close=lambda: None,
    ))


def _write_config(path, data_path, timeframes=None, **history_overrides):
    history = {
        'symbols': [
            {'name': 'BTC', 'timeframes': timeframes or ['M5', 'M15', 'H1', 'D1']}
        ],
        'data_path': str(data_path),
        'status_path': str(path.parent / 'history-status.json'),
    }
    history.update(history_overrides)
    path.write_text(yaml.safe_dump({'history_service': history}), encoding='utf-8')


def _temporary_csv_files(directory):
    return [path for path in directory.iterdir() if path.name.endswith('.tmp')]


@pytest.mark.parametrize('mode', ['filled', 'closure', 'corrected', 'partial', 'none', 'duplicate'])
def test_bounded_gap_verification_repairs_or_fails_closed(tmp_path, mode):
    start = pd.Timestamp('2026-09-01T00:00:00Z')
    full = [_bar(start + pd.Timedelta(minutes=15 * i)) for i in range(196)]
    boundaries = [full[0], full[-1]]

    class GapMT5(FakeMT5):
        def __init__(self):
            super().__init__(boundaries)
            self.range_calls = 0

        def copy_rates_range(self, symbol, timeframe, left, right):
            self.range_calls += 1
            return {'filled': full, 'closure': boundaries, 'partial': full[:-1],
                    'corrected': [dict(full[0], close=100.5), *full[1:]],
                    'none': None, 'duplicate': full + [full[-1]]}[mode]

    config = tmp_path / 'settings.yaml'
    _write_config(config, tmp_path / 'history', timeframes=['M15'],
                  minimum_bars={'M15': 2}, retention_margin_bars=220)
    client = FakeMT5Client([])
    client.mt5 = GapMT5()
    worker = HistoryService(config_path=config, mt5_client=client)
    now = datetime(2026, 9, 8, tzinfo=timezone.utc)
    path = tmp_path / 'history' / 'BTC_M15.csv'
    worker.fetch_incremental(now=now)
    if mode in ('filled', 'closure', 'corrected'):
        assert worker.get_sync_status()['BTC:M15']['state'] == 'ready'
        saved = pd.read_csv(path)
        assert len(saved) == (2 if mode == 'closure' else 196)
        assert saved['time'].is_unique
        if mode in ('filled', 'corrected'):
            # Subsequent positional pages can be sparse; the repaired cache
            # retains the >99 downtime bars without any additional range call.
            client.mt5.rates = full
            if mode == 'corrected':
                assert saved.iloc[0]['close'] == 100.5
                client.mt5.rates = [dict(full[0], close=100.5), *full[1:]]
        worker.fetch_incremental(now=now)
        assert client.mt5.range_calls == 1
        pd.testing.assert_frame_equal(saved, pd.read_csv(path))
    else:
        assert worker.get_sync_status()['BTC:M15']['state'] == 'error'
        assert not path.exists()
        assert not Path(f'{path}.ready').exists()


def test_unknown_calendar_gap_does_not_block_publishing_observed_bars(tmp_path):
    from service.infrastructure.mt5.calendar import UnknownCalendar

    rows = [_bar('2026-09-08T10:00:00Z'), _bar('2026-09-08T11:00:00Z')]
    config = tmp_path / 'settings.yaml'
    _write_config(config, tmp_path / 'history', timeframes=['M15'],
                  minimum_bars={'M15': 2})
    client = FakeMT5Client(rows)
    worker = HistoryService(
        config_path=config, mt5_client=client, calendar_adapter=UnknownCalendar(),
    )

    worker.fetch_incremental(now=datetime(2026, 9, 8, 12, tzinfo=timezone.utc))

    status = worker.get_sync_status()['BTC:M15']
    published = pd.read_csv(tmp_path / 'history' / 'BTC_M15.csv')
    assert status['state'] == 'ready'
    assert len(published) == 2
    assert status['gaps'] == [{
        'start': '2026-09-08T10:00:00Z',
        'end': '2026-09-08T11:00:00Z',
        'session_close': None,
        'session_reopen': None,
        'classification': 'unknown',
    }]


def test_many_unknown_calendar_gaps_skip_mt5_range_verification(tmp_path):
    from service.infrastructure.mt5.calendar import UnknownCalendar

    rows = [_bar(pd.Timestamp('2026-09-08T10:00:00Z') + pd.Timedelta(hours=i))
            for i in range(10)]

    class NoRangeMT5(FakeMT5):
        def copy_rates_range(self, *args, **kwargs):
            raise AssertionError('unknown calendar gaps must not call range verification')

    config = tmp_path / 'settings.yaml'
    _write_config(config, tmp_path / 'history', timeframes=['M15'],
                  minimum_bars={'M15': 2}, retention_margin_bars=20)
    client = FakeMT5Client(rows)
    client.mt5 = NoRangeMT5(rows)
    worker = HistoryService(
        config_path=config, mt5_client=client, calendar_adapter=UnknownCalendar(),
    )

    # All ten hourly bars (10:00-19:00) must be closed M15 bars at ``now``.
    worker.fetch_incremental(now=datetime(2026, 9, 8, 20, tzinfo=timezone.utc))

    status = worker.get_sync_status()['BTC:M15']
    assert status['state'] == 'ready'
    assert len(status['gaps']) == 9
    assert all(gap['classification'] == 'unknown' for gap in status['gaps'])



def test_quote_schedule_marks_daily_break_as_expected_session_break(tmp_path):
    """Issue 176: composer + quote session provider publish a verified break."""
    from service.infrastructure.mt5.calendar import UnconfiguredCalendar
    from service.infrastructure.mt5.calendar_composer import CalendarEvidenceComposer
    from service.infrastructure.mt5.mt5_session_calendar import MT5SessionCalendarAdapter
    from service.infrastructure.mt5.quote_session_calendar import (
        QuoteScheduleSessionProvider, QuoteScheduleWindowStore,
    )

    rows = [_bar('2026-12-08T19:00:00Z'), _bar('2026-12-08T20:00:00Z'),
            _bar('2026-12-08T21:00:00Z'), _bar('2026-12-08T23:00:00Z')]
    sessions = [{'weekday': 1, 'start': 0, 'end': 79080},
                {'weekday': 1, 'start': 82800, 'end': 86400}]
    schedule = {'state': 'known', 'server': 'Demo', 'timezone': 'UTC',
                'sessions': sessions, 'revision': 'rev-1'}

    class NoRangeMT5(FakeMT5):
        def copy_rates_range(self, *args, **kwargs):
            raise AssertionError('a scheduled break must not need range verification')

    clock = {'now': datetime(2026, 12, 8, 18, tzinfo=timezone.utc)}
    provider = QuoteScheduleSessionProvider(
        lambda symbol: schedule, QuoteScheduleWindowStore(tmp_path / 'windows.json'),
        clock=lambda: clock['now'], fetch_ttl_seconds=0,
    )
    # First observation before the gap opens the validity window.
    provider('BTC', datetime(2026, 12, 8, 16, tzinfo=timezone.utc),
             datetime(2026, 12, 8, 17, tzinfo=timezone.utc), 'H1')
    clock['now'] = datetime(2026, 12, 8, 20, 30, tzinfo=timezone.utc)
    provider('BTC', datetime(2026, 12, 8, 16, tzinfo=timezone.utc),
             datetime(2026, 12, 8, 17, tzinfo=timezone.utc), 'H1')
    clock['now'] = datetime(2026, 12, 8, 23, 0, tzinfo=timezone.utc)
    provider('BTC', datetime(2026, 12, 8, 16, tzinfo=timezone.utc),
             datetime(2026, 12, 8, 17, tzinfo=timezone.utc), 'H1')
    # Observations stay within max_silence (3 h), so one segment covers the gap.
    clock['now'] = datetime(2026, 12, 9, 0, 30, tzinfo=timezone.utc)

    config = tmp_path / 'settings.yaml'
    _write_config(config, tmp_path / 'history', timeframes=['H1'], minimum_bars={'H1': 2})
    client = FakeMT5Client(rows)
    client.mt5 = NoRangeMT5(rows)
    worker = HistoryService(
        config_path=config, mt5_client=client,
        calendar_adapter=CalendarEvidenceComposer(
            MT5SessionCalendarAdapter(session_provider=provider), UnconfiguredCalendar()),
    )

    worker.fetch_incremental(now=datetime(2026, 12, 9, 0, 30, tzinfo=timezone.utc))

    status = worker.get_sync_status()['BTC:H1']
    assert status['state'] == 'ready'
    assert [gap['classification'] for gap in status['gaps']] == ['expected_session_break']
    assert status['gaps'][0]['start'] == '2026-12-08T21:00:00Z'
    assert status['calendar_revision'] == 'rev-1+none'



@pytest.mark.parametrize('schedule_state,broker,expected', [
    ('known', 'unconfigured', ('open', 'rev-btc+none')),
    ('unknown', 'unconfigured', ('unknown', 'unknown')),
    ('known', 'configured_unknown', ('unknown', 'unknown')),
])
def test_gap_free_series_records_current_schedule_evidence(tmp_path, schedule_state, broker, expected):
    """Issue 179: a series without gaps gets positive schedule evidence."""
    from service.infrastructure.mt5.calendar import UnconfiguredCalendar, UnknownCalendar
    from service.infrastructure.mt5.calendar_composer import CalendarEvidenceComposer
    from service.infrastructure.mt5.mt5_session_calendar import MT5SessionCalendarAdapter
    from service.infrastructure.mt5.quote_session_calendar import (
        QuoteScheduleSessionProvider, QuoteScheduleWindowStore,
    )

    rows = [_bar('2026-12-08T21:00:00Z'), _bar('2026-12-08T22:00:00Z'),
            _bar('2026-12-08T23:00:00Z')]
    schedule = {'state': schedule_state, 'server': 'Demo', 'timezone': 'UTC', 'revision': 'rev-btc',
                'sessions': [{'weekday': d, 'start': 0, 'end': 86400} for d in range(7)],
                'reason': 'test'}
    now = datetime(2026, 12, 8, 23, 30, tzinfo=timezone.utc)
    provider = QuoteScheduleSessionProvider(
        lambda symbol: schedule, QuoteScheduleWindowStore(tmp_path / 'windows.json'),
        clock=lambda: now, fetch_ttl_seconds=0,
    )
    broker_calendar = UnconfiguredCalendar() if broker == 'unconfigured' else UnknownCalendar()
    config = tmp_path / 'settings.yaml'
    _write_config(config, tmp_path / 'history', timeframes=['H1'], minimum_bars={'H1': 2})
    worker = HistoryService(
        config_path=config, mt5_client=FakeMT5Client(rows),
        calendar_adapter=CalendarEvidenceComposer(
            MT5SessionCalendarAdapter(session_provider=provider), broker_calendar),
    )

    worker.fetch_incremental(now=now)

    status = worker.get_sync_status()['BTC:H1']
    assert status['state'] == 'ready' and status['gaps'] == []
    assert (status['session_state'], status['calendar_revision']) == expected
    if expected[0] == 'unknown':
        assert 'calendar_session' not in status
    else:
        assert status['calendar_session']['source'] == 'mt5:mql5-session+broker:unconfigured'
        assert status['calendar_session']['observed_at'] == '2026-12-08T23:30:00Z'



@pytest.mark.parametrize('now,schedule_state,expected_state', [
    (datetime(2026, 12, 9, 10, 0, tzinfo=timezone.utc), 'known', 'open'),     # Wed, in session
    (datetime(2026, 12, 9, 22, 30, tzinfo=timezone.utc), 'known', 'closed'),  # Wed, daily break
    (datetime(2026, 12, 9, 10, 0, tzinfo=timezone.utc), 'unknown', 'unknown'),
])
def test_series_with_unknown_gaps_reports_current_session_and_bar_span(
        tmp_path, now, schedule_state, expected_state):
    """Issue 183: session_state is the session now; effective_* is the bar span."""
    from service.infrastructure.mt5.calendar import UnconfiguredCalendar
    from service.infrastructure.mt5.calendar_composer import CalendarEvidenceComposer
    from service.infrastructure.mt5.mt5_session_calendar import MT5SessionCalendarAdapter
    from service.infrastructure.mt5.quote_session_calendar import (
        QuoteScheduleSessionProvider, QuoteScheduleWindowStore,
    )

    # The 21:00 -> 23:00 gap lies before the first schedule observation, so
    # its calendar answer is ``unknown`` (outside_observed_schedule_window).
    rows = [_bar('2026-12-08T19:00:00Z'), _bar('2026-12-08T20:00:00Z'),
            _bar('2026-12-08T21:00:00Z'), _bar('2026-12-08T23:00:00Z'),
            _bar('2026-12-09T00:00:00Z')]
    sessions = [{'weekday': d, 'start': s, 'end': e} for d in range(5)
                for s, e in ((0, 79080), (82800, 86400))]
    schedule = {'state': schedule_state, 'server': 'Demo', 'timezone': 'UTC',
                'sessions': sessions, 'revision': 'rev-1', 'reason': 'test'}
    provider = QuoteScheduleSessionProvider(
        lambda symbol: schedule, QuoteScheduleWindowStore(tmp_path / 'windows.json'),
        clock=lambda: now, fetch_ttl_seconds=0,
    )
    config = tmp_path / 'settings.yaml'
    _write_config(config, tmp_path / 'history', timeframes=['H1'], minimum_bars={'H1': 2})
    worker = HistoryService(
        config_path=config, mt5_client=FakeMT5Client(rows),
        calendar_adapter=CalendarEvidenceComposer(
            MT5SessionCalendarAdapter(session_provider=provider), UnconfiguredCalendar()),
    )

    worker.fetch_incremental(now=now)

    status = worker.get_sync_status()['BTC:H1']
    assert [gap['classification'] for gap in status['gaps']] == ['unknown']
    assert status['session_state'] == expected_state
    assert status['effective_from'].startswith('2026-12-08T19:00:00')
    assert status['effective_until'].startswith('2026-12-09T00:00:00')
    if schedule_state == 'known':
        # Gap revisions stay the calendar revision of a series with gaps.
        assert status['calendar_revision'] == 'rev-1+none'
        assert status['calendar_session']['state'] == expected_state
    else:
        assert status['calendar_revision'] == 'unknown'
        assert 'calendar_session' not in status


@pytest.mark.parametrize('change', ['session', 'timeout', 'invalid', 'expired'])
def test_gap_verification_guard_and_memo_expiry(tmp_path, change):
    rows = [_bar('2026-09-08T10:00:00Z'), _bar('2026-09-08T11:00:00Z')]
    config = tmp_path / 'settings.yaml'
    _write_config(config, tmp_path / 'history', timeframes=['M15'],
                  minimum_bars={'M15': 2}, fetch_timeout_seconds=0.03)
    client = FakeMT5Client(rows)
    client.session_guard = SimpleNamespace(generation=1)
    worker = HistoryService(config_path=config, mt5_client=client)
    now = datetime(2026, 9, 8, 12, tzinfo=timezone.utc)
    worker.fetch_incremental(now=now)
    path = tmp_path / 'history' / 'BTC_M15.csv'
    original = path.read_bytes()
    release = threading.Event()
    calls = []

    def read_range(*args):
        calls.append(args)
        if change == 'session':
            client.session_guard.generation += 1
        elif change == 'timeout':
            release.wait(1)
        elif change == 'invalid':
            return [dict(rows[0], close=float('nan')), rows[1]]
        return rows

    client.mt5.copy_rates_range = read_range
    # New session identities and expired certificates both force revalidation.
    identity, gaps, _ = worker._verified_gaps[('BTC', 'M15')]
    worker._verified_gaps[('BTC', 'M15')] = (identity, gaps, time.monotonic() - 3601)
    try:
        worker.fetch_incremental(now=now)
        assert len(calls) == 1
        if change == 'expired':
            assert worker.get_sync_status()['BTC:M15']['state'] == 'ready'
        else:
            assert worker.get_sync_status()['BTC:M15']['state'] == 'error'
            assert not Path(f'{path}.ready').exists()
            assert path.read_bytes() == original
        if change == 'timeout':
            worker.fetch_incremental(now=now)
            assert len(calls) == 1
    finally:
        release.set()
        worker._executor.shutdown(wait=True)


def test_history_writer_contention_preserves_other_writer_publication(tmp_path):
    config = tmp_path / 'settings.yaml'
    _write_config(config, tmp_path / 'history', timeframes=['M15'], minimum_bars={'M15': 1})
    client = FakeMT5Client([_bar('2026-09-08T10:00:00Z')])
    worker = HistoryService(config_path=config, mt5_client=client)
    now = datetime(2026, 9, 8, 12, tzinfo=timezone.utc)
    worker.fetch_incremental(now=now)
    path = tmp_path / 'history' / 'BTC_M15.csv'
    before = path.read_bytes()
    requests = len(client.mt5.requests)
    with open(f'{path}.writer.lock', 'a') as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        worker.fetch_incremental(now=now)
    assert worker.get_sync_status()['BTC:M15']['state'] == 'error'
    assert len(client.mt5.requests) == requests
    assert path.read_bytes() == before
    assert Path(f'{path}.ready').exists()


def test_many_broker_closures_make_progress_without_partial_publication(tmp_path):
    rows = [_bar(pd.Timestamp('2026-09-01T00:00:00Z') + pd.Timedelta(hours=i))
            for i in range(20)]
    config = tmp_path / 'settings.yaml'
    _write_config(config, tmp_path / 'history', timeframes=['M15'],
                  minimum_bars={'M15': 20}, retention_margin_bars=0)
    client = FakeMT5Client(rows)
    worker = HistoryService(config_path=config, mt5_client=client)
    calls = []
    original = client.mt5.copy_rates_range
    client.mt5.copy_rates_range = lambda *args: (calls.append(args), original(*args))[1]
    now = datetime(2026, 9, 8, 12, tzinfo=timezone.utc)
    path = tmp_path / 'history' / 'BTC_M15.csv'
    worker.fetch_incremental(now=now)
    assert len(calls) == 8
    assert not path.exists()
    first_ttl = worker._verified_gaps[('BTC', 'M15')][2]
    worker.fetch_incremental(now=now)
    assert len(calls) == 16
    assert not path.exists()
    assert worker._verified_gaps[('BTC', 'M15')][2] == first_ttl
    worker.fetch_incremental(now=now)
    assert len(calls) == 19
    assert worker.get_sync_status()['BTC:M15']['state'] == 'ready'
    assert len(pd.read_csv(path)) == 20
    worker.fetch_incremental(now=now)
    assert len(calls) == 19


def test_expired_gap_certificates_are_rechecked_without_losing_readiness(tmp_path):
    """Issue 204: an hourly certificate expiry must not turn a ready series
    into ``error`` while its already verified gaps wait for a recheck."""
    rows = [_bar(pd.Timestamp('2026-09-01T00:00:00Z') + pd.Timedelta(hours=i))
            for i in range(20)]
    config = tmp_path / 'settings.yaml'
    _write_config(config, tmp_path / 'history', timeframes=['M15'],
                  minimum_bars={'M15': 20}, retention_margin_bars=0)
    client = FakeMT5Client(rows)
    client.session_guard = SimpleNamespace(generation=1)
    worker = HistoryService(config_path=config, mt5_client=client)
    calls = []
    original = client.mt5.copy_rates_range
    client.mt5.copy_rates_range = lambda *args: (calls.append(args), original(*args))[1]
    now = datetime(2026, 9, 8, 12, tzinfo=timezone.utc)
    for _ in range(3):
        worker.fetch_incremental(now=now)
    assert len(calls) == 19
    assert worker.get_sync_status()['BTC:M15']['state'] == 'ready'

    def expire():
        identity, gaps, _ = worker._verified_gaps[('BTC', 'M15')]
        worker._verified_gaps[('BTC', 'M15')] = (identity, gaps, time.monotonic() - 3601)

    expire()
    # Each cycle still rechecks at most 8 gaps; the rest wait, and the
    # series stays ready on their earlier certificates.
    for expected in (27, 35, 38, 38):
        worker.fetch_incremental(now=now)
        assert len(calls) == expected
        assert worker.get_sync_status()['BTC:M15']['state'] == 'ready'
    # Every gap was rechecked once, in order, before any repeats.
    rechecked = [args[2] for args in calls[19:]]
    assert len(set(rechecked)) == 19

    # A session change voids all certificates: unverified gaps fail closed.
    expire()
    client.session_guard.generation += 1
    worker.fetch_incremental(now=now)
    assert len(calls) == 46
    assert worker.get_sync_status()['BTC:M15']['state'] == 'error'


@pytest.mark.parametrize('reset', [None, 'session', 'expiry'])
def test_many_real_gaps_stage_bounded_authoritative_rows(tmp_path, reset):
    full = [_bar(pd.Timestamp('2026-09-01T00:00:00Z') + pd.Timedelta(minutes=15*i))
            for i in range(39)]
    sparse = full[::2]
    config = tmp_path / 'settings.yaml'
    _write_config(config, tmp_path / 'history', timeframes=['M15'],
                  minimum_bars={'M15': 20}, retention_margin_bars=20)
    client = FakeMT5Client(sparse)
    client.session_guard = SimpleNamespace(generation=1)
    worker = HistoryService(config_path=config, mt5_client=client)
    calls = []
    def read_range(symbol, timeframe, start, end):
        calls.append((start, end))
        return [row for row in full if start.timestamp() <= row['time'] <= end.timestamp()]
    client.mt5.copy_rates_range = read_range
    now = datetime(2026, 9, 8, 12, tzinfo=timezone.utc)
    path = tmp_path / 'history' / 'BTC_M15.csv'
    worker.fetch_incremental(now=now)
    assert len(calls) == 8
    assert not path.exists()
    identity, staged, stamp = worker._staged_gaps[('BTC', 'M15')]
    assert sum(map(len, staged.values())) == 24
    if reset == 'session':
        client.session_guard.generation += 1
    elif reset == 'expiry':
        worker._staged_gaps[('BTC', 'M15')] = (identity, staged, time.monotonic()-3601)
    worker.fetch_incremental(now=now)
    assert len(calls) == 16
    assert not path.exists()
    if reset:
        assert len(worker._staged_gaps[('BTC', 'M15')][1]) == 8
        worker.fetch_incremental(now=now)
    worker.fetch_incremental(now=now)
    assert worker.get_sync_status()['BTC:M15']['state'] == 'ready'
    assert len(pd.read_csv(path)) == 39
    assert sum(len(rows) for rows in worker._staged_gaps[('BTC', 'M15')][1].values()) <= 40*32


def test_d1_accepts_broker_timezone_phase(tmp_path):
    config = tmp_path / 'settings.yaml'
    _write_config(config, tmp_path / 'history', timeframes=['D1'], minimum_bars={'D1': 2})
    client = FakeMT5Client([_bar('2026-09-01T21:00:00Z'), _bar('2026-09-02T21:00:00Z')])
    worker = HistoryService(config_path=config, mt5_client=client)
    worker.fetch_incremental(now=datetime(2026, 9, 8, tzinfo=timezone.utc))
    assert worker.get_sync_status()['BTC:D1']['state'] == 'ready'


def test_default_minimums_include_d1_and_fetch_margin(tmp_path):
    config_path = tmp_path / 'settings.yaml'
    _write_config(config_path, tmp_path / 'history')

    service = HistoryService(config_path=config_path, mt5_client=FakeMT5Client([]))

    assert service.DEFAULT_MINIMUM_BARS == {
        'M5': 500,
        'M15': 200,
        'H1': 500,
        'D1': 200,
    }
    assert set(service.SUPPORTED_TIMEFRAMES) == {'M5', 'M15', 'H1', 'D1'}
    assert service._fetch_count('M5') == 521
    assert service._fetch_count('D1') == 221


def test_configured_minimums_control_every_refresh_request(tmp_path):
    config_path = tmp_path / 'settings.yaml'
    _write_config(
        config_path,
        tmp_path / 'history',
        timeframes=['D1'],
        minimum_bars={'D1': 205},
        fetch_margin_bars=5,
    )
    now = datetime(2026, 9, 8, 12, tzinfo=timezone.utc)
    client = FakeMT5Client(
        [_bar('2026-09-06T00:00:00Z'), _bar('2026-09-08T00:00:00Z')]
    )
    service = HistoryService(config_path=config_path, mt5_client=client)

    service.fetch_incremental(now=now)

    assert client.mt5.requests == [
        ('broker-BTC', 1440, 0, 211),
        ('broker-BTC', 1440, 2, 209),
    ]
    saved = pd.read_csv(tmp_path / 'history' / 'BTC_D1.csv')
    assert len(saved) == 1
    assert saved.iloc[0]['time'].startswith('2026-09-06')


def test_unresolved_symbol_fails_closed_without_querying_or_reusing_cache(tmp_path):
    class UnresolvedClient(FakeMT5Client):
        def is_resolved(self, symbol):
            return False

    config_path = tmp_path / 'settings.yaml'
    history_path = tmp_path / 'history'
    _write_config(
        config_path,
        history_path,
        timeframes=['M5'],
        minimum_bars={'M5': 1},
    )
    history_path.mkdir()
    (history_path / 'BTC_M5.csv').write_text(
        'time,open,high,low,close,tick_volume\n'
        '2026-09-08T10:00:00Z,1,2,0,1,1\n',
        encoding='utf-8',
    )
    client = UnresolvedClient([_bar('2026-09-08T10:00:00Z')])
    service = HistoryService(config_path=config_path, mt5_client=client)

    service.fetch_incremental(now=datetime(2026, 9, 8, 12, tzinfo=timezone.utc))

    assert client.mt5.requests == []
    assert service.get_sync_status()['BTC:M5']['state'] == 'error'
    assert service.get_sync_status()['BTC:M5']['detail'] == 'broker symbol unresolved'


def test_reconnect_reinitializes_resolver(tmp_path):
    class ReconnectingClient(FakeMT5Client):
        def __init__(self, rates):
            super().__init__(rates)
            self._rates = rates

        def ensure_connected(self):
            if self.mt5 is None:
                self.mt5 = FakeMT5(self._rates)
            return True

    config_path = tmp_path / 'settings.yaml'
    _write_config(
        config_path,
        tmp_path / 'history',
        timeframes=['M5'],
        minimum_bars={'M5': 1},
        retention_margin_bars=0,
    )
    client = ReconnectingClient([_bar('2026-09-08T10:00:00Z')])
    service = HistoryService(config_path=config_path, mt5_client=client)

    service.fetch_incremental(now=datetime(2026, 9, 8, 12, tzinfo=timezone.utc))
    client.initialized_symbols = None
    client.mt5 = None
    service.fetch_incremental(now=datetime(2026, 9, 8, 12, tzinfo=timezone.utc))

    assert client.initialized_symbols == ['BTC']


@pytest.mark.parametrize(
    ('timeframe', 'closed_time', 'forming_time'),
    [
        ('M5', '2026-09-08T11:55:00Z', '2026-09-08T12:00:00Z'),
        ('M15', '2026-09-08T11:45:00Z', '2026-09-08T12:00:00Z'),
        ('H1', '2026-09-08T11:00:00Z', '2026-09-08T12:00:00Z'),
        ('D1', '2026-09-07T00:00:00Z', '2026-09-08T00:00:00Z'),
    ],
)
def test_keep_closed_bars_uses_bar_open_plus_duration(
    timeframe, closed_time, forming_time
):
    frame = pd.DataFrame([_bar(closed_time), _bar(forming_time)])

    result = HistoryService._keep_closed_bars(
        frame,
        timeframe,
        now=datetime(2026, 9, 8, 12, tzinfo=timezone.utc),
    )

    assert len(result) == 1
    assert result.iloc[0]['time'] == pd.Timestamp(closed_time)


def test_merge_is_closed_sorted_and_deduplicated_with_new_value_winning():
    old = pd.DataFrame(
        [_bar('2026-09-08T10:05:00Z', close=101), _bar('2026-09-08T10:00:00Z')]
    )
    new = pd.DataFrame(
        [_bar('2026-09-08T10:10:00Z'), _bar('2026-09-08T10:05:00Z', close=999)]
    )

    result = HistoryService._merge_bars(
        old,
        new,
        'M5',
        now=datetime(2026, 9, 8, 11, tzinfo=timezone.utc),
    )

    assert result['time'].tolist() == [
        pd.Timestamp('2026-09-08T10:00:00Z'),
        pd.Timestamp('2026-09-08T10:05:00Z'),
        pd.Timestamp('2026-09-08T10:10:00Z'),
    ]
    assert result.loc[result['time'] == pd.Timestamp('2026-09-08T10:05:00Z'), 'close'].item() == 999


def test_atomic_write_replaces_target_from_same_directory(tmp_path, monkeypatch):
    target = tmp_path / 'BTC_M5.csv'
    target.write_text('old-data', encoding='utf-8')
    seen = {}
    real_replace = __import__('os').replace

    def recording_replace(source, destination):
        seen['source'] = Path(source)
        seen['destination'] = Path(destination)
        real_replace(source, destination)

    monkeypatch.setattr('service.history.worker.os.replace', recording_replace)
    frame = pd.DataFrame([_bar('2026-09-08T10:00:00Z')])

    HistoryService._atomic_write_csv(frame, str(target))

    assert seen['source'].parent == target.parent
    assert seen['destination'] == target
    assert pd.read_csv(target).shape[0] == 1
    assert not _temporary_csv_files(tmp_path)


def test_atomic_write_failure_preserves_target_and_cleans_temp(tmp_path, monkeypatch):
    target = tmp_path / 'BTC_M5.csv'
    target.write_text('old-data', encoding='utf-8')

    def failing_replace(source, destination):
        raise OSError('replace failed')

    monkeypatch.setattr('service.history.worker.os.replace', failing_replace)
    frame = pd.DataFrame([_bar('2026-09-08T10:00:00Z')])

    with pytest.raises(OSError, match='replace failed'):
        HistoryService._atomic_write_csv(frame, str(target))

    assert target.read_text(encoding='utf-8') == 'old-data'
    assert not _temporary_csv_files(tmp_path)


def test_bootstrap_collects_short_pages_until_target(tmp_path):
    class ShortPageMT5(FakeMT5):
        def copy_rates_from_pos(self, symbol, timeframe, position, count):
            self.requests.append((symbol, timeframe, position, count))
            return self.rates[position:position + min(count, 2)]

    class ShortPageClient(FakeMT5Client):
        def __init__(self, rates):
            self.mt5 = ShortPageMT5(rates)
            self.initialized_symbols = None

    config_path = tmp_path / 'settings.yaml'
    _write_config(
        config_path,
        tmp_path / 'history',
        timeframes=['M5'],
        minimum_bars={'M5': 5},
        retention_margin_bars=1,
        fetch_page_size=5,
    )
    bars = [_bar(f'2026-09-08T10:{minute:02d}:00Z') for minute in range(0, 35, 5)]
    client = ShortPageClient(bars)
    service = HistoryService(config_path=config_path, mt5_client=client)

    service.fetch_incremental(now=datetime(2026, 9, 8, 12, tzinfo=timezone.utc))

    assert [request[2:] for request in client.mt5.requests] == [
        (0, 5), (2, 5), (4, 3), (6, 1)
    ]
    saved = pd.read_csv(tmp_path / 'history' / 'BTC_M5.csv')
    assert len(saved) == 6
    assert service.get_sync_status()['BTC:M5']['state'] == 'ready'
    assert service.get_sync_status()['BTC:M5']['source_exhausted'] is False


def test_mt5_structured_array_preserves_named_columns(tmp_path):
    config_path = tmp_path / 'settings.yaml'
    _write_config(
        config_path,
        tmp_path / 'history',
        timeframes=['M5'],
        minimum_bars={'M5': 1},
        retention_margin_bars=0,
    )
    dtype = [
        ('time', 'i8'), ('open', 'f8'), ('high', 'f8'), ('low', 'f8'),
        ('close', 'f8'), ('tick_volume', 'i8'),
    ]
    rates = np.array(
        [(int(pd.Timestamp('2026-09-08T10:00:00Z').timestamp()), 100, 101, 99, 100.5, 10)],
        dtype=dtype,
    )
    service = HistoryService(
        config_path=config_path,
        mt5_client=FakeMT5Client(rates),
    )

    service.fetch_incremental(now=datetime(2026, 9, 8, 12, tzinfo=timezone.utc))

    saved = pd.read_csv(tmp_path / 'history' / 'BTC_M5.csv')
    assert list(saved.columns) == [name for name, _ in dtype] + ['source_symbol']
    assert set(saved['source_symbol']) == {'broker-BTC'}
    assert service.get_sync_status()['BTC:M5']['state'] == 'ready'


def test_incremental_merge_preserves_iso_cache_and_new_epoch_bar(tmp_path):
    config_path = tmp_path / 'settings.yaml'
    data_path = tmp_path / 'history'
    _write_config(
        config_path,
        data_path,
        timeframes=['M5'],
        minimum_bars={'M5': 2},
        retention_margin_bars=0,
    )
    data_path.mkdir()
    pd.DataFrame([_bar('2026-09-08T10:00:00Z')]).assign(
        time='2026-09-08 10:00:00+00:00', source_symbol='broker-BTC'
    ).to_csv(data_path / 'BTC_M5.csv', index=False)
    dtype = [
        ('time', 'i8'), ('open', 'f8'), ('high', 'f8'), ('low', 'f8'),
        ('close', 'f8'), ('tick_volume', 'i8'),
    ]
    epoch = int(pd.Timestamp('2026-09-08T10:05:00Z').timestamp())
    rates = np.array([(epoch, 100, 101, 99, 100.5, 10)], dtype=dtype)
    service = HistoryService(config_path=config_path, mt5_client=FakeMT5Client(rates))

    service.fetch_incremental(now=datetime(2026, 9, 8, 12, tzinfo=timezone.utc))

    saved = pd.read_csv(data_path / 'BTC_M5.csv')
    assert pd.to_datetime(saved['time'], utc=True).tolist() == [
        pd.Timestamp('2026-09-08T10:00:00Z'),
        pd.Timestamp('2026-09-08T10:05:00Z'),
    ]
    # A short exhausted source must not borrow cached rows to certify readiness.
    assert service.get_sync_status()['BTC:M5']['state'] == 'insufficient'


def test_changed_source_identity_rebuilds_without_mixing_instruments(tmp_path):
    config_path = tmp_path / 'settings.yaml'
    data_path = tmp_path / 'history'
    _write_config(
        config_path,
        data_path,
        timeframes=['M5'],
        minimum_bars={'M5': 1},
        retention_margin_bars=0,
    )
    data_path.mkdir()
    pd.DataFrame([_bar('2026-09-08T10:00:00Z')]).assign(
        source_symbol='BTCUSDTm'
    ).to_csv(data_path / 'BTC_M5.csv', index=False)
    client = FakeMT5Client([_bar('2026-09-08T10:05:00Z')])
    service = HistoryService(config_path=config_path, mt5_client=client)

    service.fetch_incremental(now=datetime(2026, 9, 8, 12, tzinfo=timezone.utc))

    saved = pd.read_csv(data_path / 'BTC_M5.csv')
    assert len(saved) == 1
    assert saved.iloc[0]['time'].startswith('2026-09-08 10:05')
    assert set(saved['source_symbol']) == {'broker-BTC'}
    assert (data_path / 'BTC_M5.csv.ready').read_text() == 'broker-BTC'


def test_account_switch_before_read_uses_reconciled_alias_for_later_timeframe(tmp_path):
    class SwitchBeforeReadClient(MT5Client):
        first_read = True

        def call(self, operation):
            if self.first_read:
                self.first_read = False
                terminal.login = 2
            return super().call(operation)

    config_path = tmp_path / 'settings.yaml'
    data_path = tmp_path / 'history'
    _write_config(
        config_path, data_path, timeframes=['M5', 'M15'],
        minimum_bars={'M5': 1, 'M15': 1}, retention_margin_bars=0,
    )
    data_path.mkdir()
    ready = data_path / 'BTC_M5.csv.ready'
    ready.write_text('BTCUSDm', encoding='utf-8')
    terminal = AccountMT5()
    client = _account_client(terminal, SwitchBeforeReadClient)
    service = HistoryService(config_path=config_path, mt5_client=client)
    try:
        service.fetch_incremental(now=datetime(2026, 9, 8, 12, tzinfo=timezone.utc))

        assert not ready.exists()
        assert not (data_path / 'BTC_M5.csv').exists()
        saved = pd.read_csv(data_path / 'BTC_M15.csv')
        assert set(saved['source_symbol']) == {'BTC_USD'}
        assert set(saved['close']) == {200}
        assert {request[0] for request in terminal.requests} == {'BTC_USD'}
        assert terminal.read_accounts == [2]
        assert (data_path / 'BTC_M15.csv.ready').read_text() == 'BTC_USD'
        status = service.get_sync_status()['BTC:M15']
        assert status['source_symbol'] == 'BTC_USD'
        assert status['session_generation'] == client.session_guard.generation == 2
    finally:
        service.close()


@pytest.mark.parametrize('new_alias', ['BTC_USD', 'BTCUSDm'])
@pytest.mark.parametrize(
    ('page_size', 'minimum', 'error'),
    [(1, 2, 'changed between history pages'),
     (2, 1, 'changed before history publication')],
)
def test_account_generation_change_never_publishes_mixed_history(
    tmp_path, new_alias, page_size, minimum, error
):
    class ReconcileBetweenPagesClient(MT5Client):
        first_read = True

        def call(self, operation):
            result = super().call(operation)
            if self.first_read:
                self.first_read = False
                terminal.login = 2
                assert self.ensure_connected() is False
                assert self.session_guard.ready is True
            return result

    config_path = tmp_path / 'settings.yaml'
    data_path = tmp_path / 'history'
    _write_config(
        config_path, data_path, timeframes=['M5'], minimum_bars={'M5': minimum},
        retention_margin_bars=0, fetch_page_size=page_size,
    )
    data_path.mkdir()
    ready = data_path / 'BTC_M5.csv.ready'
    ready.write_text('BTCUSDm', encoding='utf-8')
    terminal = AccountMT5(aliases=('BTCUSDm', new_alias))
    client = _account_client(terminal, ReconcileBetweenPagesClient)
    service = HistoryService(config_path=config_path, mt5_client=client)
    try:
        service.fetch_incremental(now=datetime(2026, 9, 8, 12, tzinfo=timezone.utc))

        assert terminal.requests == [('BTCUSDm', 5, 0, page_size)]
        assert terminal.read_accounts == [1]
        assert not (data_path / 'BTC_M5.csv').exists()
        assert not ready.exists()
        status = service.get_sync_status()['BTC:M5']
        assert status['state'] == 'error'
        assert error in status['detail']
    finally:
        service.close()


def test_account_switch_during_csv_write_revokes_publication(tmp_path, monkeypatch):
    config_path = tmp_path / 'settings.yaml'
    data_path = tmp_path / 'history'
    _write_config(
        config_path, data_path, timeframes=['M5'], minimum_bars={'M5': 1},
        retention_margin_bars=0,
    )
    data_path.mkdir()
    ready = data_path / 'BTC_M5.csv.ready'
    ready.write_text('BTCUSDm', encoding='utf-8')
    terminal = AccountMT5()
    client = _account_client(terminal)
    service = HistoryService(config_path=config_path, mt5_client=client)
    write_csv = service._atomic_write_csv

    def write_then_reconcile(dataframe, filepath):
        write_csv(dataframe, filepath)
        terminal.login = 2
        assert client.ensure_connected() is False

    monkeypatch.setattr(service, '_atomic_write_csv', write_then_reconcile)
    try:
        service.fetch_incremental(now=datetime(2026, 9, 8, 12, tzinfo=timezone.utc))

        assert not ready.exists()
        status = service.get_sync_status()['BTC:M5']
        assert status['state'] == 'error'
        assert 'changed before history publication' in status['detail']
    finally:
        service.close()


def test_legacy_cache_without_source_identity_is_rebuilt(tmp_path):
    config_path = tmp_path / 'settings.yaml'
    data_path = tmp_path / 'history'
    _write_config(
        config_path,
        data_path,
        timeframes=['M5'],
        minimum_bars={'M5': 1},
        retention_margin_bars=0,
    )
    data_path.mkdir()
    pd.DataFrame([_bar('2026-09-08T10:00:00Z')]).to_csv(
        data_path / 'BTC_M5.csv', index=False
    )
    service = HistoryService(
        config_path=config_path,
        mt5_client=FakeMT5Client([_bar('2026-09-08T10:05:00Z')]),
    )

    service.fetch_incremental(now=datetime(2026, 9, 8, 12, tzinfo=timezone.utc))

    saved = pd.read_csv(data_path / 'BTC_M5.csv')
    assert len(saved) == 1
    assert set(saved['source_symbol']) == {'broker-BTC'}


def test_changed_identity_with_empty_fetch_revokes_ready_marker(tmp_path):
    config_path = tmp_path / 'settings.yaml'
    data_path = tmp_path / 'history'
    _write_config(
        config_path,
        data_path,
        timeframes=['M5'],
        minimum_bars={'M5': 1},
        retention_margin_bars=0,
    )
    data_path.mkdir()
    path = data_path / 'BTC_M5.csv'
    pd.DataFrame([_bar('2026-09-08T10:00:00Z')]).assign(
        source_symbol='BTCUSDTm'
    ).to_csv(path, index=False)
    (data_path / 'BTC_M5.csv.ready').write_text('BTCUSDTm', encoding='utf-8')
    service = HistoryService(config_path=config_path, mt5_client=FakeMT5Client([]))

    service.fetch_incremental(now=datetime(2026, 9, 8, 12, tzinfo=timezone.utc))

    assert path.exists()
    assert not (data_path / 'BTC_M5.csv.ready').exists()
    assert service.get_sync_status()['BTC:M5']['state'] == 'error'


def test_unresolved_symbol_revokes_existing_ready_marker(tmp_path):
    class UnresolvedClient(FakeMT5Client):
        def is_resolved(self, symbol):
            return False

    config_path = tmp_path / 'settings.yaml'
    data_path = tmp_path / 'history'
    _write_config(config_path, data_path, timeframes=['M5'])
    data_path.mkdir()
    path = data_path / 'BTC_M5.csv'
    pd.DataFrame([_bar('2026-09-08T10:00:00Z')]).assign(
        source_symbol='BTCUSDTm'
    ).to_csv(path, index=False)
    ready = data_path / 'BTC_M5.csv.ready'
    ready.write_text('BTCUSDTm', encoding='utf-8')
    service = HistoryService(config_path=config_path, mt5_client=UnresolvedClient([]))

    service.fetch_incremental(now=datetime(2026, 9, 8, 12, tzinfo=timezone.utc))

    assert not ready.exists()


def test_source_exhaustion_is_explicitly_insufficient(tmp_path):
    config_path = tmp_path / 'settings.yaml'
    _write_config(
        config_path,
        tmp_path / 'history',
        timeframes=['M5'],
        minimum_bars={'M5': 5},
        fetch_page_size=2,
    )
    client = FakeMT5Client([_bar('2026-09-08T10:00:00Z')])
    service = HistoryService(config_path=config_path, mt5_client=client)

    service.fetch_incremental(now=datetime(2026, 9, 8, 12, tzinfo=timezone.utc))

    status = service.get_sync_status()['BTC:M5']
    assert status['state'] == 'insufficient'
    assert status['bars'] == 1
    assert status['source_exhausted'] is True
    assert not (tmp_path / 'history' / 'BTC_M5.csv.ready').exists()


def test_retention_is_bounded_to_minimum_plus_margin(tmp_path):
    config_path = tmp_path / 'settings.yaml'
    _write_config(
        config_path,
        tmp_path / 'history',
        timeframes=['M5'],
        minimum_bars={'M5': 3},
        retention_margin_bars=2,
        fetch_page_size=10,
    )
    bars = [_bar(f'2026-09-08T10:{minute:02d}:00Z') for minute in range(0, 30, 5)]
    service = HistoryService(config_path=config_path, mt5_client=FakeMT5Client(bars))

    service.fetch_incremental(now=datetime(2026, 9, 8, 12, tzinfo=timezone.utc))

    saved = pd.read_csv(tmp_path / 'history' / 'BTC_M5.csv')
    assert len(saved) == 5
    assert saved.iloc[0]['time'].startswith('2026-09-08 10:05')


def test_page_timeout_sets_error_status_without_writing(tmp_path):
    class SlowClient(FakeMT5Client):
        def call(self, operation):
            time.sleep(0.05)
            return operation(self.mt5)

    config_path = tmp_path / 'settings.yaml'
    _write_config(
        config_path,
        tmp_path / 'history',
        timeframes=['M5'],
        minimum_bars={'M5': 1},
        fetch_timeout_seconds=0.001,
    )
    service = HistoryService(
        config_path=config_path,
        mt5_client=SlowClient([_bar('2026-09-08T10:00:00Z')]),
    )

    service.fetch_incremental(now=datetime(2026, 9, 8, 12, tzinfo=timezone.utc))

    status = service.get_sync_status()['BTC:M5']
    assert status['state'] == 'error'
    assert 'timed out' in status['detail']
    assert not (tmp_path / 'history' / 'BTC_M5.csv').exists()


def test_repeated_refresh_does_not_queue_calls_behind_timed_out_request(tmp_path):
    class SlowClient(FakeMT5Client):
        def __init__(self, rates):
            super().__init__(rates)
            self.calls = 0

        def call(self, operation):
            self.calls += 1
            # Keep the first call in flight well beyond status-file fsync
            # variance so this test verifies queueing, not host I/O speed.
            time.sleep(0.5)
            return operation(self.mt5)

    config_path = tmp_path / 'settings.yaml'
    _write_config(
        config_path,
        tmp_path / 'history',
        timeframes=['M5'],
        minimum_bars={'M5': 1},
        fetch_timeout_seconds=0.001,
    )
    client = SlowClient([_bar('2026-09-08T10:00:00Z')])
    service = HistoryService(config_path=config_path, mt5_client=client)

    for _ in range(6):
        service.fetch_incremental(now=datetime(2026, 9, 8, 12, tzinfo=timezone.utc))

    assert client.calls == 1
    assert service.get_sync_status()['BTC:M5']['state'] == 'error'
    assert 'still running' in service.get_sync_status()['BTC:M5']['detail']


def test_timed_out_guarded_read_does_not_block_other_timeframes_or_refresh(tmp_path):
    entered = threading.Event()
    release = threading.Event()
    finished = threading.Event()

    class BlockingMT5(AccountMT5):
        def copy_rates_from_pos(self, *args):
            entered.set()
            assert release.wait(timeout=5)
            return super().copy_rates_from_pos(*args)

    config_path = tmp_path / 'settings.yaml'
    _write_config(
        config_path, tmp_path / 'history', timeframes=['M5', 'M15'],
        minimum_bars={'M5': 1, 'M15': 1}, fetch_timeout_seconds=0.01,
    )
    terminal = BlockingMT5()
    service = HistoryService(config_path=config_path, mt5_client=_account_client(terminal))

    def refresh_twice():
        try:
            for _ in range(2):
                service.fetch_incremental(
                    now=datetime(2026, 9, 8, 12, tzinfo=timezone.utc)
                )
        finally:
            finished.set()

    thread = threading.Thread(target=refresh_twice)
    thread.start()
    try:
        assert entered.wait(timeout=1)
        # The real MT5Client lock is still held by the stalled first read.
        assert finished.wait(timeout=1)
        assert service._inflight_future is not None
        assert not service._inflight_future.done()
        assert all(status['state'] == 'error' for status in service.sync_status.values())
    finally:
        release.set()
        thread.join(timeout=2)
        service._executor.shutdown(wait=True)
        service.close()
    assert len(terminal.requests) == 1


def test_status_publication_failure_does_not_stop_history_worker(tmp_path, monkeypatch):
    config_path = tmp_path / 'settings.yaml'
    _write_config(config_path, tmp_path / 'history')
    service = HistoryService(config_path=str(config_path), mt5_client=FakeMT5Client([]))
    monkeypatch.setattr(
        'service.history.worker.atomic_write_status',
        lambda *_args, **_kwargs: (_ for _ in ()).throw(PermissionError('read only')),
    )
    assert service._publish_status('degraded') is None
    service._executor.shutdown(wait=False)


def test_worker_status_gives_clean_series_ready_while_other_has_unknown_gap(tmp_path):
    """Issue 189: worker status through the gateway gives per-series readiness."""
    from flask import Flask
    from service.gateway.routes.market_data import create_blueprint
    from service.infrastructure.mt5.calendar import UnconfiguredCalendar
    from service.infrastructure.mt5.calendar_composer import CalendarEvidenceComposer
    from service.infrastructure.mt5.mt5_session_calendar import MT5SessionCalendarAdapter
    from service.infrastructure.mt5.quote_session_calendar import (
        QuoteScheduleSessionProvider, QuoteScheduleWindowStore,
    )

    now = datetime(2026, 12, 9, 10, 0, tzinfo=timezone.utc)  # Wed, in session
    # BTC: the 21:00 -> 23:00 gap is before the first schedule observation,
    # so it stays ``unknown``. ETH has no gap.
    rates = {
        'broker-BTC': [_bar('2026-12-08T19:00:00Z'), _bar('2026-12-08T20:00:00Z'),
                       _bar('2026-12-08T21:00:00Z'), _bar('2026-12-08T23:00:00Z'),
                       _bar('2026-12-09T00:00:00Z')],
        'broker-ETH': [_bar('2026-12-09T07:00:00Z'), _bar('2026-12-09T08:00:00Z'),
                       _bar('2026-12-09T09:00:00Z')],
    }

    class PerSymbolMT5(FakeMT5):
        def copy_rates_from_pos(self, symbol, timeframe, position, count):
            self.requests.append((symbol, timeframe, position, count))
            return rates[symbol][position:position + count]

        def copy_rates_range(self, symbol, timeframe, start, end):
            return [row for row in rates[symbol]
                    if start.timestamp() <= row['time'] <= end.timestamp()]

    sessions = [{'weekday': d, 'start': s, 'end': e} for d in range(5)
                for s, e in ((0, 79080), (82800, 86400))]
    schedule = {'state': 'known', 'server': 'Demo', 'timezone': 'UTC',
                'sessions': sessions, 'revision': 'rev-1', 'reason': 'test'}
    provider = QuoteScheduleSessionProvider(
        lambda symbol: schedule, QuoteScheduleWindowStore(tmp_path / 'windows.json'),
        clock=lambda: now, fetch_ttl_seconds=0,
    )
    config = tmp_path / 'settings.yaml'
    _write_config(config, tmp_path / 'history', timeframes=['H1'], minimum_bars={'H1': 2})
    data = yaml.safe_load(config.read_text(encoding='utf-8'))
    data['history_service']['symbols'].append({'name': 'ETH', 'timeframes': ['H1']})
    config.write_text(yaml.safe_dump(data), encoding='utf-8')
    client = FakeMT5Client([])
    client.mt5 = PerSymbolMT5([])
    worker = HistoryService(
        config_path=config, mt5_client=client,
        calendar_adapter=CalendarEvidenceComposer(
            MT5SessionCalendarAdapter(session_provider=provider), UnconfiguredCalendar()),
    )

    worker.fetch_incremental(now=now)

    sync = worker.get_sync_status()
    assert [gap['classification'] for gap in sync['BTC:H1']['gaps']] == ['unknown']
    assert sync['ETH:H1']['gaps'] == []
    app = Flask(__name__)
    payload = {'state': 'degraded', 'fresh': True, 'cache_readiness': sync}
    app.register_blueprint(create_blueprint(
        SimpleNamespace(get=lambda _: None, is_fresh=lambda *_: False), 30,
        SimpleNamespace(get_rates=lambda *args, **kwargs: {}),
        SimpleNamespace(get_symbols=lambda _: []), [], '/missing',
        history_status_reader=lambda *_: payload,
        history_status_path='status.json', history_status_max_age=30,
    ))
    with app.test_client() as http:
        body = http.get('/api/v1/rates/status').get_json()

    # Issue 199: the unknown BTC gap is an annotation; it does not block.
    assert body['ready'] is True
    assert body['history_sessions']['BTC:H1']['gap_summary']['unknown'] == 1
    eth = body['history_sessions']['ETH:H1']
    assert eth['ready'] is True and eth['ready_reasons'] == []
    assert (eth['verified_from'], eth['verified_until']) == (
        '2026-12-09T07:00:00Z', '2026-12-09T09:00:00Z')
    btc = body['history_sessions']['BTC:H1']
    assert btc['ready'] is True
    assert (btc['verified_from'], btc['verified_until']) == (
        '2026-12-08T23:00:00Z', '2026-12-09T00:00:00Z')


def test_retro_prover_sees_fetched_bars_before_gap_classification_and_never_blocks(tmp_path):
    """Issue 190: the proof uses the worker's bars; a failure does not block."""
    from service.infrastructure.mt5.calendar import UnknownCalendar

    rows = [_bar('2026-09-08T10:00:00Z'), _bar('2026-09-08T11:00:00Z')]
    config = tmp_path / 'settings.yaml'
    _write_config(config, tmp_path / 'history', timeframes=['M15'],
                  minimum_bars={'M15': 2})
    calls = []

    class Prover:
        def update(self, symbol, timeframe, frame):
            calls.append((symbol, timeframe, len(frame)))
            raise RuntimeError('proof exploded')

    worker = HistoryService(
        config_path=config, mt5_client=FakeMT5Client(rows), calendar_adapter=UnknownCalendar(),
    )
    worker.retro_prover = Prover()
    worker.fetch_incremental(now=datetime(2026, 9, 8, 12, tzinfo=timezone.utc))

    assert calls == [(worker.mt5_client.resolve('BTC'), 'M15', 2)]
    assert worker.get_sync_status()['BTC:M15']['state'] == 'ready'


class _UnknownGapCalendar:
    """Answers every gap ``unknown`` (revision ``unknown``), as the broker
    exceptions composer does for gaps before the observed window."""

    def __init__(self, gap_revision, current_state, gaps_known=False):
        self.gap_revision = gap_revision
        self.current_state = current_state
        self.gaps_known = gaps_known

    def classify_gap(self, symbol, start, end, timeframe, **options):
        from service.infrastructure.mt5.calendar import CalendarObservation
        if self.gaps_known and start.hour == 21:
            return CalendarObservation('closed', start, end, 'test', self.gap_revision, 'daily_break')
        return CalendarObservation('unknown', start, end, 'test', 'unknown',
                                   'outside_observed_schedule_window')

    def current_session(self, symbol, at=None):
        from datetime import timedelta
        from service.infrastructure.mt5.calendar import CalendarObservation
        at = datetime(2026, 12, 9, 10, 0, tzinfo=timezone.utc)
        return CalendarObservation(self.current_state, at, at + timedelta(seconds=1), 'test',
                                   'rev-now+exc:abc' if self.current_state != 'unknown' else 'unknown',
                                   'current_quote_session')


@pytest.mark.parametrize('current_state,expected', [
    ('open', 'rev-now+exc:abc'),
    ('closed', 'rev-now+exc:abc'),
    ('unknown', 'unknown'),
])
def test_series_with_only_unknown_gaps_names_the_current_schedule(tmp_path, current_state, expected):
    """A series whose gaps are all ``unknown`` takes the current schedule
    revision; ``unknown`` gap answers never contribute a revision."""
    rows = [_bar('2026-12-08T19:00:00Z'), _bar('2026-12-08T20:00:00Z'),
            _bar('2026-12-08T21:00:00Z'), _bar('2026-12-08T23:00:00Z'),
            _bar('2026-12-09T00:00:00Z')]
    config = tmp_path / 'settings.yaml'
    _write_config(config, tmp_path / 'history', timeframes=['H1'], minimum_bars={'H1': 2})
    worker = HistoryService(config_path=config, mt5_client=FakeMT5Client(rows),
                            calendar_adapter=_UnknownGapCalendar('rev-gap', current_state))

    worker.fetch_incremental(now=datetime(2026, 12, 9, 10, 0, tzinfo=timezone.utc))

    status = worker.get_sync_status()['BTC:H1']
    assert [gap['classification'] for gap in status['gaps']] == ['unknown']
    assert status['calendar_revision'] == expected


def test_known_gap_revisions_are_kept_and_unknown_is_not_joined(tmp_path):
    rows = [_bar('2026-12-08T19:00:00Z'), _bar('2026-12-08T20:00:00Z'),
            _bar('2026-12-08T21:00:00Z'), _bar('2026-12-08T23:00:00Z'),
            _bar('2026-12-09T00:00:00Z'), _bar('2026-12-09T02:00:00Z'),
            _bar('2026-12-09T03:00:00Z')]
    config = tmp_path / 'settings.yaml'
    _write_config(config, tmp_path / 'history', timeframes=['H1'], minimum_bars={'H1': 2})
    worker = HistoryService(config_path=config, mt5_client=FakeMT5Client(rows),
                            calendar_adapter=_UnknownGapCalendar('rev-gap', 'open', gaps_known=True))

    worker.fetch_incremental(now=datetime(2026, 12, 9, 10, 0, tzinfo=timezone.utc))

    status = worker.get_sync_status()['BTC:H1']
    # One known gap (21:00) and one unknown gap (00:00 -> 02:00).
    assert sorted(gap['classification'] for gap in status['gaps']) == [
        'expected_session_break', 'unknown']
    assert status['calendar_revision'] == 'rev-gap'
    assert 'unknown' not in status['calendar_revision'].split(',')
