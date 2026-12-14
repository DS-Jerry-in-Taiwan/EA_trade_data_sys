# Quote session exporter

`ExportQuoteSessions.mq5` is a read-only Expert Advisor. Attach it to the
connected Exness terminal after compiling it in MetaEditor. It calls
`SymbolInfoSessionQuote` for every visible symbol once at startup and every 60
seconds after that.

The EA writes one file per symbol in the terminal's `MQL5/Files/QuoteSessions`
directory. It writes a temporary file first and then replaces the published
file, so the reader never consumes a partial export. The file contains the
terminal server name, the broker symbol, a UTC export timestamp, and the
weekly session rows.

The exporter does not call `OrderSend`, `PositionClose`, `Trade`, `Login`, or
any account-changing function. It uses the account already selected by the
terminal.

The Python reader must receive the terminal Files directory as a read-only
mount and set `MT5_QUOTE_SCHEDULE_DIR` to the mounted `QuoteSessions`
directory. Compose derives this mount from `MT5_DATA_DIR`, the same
source that `mt5-server` uses (see `mt5docker/CONFIGURATION.md`). Configure `broker_time.timezone` with the IANA timezone that
represents the terminal server clock before accepting a `known` result. The
reader returns `unknown` when the exporter is absent, stale, malformed, or
from another server.

When the session indexes for a day are exhausted, `SymbolInfoSessionQuote`
returns `false` and sets error 4307. This was observed on the Exness demo
terminal, build 6230, on 2026-12-10. The exporter treats 4307 as the end of the
day. Any other error stops the export, so a partial schedule is never
published.

Compiling with `MetaEditor64.exe /portable /compile` does not reload an EA that
is already attached. Remove the EA from the chart and attach it again after
each compile.

Installation is an operator action in MetaEditor. It is intentionally not
performed by the service deployment because attaching an EA and adding a
volume mount changes the MT5 terminal container.
