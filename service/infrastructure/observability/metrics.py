"""Prometheus instruments shared by the trade-data application processes."""

from prometheus_client import Gauge, Histogram, Counter, generate_latest

mt5_tick_bid = Gauge('mt5_tick_bid', 'Current bid price', ['symbol'])
mt5_tick_ask = Gauge('mt5_tick_ask', 'Current ask price', ['symbol'])
mt5_last_tick_timestamp = Gauge('mt5_last_tick_timestamp', 'Last tick unix timestamp', ['symbol'])
mt5_connected = Gauge('mt5_connected', 'MT5 connection status (1=connected)')

mt5_account_balance = Gauge('mt5_account_balance', 'Account balance')
mt5_account_equity = Gauge('mt5_account_equity', 'Account equity')
service_uptime_seconds = Gauge('service_uptime_seconds', 'Seconds since service started')
component_state = Gauge(
    'trade_data_component_state',
    'Component state (1 when the labelled state is current)',
    ['component', 'state'],
)
gateway_ready = Gauge('trade_data_gateway_ready', 'Gateway critical-path readiness')
tick_ipc_connected = Gauge('trade_data_tick_ipc_connected', 'Gateway Tick IPC connection')
fresh_tick_symbols = Gauge('trade_data_fresh_tick_symbols', 'Number of fresh configured Tick symbols')
component_status_age_seconds = Gauge(
    'trade_data_component_status_age_seconds', 'Age of component status publication', ['component']
)

api_requests_total = Counter('api_requests_total', 'Total HTTP requests', ['method', 'endpoint', 'status'])
api_request_duration_seconds = Histogram('api_request_duration_seconds', 'Request duration', ['method', 'endpoint'])
mt5_deal_mapping_errors_total = Counter(
    'mt5_deal_mapping_errors_total',
    'Total MT5 historical deals rejected during contract mapping',
)
# Issue 199: gap monitoring. A gap is an annotation and an alert; it never
# changes readiness. The history worker counts each new gap that is not an
# expected session break once; the gateway exports the current gap counts
# per series and classification from the published cache metadata.
history_gap_alerts_total = Counter(
    'trade_data_history_gap_alerts_total',
    'New history gaps that are not expected session breaks (each reported once)',
    ['symbol', 'timeframe', 'classification'],
)
history_gaps = Gauge(
    'trade_data_history_gaps',
    'Current history gaps per series and classification',
    ['series', 'classification'],
)
