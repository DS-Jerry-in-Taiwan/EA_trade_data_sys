"""Composition root and executable entrypoint for the public Gateway."""

import atexit
import os
import signal

from service.config import load_settings, resolve_config_path
from service.gateway.app import GatewayContext, create_app
from service.history.query_service import HistoryQueryService
from service.history.repository import HistoryRepository, history_storage_id
from service.infrastructure.ipc.tick_protocol import DEFAULT_SOCKET_PATH
from service.infrastructure.mt5.client_factory import build_mt5_client
from service.infrastructure.mt5.evidence import EvidenceStore
from service.infrastructure.mt5.mapping_evidence import observe_provider_mapping
from service.infrastructure.observability import metrics
from service.infrastructure.status.component_status import read_status
from service.realtime.consumer import TickConsumer
from service.trade_query.account_service import AccountService


def _config_path():
    return str(resolve_config_path())


def build_gateway(config_path=None):
    settings = load_settings(config_path)
    tick_cfg, history_cfg = settings.tick_service, settings.history_service
    tick_interval = tick_cfg.update_interval_seconds
    history_interval = history_cfg.update_interval_seconds
    client = build_mt5_client(settings=settings, symbol_aliases=settings.symbol_aliases)
    account_service = AccountService(settings=settings, mt5_client=client)
    provider_selection = (
        {
            'provider': settings.symbol_routing.provider,
            'config_revision': settings.symbol_routing.config_revision,
            'session_fingerprint': settings.symbol_routing.session_fingerprint,
        } if settings.symbol_routing is not None else None
    )
    def provider_evidence():
        snapshot = client.published_mapping
        if settings.symbol_routing is None or snapshot is None or not snapshot.ready:
            return None
        return {
            'provider': snapshot.provider,
            'config_revision': snapshot.config_revision,
            'mapping_digest': snapshot.mapping_digest,
            'catalog_digest': snapshot.catalog_digest,
            'session_fingerprint': snapshot.session_fingerprint,
        }
    consumer = TickConsumer(
        tick_cfg.socket_path or DEFAULT_SOCKET_PATH,
        expected_provider_selection=provider_selection,
    )
    context = GatewayContext(
        tick_consumer=consumer,
        history_query_service=HistoryQueryService(HistoryRepository(
            history_cfg.data_path,
            publication_status=lambda: read_status(
                history_cfg.status_path, max(history_interval * 3, 30)
            ),
            expected_provider_selection=provider_selection,
            expected_provider_evidence=(
                provider_evidence if settings.symbol_routing is not None else None
            ),
        )),
        account_service=account_service,
        metrics=metrics,
        status_reader=read_status,
        config_loader=lambda: settings,
        tick_symbols=list(tick_cfg.symbols),
        symbol_names=[item.name for item in history_cfg.symbols],
        tick_max_age=float(tick_cfg.max_age_seconds or max(tick_interval * 2, 5)),
        tick_status_path=tick_cfg.status_path,
        tick_status_max_age=float(
            tick_cfg.status_max_age_seconds or max(tick_interval * 2, 5)
        ),
        history_status_path=history_cfg.status_path,
        history_status_max_age=float(max(history_interval * 3, 30)),
        history_storage_id=history_storage_id(history_cfg.data_path),
        provider_selection=provider_selection,
        provider_health_reader=lambda session, epoch: observe_provider_mapping(
            "data", client, session, epoch
        ),
        provider_evidence_reader=(
            provider_evidence if settings.symbol_routing is not None else None
        ),
        evidence_reader=EvidenceStore(
            os.environ.get("MT5_EVIDENCE_PATH", "/run/trade-data/mt5-evidence.json")
        ),
    )
    return create_app(context), client


gateway, mt5_client = build_gateway()
app, socketio = gateway.app, gateway.socketio
tick_consumer = gateway.context.tick_consumer
history_query_svc = gateway.context.history_query_service
account_svc = gateway.context.account_service
atexit.register(tick_consumer.stop)
atexit.register(mt5_client.shutdown)


def _handle_shutdown_signal(signum, _frame):
    raise SystemExit(128 + signum)


def run_gateway():
    tick_consumer.start()
    try:
        settings = gateway.context.config_loader()
        socketio.run(app, host=settings.api_gateway.host,
                     port=settings.api_gateway.port,
                     allow_unsafe_werkzeug=True)
    finally:
        try:
            tick_consumer.stop()
        finally:
            mt5_client.shutdown()


def main():
    signal.signal(signal.SIGTERM, _handle_shutdown_signal)
    signal.signal(signal.SIGINT, _handle_shutdown_signal)
    run_gateway()


if __name__ == "__main__":
    main()
