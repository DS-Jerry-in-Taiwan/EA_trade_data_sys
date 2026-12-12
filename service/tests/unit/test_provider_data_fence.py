import json
from datetime import datetime, timezone

import pandas as pd
import pytest

from service.gateway.routes.market_data import create_blueprint
from service.history.repository import (
    HistoryNotReadyError, HistoryRepository, history_storage_id,
)
from service.infrastructure.ipc.tick_protocol import TickPublisher
from service.realtime.consumer import TickConsumer


def _identity(provider='native-a', revision='r1', mapping='map-a'):
    return {
        'session_fingerprint': 'opaque-session', 'session_generation': 4,
        'session_epoch': 'tick-epoch', 'provider': provider,
        'config_revision': revision, 'mapping_digest': mapping,
        'catalog_digest': 'catalog-a',
    }


def _tick(**identity):
    return {
        'version': 1, 'type': 'tick', 'symbol': 'XAUUSDm', 'bid': 1.0,
        'ask': 2.0, 'last': 1.5, 'volume': 3.0, 'source_time': None,
        'received_at': datetime.now(timezone.utc).isoformat(), **identity,
    }


def test_tick_replay_and_get_are_fenced_by_provider_revision(tmp_path):
    first = _tick(**_identity())
    selection = {key: first[key] for key in ("provider", "config_revision", "session_fingerprint")}
    consumer = TickConsumer(str(tmp_path / 'ticks.sock'), expected_provider_selection=selection)
    consumer._accept_line(json.dumps(first).encode())
    assert consumer.get('XAUUSDm') == first

    second = _tick(**_identity(provider='native-b', revision='r2', mapping='map-b'))
    consumer._accept_line(json.dumps(second).encode())
    assert consumer.get('XAUUSDm') is None

    rolled_back = TickConsumer(str(tmp_path / 'ticks.sock'))
    rolled_back._accept_line(json.dumps(second).encode())
    assert rolled_back.get('XAUUSDm') is None

    class History:
        def get_rates(self, *args, **kwargs):
            return {'error_response': {'error': 'Market data not ready'}, 'status': 503}

    class Account:
        pass

    class Status:
        pass

    blueprint = create_blueprint(
        consumer, 60, History(), Account(), [], '', provider_selection={
            'provider': 'native-a', 'config_revision': 'r1',
            'session_fingerprint': 'opaque-session',
        },
    )
    from flask import Flask
    app = Flask(__name__)
    app.register_blueprint(blueprint)
    response = app.test_client().get('/api/v1/ticks/XAUUSDm')
    assert response.status_code == 404


def test_tick_protocol_rejects_partial_explicit_identity():
    event = _tick(**_identity())
    del event['mapping_digest']
    with pytest.raises(ValueError, match='provider identity'):
        TickPublisher._encode_event(event)


def test_history_read_rejects_old_revision_and_missing_explicit_identity(tmp_path):
    data_path = tmp_path / 'history'
    data_path.mkdir()
    filepath = data_path / 'XAUUSDm_M5.csv'
    pd.DataFrame([{
        'time': '2026-01-01T00:00:00Z', 'open': 1, 'high': 1, 'low': 1,
        'close': 1, 'tick_volume': 1, 'source_symbol': 'XAUUSDm',
    }]).to_csv(filepath, index=False)
    (data_path / 'XAUUSDm_M5.csv.ready').write_text('XAUUSDm')
    manifest = {
        'provenance_id': 'p', 'session_epoch': 'p', 'publication_version': 1,
        'source_symbol': 'XAUUSDm', **_identity(provider='native-b', revision='r2', mapping='map-b'),
    }
    (data_path / 'XAUUSDm_M5.csv.ready.meta').write_text(json.dumps(manifest))
    status = {
        'fresh': True, 'storage_id': history_storage_id(str(data_path)),
        'provenance_id': 'p', 'session_epoch': 'p', 'session_generation': 4,
        **_identity(provider='native-b', revision='r2', mapping='map-b'),
        'cache_readiness': {'XAUUSDm:M5': {
            'state': 'ready', 'publication_version': 1, 'provenance_id': 'p',
            **_identity(provider='native-b', revision='r2', mapping='map-b'),
        }},
    }
    expected = _identity(provider='native-b', revision='r2', mapping='map-b')
    repository = HistoryRepository(
        str(data_path), publication_status=lambda: status,
        expected_provider_selection={
            'provider': 'native-b', 'config_revision': 'r2',
            'session_fingerprint': 'opaque-session',
        },
        expected_provider_evidence=lambda: expected,
    )
    dataframe, source = repository.read('XAUUSDm', 'M5')
    assert len(dataframe) == 1
    assert source == 'XAUUSDm'

    # A config table drift must fail even if provider and revision are unchanged.
    status['mapping_digest'] = 'different-table-digest'
    with pytest.raises(HistoryNotReadyError):
        repository.read('XAUUSDm', 'M5')
    status.pop('mapping_digest')
    with pytest.raises(HistoryNotReadyError):
        repository.read('XAUUSDm', 'M5')


def test_rates_status_exposes_matching_provider_evidence():
    from flask import Flask

    identity = _identity(provider='native-b', revision='r2', mapping='map-b')
    item = {
        'state': 'ready', 'logical_symbol': 'XAUUSDm', 'source_symbol': 'XAUUSD247m',
        'timeframe': 'M5', 'bars': 10, 'minimum_bars': 1,
        'source_exhausted': False, 'session_generation': 4,
        'session_state': 'open', 'provenance_id': 'history-process',
        'calendar_revision': 'calendar-1', 'effective_from': None,
        'effective_until': None, 'gaps': [],
        'provider': identity['provider'], 'config_revision': identity['config_revision'],
        'mapping_digest': identity['mapping_digest'], 'catalog_digest': identity['catalog_digest'],
        'session_fingerprint': identity['session_fingerprint'],
    }
    payload = {
        'fresh': True, 'state': 'healthy', 'updated_at': '2026-01-01T00:00:00+00:00',
        'age_seconds': 0, **identity,
        'cache_readiness': {'XAUUSDm:M5': item},
    }

    class Consumer:
        pass

    class History:
        pass

    class Account:
        pass

    from service.gateway.routes.market_data import create_blueprint
    app = Flask(__name__)
    app.register_blueprint(create_blueprint(
        Consumer(), 5, History(), Account(), [], '',
        history_status_reader=lambda *_: payload,
        history_status_path='synthetic', history_status_max_age=5,
        provider_selection={key: identity[key] for key in (
            'provider', 'config_revision', 'session_fingerprint')},
        provider_evidence_reader=lambda: {
            key: identity[key] for key in (
                'provider', 'config_revision', 'mapping_digest', 'catalog_digest',
                'session_fingerprint')
        },
    ))
    response = app.test_client().get('/api/v1/rates/status')
    assert response.status_code == 200
    result = response.get_json()
    assert result['ready'] is True
    assert result['mapping_digest'] == 'map-b'
