# Service configuration

Gateway, Tick Worker, History Worker, and Execution Service load typed public
settings through `service.config.load_settings`. Each composition root passes
the loaded settings to its MT5 client; reconnects reuse those settings instead
of selecting another YAML file.

Set `TRADE_DATA_CONFIG` to a YAML path visible inside the container to choose
an alternate configuration. The legacy `MT5_SETTINGS_PATH` selector remains
supported. Compose passes both selectors to the data and execution services.
Unset or empty selectors use `/app/service/config/settings.yaml` when present,
otherwise the repository configuration beside the loader.

An explicit Python `config_path`, `TRADE_DATA_CONFIG`, and `MT5_SETTINGS_PATH`
must identify the same file when supplied together. Paths are normalized,
including relative paths and symlinks. Conflicts stop startup with a sanitized
error containing selector names only. Do not put credentials in public YAML.

`MT5_CONNECTION_MODE` overrides the YAML connection mode consistently across
the stack. The default is `terminal`: the account selected in the MT5 desktop
is authoritative, and connector construction does not open account profiles.
`managed` is explicit opt-in and loads the configured private profile. Keep
private profiles and API keys outside version control; never copy their values
into diagnostics or issue reports.

The History Worker and Gateway use `history_service.data_path` for CSV
publication and reads. Worker status includes an opaque storage identifier to
detect a configured read/write-root mismatch without exposing paths. History
availability is reported separately from the realtime path.

API containers start once the MT5 container starts, so health and authenticated
queries can return stable unavailable responses during manual login. Their
healthchecks continue to require fresh session readiness; MT5 health requires
authorization, one terminal, and a live RPyC listener. Desktop liveness alone
does not grant API readiness.

`MT5_DATA_DIR` selects the persistent MT5 data directory on the host. The
default is `./MT5_Data`, relative to `mt5docker/compose.yaml`. `mt5-server`
mounts it as the terminal AppData directory. `trade-data-service` mounts its
`MQL5/Files/QuoteSessions` subdirectory read-only at
`/run/trade-data/quote-sessions` (`MT5_QUOTE_SCHEDULE_DIR`). Run every compose
command with the same `MT5_DATA_DIR` as the running `mt5-server`, for example
through `compose_up.sh` and the active profile. Otherwise Data reads the export
from another directory, and the quote schedule is empty or stale.

After changing YAML or process environment, restart the affected services so
each process loads the same version. Configuration is not hot-reloaded.
Preserve persistent MT5 state and execution idempotency storage when recreating
containers. Configuration changes do not authorize order, cancellation, or
position-close probes; deployment verification uses GET requests.

## Select a symbol provider within one MT5 profile

The MT5 profile selects the account. The optional `symbol_routing` block in
the shared service YAML selects the native instruments for that session.
See `service/config/examples/provider-routing.yaml` for the two exact
mappings of the public logical symbol `XAUUSDm`. Use the opaque
`account_session.fingerprint.id` from the intended account's health response.
Include every logical symbol used by either tick or history in the selected
provider table. The resolver validates each native name against that account's
current catalog. A missing name or an account mismatch makes the selection
unavailable.

Change `provider` and assign a new `config_revision` for every routing change,
including rollback. Restart Data (Gateway and both workers) and Execution with
the same YAML. Each process builds its own snapshot. Check both existing
`/api/v1/health` routes for a matching provider, config revision, catalog
digest, mapping digest and opaque account fingerprint. Each process has its own
generation and epoch. A rollout is ready after matching observations and fresh
worker publications. Grants and existing exposure retain their original
instrument and session binding across the rollout.

In selected mode the Execution quote and risk responses keep the TradeBot JSON
contract and include the snapshot in the `X-Symbol-Mapping` response header.
An open Execution position reports the logical symbol in `symbol` when its
native instrument is in the selected table, the same as orders and deals.
A position on an instrument outside the selected table keeps its native name.
The authenticated Data positions route also exposes `broker_symbol` and the
observed session fingerprint. Restarting Execution changes its epoch and
invalidates authorizations bound to the earlier process.

For read-only rollout checks, run `mt5docker/probe_provider_health.py` with
`--data-url` and `--execution-url` ending in `/api/v1`, the expected
`--provider` and `--config-revision`, and an operator-owned `--key-file`.
