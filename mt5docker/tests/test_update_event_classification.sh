#!/usr/bin/env bash
set -Eeuo pipefail
ROOT="$(CDPATH='' cd -- "$(dirname -- "$0")/../.." && pwd)"
TMP="$(mktemp -d)"
trap 'rm -rf "$TMP"' EXIT
export PROC_ROOT="$TMP/proc" MT5_LOG_ROOT="$TMP/logs"
mkdir -p "$PROC_ROOT" "$MT5_LOG_ROOT"
. "$ROOT/mt5docker/terminal_lifecycle.sh"
LOG="$MT5_LOG_ROOT/20261009.log"
SNAPSHOT="$TMP/baseline"
fail() { echo "FAIL: $*" >&2; exit 1; }
append() { printf '%s\r\n' "$1" | iconv -f UTF-8 -t UTF-16LE >> "$LOG"; }
reset_journal() {
    : > "$LOG"
    snapshot_terminal_logs "$MT5_LOG_ROOT" "$SNAPSHOT"
    append 'Terminal MetaTrader5 build 5320 started'
    append 'account authorized on synthetic-source'
}
for passive in \
    'LiveUpdate new version 6230 is available' \
    'LiveUpdate start downloading new version' \
    'LiveUpdate downloading update payload' \
    'LiveUpdate download completed successfully' \
    'LiveUpdate checking for updates' \
    'LiveUpdate no new updates available'; do
    reset_journal
    append "$passive"
    if terminal_update_pending "$SNAPSHOT"; then fail 'passive event blocks health'; fi
    terminal_journal_authorized "$SNAPSHOT" || fail 'passive event revokes authorization'
    log_has_new_authorized_marker "$SNAPSHOT" "$LOG" || fail 'passive event revokes per-log authorization'
done
for blocking in \
    'LiveUpdate update required' \
    'LiveUpdate installing downloaded update' \
    'LiveUpdate download completed; restart required' \
    'LiveUpdate start synthetic/liveupdate/terminal64.exe /update' \
    'LiveUpdate starting terminal64.exe after download' \
    'LiveUpdate entered update prompt' \
    'LiveUpdate download failed' \
    'LiveUpdate unknown phase' \
    'update in progress' \
    'updating current terminal'; do
    reset_journal
    append "$blocking"
    terminal_update_pending "$SNAPSHOT" || fail 'blocking event accepted'
    if terminal_journal_authorized "$SNAPSHOT"; then fail 'blocking event leaves authorization valid'; fi
    if log_has_new_authorized_marker "$SNAPSHOT" "$LOG"; then fail 'blocking event leaves per-log authorization valid'; fi
    append 'LiveUpdate download completed successfully'
    terminal_update_pending "$SNAPSHOT" || fail 'passive completion erased blocking event'
    append 'account authorized on synthetic-source'
    terminal_update_pending "$SNAPSHOT" || fail 'authorization erased blocking event'
    append 'Terminal MetaTrader5 build 6230 started'
    if terminal_update_pending "$SNAPSHOT"; then fail 'normal startup did not clear old blocking event'; fi
done
reset_journal
mkdir -p "$PROC_ROOT/999"
printf '%s\0' terminal64.exe /update > "$PROC_ROOT/999/cmdline"
append 'LiveUpdate download completed successfully'
terminal_update_pending "$SNAPSHOT" || fail 'updater process accepted'
terminal_update_pending "$TMP/missing.snapshot" || fail 'missing snapshot accepted'
rm -rf "$PROC_ROOT/999"

# Issue 184: MetaEditor writes logs/metaeditor.log when an EA is compiled.
# It is not a terminal journal and must not make the journal order
# unprovable (which reads as "update pending" and fails health forever).
reset_journal
printf '%s\r\n' '0	2026.12.10 13:47:22.837	Compile	MQL5\Experts\ExportQuoteSessions.mq5 - 0 errors' |
    iconv -f UTF-8 -t UTF-16LE >> "$MT5_LOG_ROOT/metaeditor.log"
