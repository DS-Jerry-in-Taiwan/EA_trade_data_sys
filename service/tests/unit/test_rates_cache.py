"""The /rates read path reuses a parsed and validated publication.

The repository returns the same frame object until the published file,
marker or manifest changes.  The query service validates that frame once and
checks for a forming bar on every request.
"""
import os

import pandas as pd

from service.history.query_service import HistoryQueryService
from service.history.repository import HistoryRepository

START = 1_700_000_100  # aligned to 300 seconds
SOURCE = 'XAUUSDm'


def _publish(directory, bars, source=SOURCE, close_offset=0.0):
    path = directory / 'XAUUSDm_M5.csv'
    rows = [{
        'time': START + index * 300,
        'open': 2000.0 + index,
        'high': 2001.0 + index,
        'low': 1999.0 + index,
        'close': 2000.5 + index + close_offset,
        'tick_volume': 10 + index,
        'source_symbol': source,
    } for index in range(bars)]
    staging = directory / 'staging.csv'
    pd.DataFrame(rows).to_csv(staging, index=False)
    os.replace(staging, path)
    (directory / 'XAUUSDm_M5.csv.ready').write_text(source, encoding='utf-8')
    return path


def _late_clock():
    return pd.Timestamp('2030-01-01', tz='UTC')


def test_unchanged_publication_returns_the_same_frame(tmp_path):
    _publish(tmp_path, 20)
    repository = HistoryRepository(str(tmp_path))

    first, source = repository.read('XAUUSDm', 'M5')
    second, _ = repository.read('XAUUSDm', 'M5')

    assert source == SOURCE
    assert second is first
    assert len(first) == 20


def test_replaced_file_is_read_again(tmp_path):
    _publish(tmp_path, 20)
    repository = HistoryRepository(str(tmp_path))
    first, _ = repository.read('XAUUSDm', 'M5')

    _publish(tmp_path, 21)
    second, _ = repository.read('XAUUSDm', 'M5')

    assert second is not first
    assert len(second) == 21


def test_same_bytes_with_a_new_inode_are_read_again(tmp_path):
    path = _publish(tmp_path, 20)
    repository = HistoryRepository(str(tmp_path))
    first, _ = repository.read('XAUUSDm', 'M5')

    copy_path = tmp_path / 'copy.csv'
    copy_path.write_bytes(path.read_bytes())
    os.replace(copy_path, path)
    second, _ = repository.read('XAUUSDm', 'M5')

    assert second is not first
    pd.testing.assert_frame_equal(second, first)


def test_changed_marker_is_read_again(tmp_path):
    _publish(tmp_path, 20)
    repository = HistoryRepository(str(tmp_path))
    first, _ = repository.read('XAUUSDm', 'M5')

    (tmp_path / 'XAUUSDm_M5.csv.ready').write_text('OTHER', encoding='utf-8')
    second, source = repository.read('XAUUSDm', 'M5')

    assert source == 'OTHER'
    assert second is not first


def test_repeated_requests_validate_the_publication_once(tmp_path, monkeypatch):
    _publish(tmp_path, 40)
    service = HistoryQueryService(HistoryRepository(str(tmp_path)), now=_late_clock)
    calls = []
    original = service._validate_publication

    def counting(*args):
        calls.append(args)
        return original(*args)

    monkeypatch.setattr(service, '_validate_publication', counting)

    results = [service.get_rates('XAUUSDm', 'M5', limit=limit)
               for limit in ('5', '20', None, '5')]

    assert len(calls) == 1
    assert [len(result['data']) for result in results] == [5, 20, 40, 5]
    assert results[0] == results[3]


def test_cached_response_matches_an_uncached_service(tmp_path):
    _publish(tmp_path, 40)
    cached = HistoryQueryService(HistoryRepository(str(tmp_path)), now=_late_clock)
    cached.get_rates('XAUUSDm', 'M5', limit='10')

    for kwargs in ({'limit': '10'}, {'limit': None},
                   {'start_time': '2023-11-14T22:30:00Z', 'limit': '3'}):
        fresh = HistoryQueryService(HistoryRepository(str(tmp_path)), now=_late_clock)
        assert cached.get_rates('XAUUSDm', 'M5', **kwargs) == fresh.get_rates(
            'XAUUSDm', 'M5', **kwargs)


def test_new_publication_is_validated_again(tmp_path):
    _publish(tmp_path, 20)
    service = HistoryQueryService(HistoryRepository(str(tmp_path)), now=_late_clock)
    assert len(service.get_rates('XAUUSDm', 'M5')['data']) == 20

    _publish(tmp_path, 21)

    assert len(service.get_rates('XAUUSDm', 'M5')['data']) == 21


def test_forming_bar_is_checked_on_every_request(tmp_path):
    _publish(tmp_path, 20)
    last_close = pd.Timestamp(START + 20 * 300, unit='s', tz='UTC')
    clock = {'now': last_close}
    service = HistoryQueryService(HistoryRepository(str(tmp_path)),
                                  now=lambda: clock['now'])

    assert service.get_rates('XAUUSDm', 'M5')['status'] == 200

    clock['now'] = last_close - pd.Timedelta(seconds=1)
    forming = service.get_rates('XAUUSDm', 'M5')

    assert forming['status'] == 422
    assert 'forming' in forming['error_response']['detail']

    clock['now'] = last_close
    assert service.get_rates('XAUUSDm', 'M5')['status'] == 200


def test_cached_validation_error_is_returned_as_a_new_copy(tmp_path):
    _publish(tmp_path, 20, close_offset=5.0)  # close above high on every bar
    service = HistoryQueryService(HistoryRepository(str(tmp_path)), now=_late_clock)

    first = service.get_rates('XAUUSDm', 'M5')
    first['error_response']['detail'] = 'changed by a caller'
    second = service.get_rates('XAUUSDm', 'M5')

    assert second['status'] == 422
    assert second['error_response']['detail'] == 'CSV contains invalid time or OHLCV values'