if terminal_update_pending "$SNAPSHOT"; then fail 'MetaEditor compile log blocks health'; fi
terminal_journal_authorized "$SNAPSHOT" || fail 'MetaEditor compile log revokes authorization'
append 'LiveUpdate update required'
terminal_update_pending "$SNAPSHOT" || fail 'MetaEditor log hid a blocking journal event'
# Two changed non-daily terminal streams still cannot prove ordering.
reset_journal
printf '%s\r\n' 'Terminal MetaTrader5 build 5320 started' | iconv -f UTF-8 -t UTF-16LE >> "$MT5_LOG_ROOT/other-terminal.log"
printf '%s\r\n' 'x' | iconv -f UTF-8 -t UTF-16LE >> "$MT5_LOG_ROOT/terminal.log"
terminal_update_pending "$SNAPSHOT" || fail 'ambiguous non-daily journals accepted'
rm -f "$MT5_LOG_ROOT/other-terminal.log" "$MT5_LOG_ROOT/terminal.log" "$MT5_LOG_ROOT/metaeditor.log"

# Issue 184: LiveUpdate stages a new terminal payload and logs it as saved.
# Nothing is installed until the next terminal start, so health stays green,
# but terminal_staged_build must report the waiting build.
STAGED_DIR='C:\users\root\AppData\Roaming\MetaQuotes\Terminal\124CFC49C4EF6B9D57921F9AA18CE64E\liveupdate'
staged_line() { printf '%s\t0\t15:15:55.567\tLiveUpdate\t%s\n' ME "'$STAGED_DIR\\$1' saved"; }
reset_journal
if terminal_staged_build "$SNAPSHOT" >/dev/null; then fail 'staged build reported without a saved payload'; fi
append $'HP\t0\t15:15:40.690\tLiveUpdate\tnew version build 6380 (IDE: 6380, Tester: 6380) is available'
append $'DL\t0\t15:15:49.965\tLiveUpdate\tdownloaded successfully'
append "$(staged_line mt5clw64.6380)"
append $'MJ\t0\t15:15:53.040\tLiveUpdate\t\x27mt5clwide64\x27 downloaded and updated (29677 kb)'
append "$(staged_line mt5clw64.6410)"
if terminal_update_pending "$SNAPSHOT"; then fail 'staged payload blocks health'; fi
terminal_journal_authorized "$SNAPSHOT" || fail 'staged payload revokes authorization'
log_has_new_authorized_marker "$SNAPSHOT" "$LOG" || fail 'staged payload revokes per-log authorization'
[ "$(terminal_staged_build "$SNAPSHOT")" = 6410 ] || fail 'staged build is not the latest saved payload'
append 'LiveUpdate start synthetic/liveupdate/terminal64.exe /update'
terminal_update_pending "$SNAPSHOT" || fail 'updater launch after staged payload accepted'
reset_journal
append "$(staged_line mt5clw64.6410)"
append 'LiveUpdate update required'
terminal_update_pending "$SNAPSHOT" || fail 'required update after staged payload accepted'
reset_journal
append 'LiveUpdate update required'
append "$(staged_line mt5clw64.6410)"
terminal_update_pending "$SNAPSHOT" || fail 'staged payload erased an earlier blocking event'
append 'Terminal MetaTrader5 build 6410 started'
if terminal_update_pending "$SNAPSHOT"; then fail 'startup did not clear the staged payload'; fi
if terminal_staged_build "$SNAPSHOT" >/dev/null; then fail 'startup did not clear the staged build'; fi
for unknown in \
    "$(staged_line terminal64.exe)" \
    "$(staged_line mt5clw64.6410.tmp)" \
    "$(staged_line mt5clw64.6410) restart required" \
    "$(staged_line mt5clw64.6410) failed" \
    $'ME\t0\t15:15:55.567\tLiveUpdate\t\x27C:\\temp\\mt5clw64.6410\x27 saved'; do
    reset_journal
    append "$unknown"
    terminal_update_pending "$SNAPSHOT" || fail "unrecognized saved line accepted: $unknown"
done
# The probe reports the staged build and still exits 0 after all checks.
HEALTH="$ROOT/mt5docker/healthcheck.sh"
grep -q 'terminal_staged_build' "$HEALTH" || fail 'healthcheck does not report the staged build'
[ "$(tail -1 "$HEALTH")" = 'exit 0' ] || fail 'healthcheck staged-build report can change the exit status'
echo 'update event classification tests passed (passive, blocking, ordering, updater, missing snapshot, metaeditor log, staged payload)'
