# Broker exceptions file (issue 191)

`broker-exceptions.yaml` lists broker **exceptions only**: holidays, early
closes and late opens. The weekly schedule comes from MT5. The history worker
uses this file to mark a holiday gap as `expected_session_break`.

The file is maintained by the operator. A pull request approval is the
sign-off.

## Rules

- Times are UTC instants, written as quoted strings: `"2026-12-24T19:00:00Z"`.
  Do not write local times. Do not write recurring rules ("every Christmas").
- Every exception cites at least one saved broker notice (decision D1, D3).
- Add entries only for future dates that have a broker notice. Past dates
  without a saved notice stay `cache_backfill_gap` (decision D2).
- `coverage.until` is at most 60 days after today (decision D4). The file
  claims nothing outside `coverage`. Roll `coverage.until` forward in a PR.
  When the file expires, gaps keep the MT5 answer and the revision shows
  `exc:out-of-coverage`.
- `symbols` are the logical names from `settings.yaml` (`XAUUSDm`, `EURUSDm`,
  `GBPUSDm`, `BTC`). An entry applies only to the symbols it lists.
- Two entries of one symbol must not overlap.

## Fail-closed behaviour

The whole file is invalid when any of these is true. Then every gap that
depends on it is `unknown`, and `current_session` gives no answer:

- the file is missing, is not valid YAML, or has an unknown key;
- the file sha256 is not the `sha256` in `settings.yaml`;
- an interval is empty or reversed, or lies outside `coverage`;
- two intervals of one symbol overlap;
- an entry has no `evidence`, no `approved_by` or no `approved_at`;
- a notice copy is missing, is not a file inside `notices/`, or does not match
  `copy_sha256`;
- `coverage.until` is more than 60 days ahead;
- the `server` is not the server of the MT5 schedule.

An exception never changes an MT5 `unknown` answer and never re-opens a
weekly break. A gap is `closed` by an exception only when the weekly breaks
and the exceptions together cover **every** missing bar. A partial cover
stays `cache_backfill_gap`.

## How to add an exception

1. Save a copy of the broker notice in `notices/`. Use text or a screenshot.
   Example: `notices/2026-12-24-exness-christmas.txt`.
2. Get its sha256:

   ```bash
   sha256sum service/config/calendar/notices/2026-12-24-exness-christmas.txt
   ```

3. Add the entry. Example (synthetic values, not a real notice):

   ```yaml
   exceptions:
     - id: 2026-12-24-christmas-eve-xau
       symbols: [XAUUSDm]
       kind: early_close          # closure | early_close | late_open
       closed_from: "2026-12-24T19:00:00Z"
       closed_until: "2026-12-24T23:00:00Z"
       evidence:
         - type: broker_notice
           ref: "Exness notice: Trading hours for Christmas 2026"
           captured_at: "2026-12-18"
           copy: notices/2026-12-24-exness-christmas.txt
           copy_sha256: "<sha256 from step 2>"
       approved_by: "<operator>"
       approved_at: "2026-12-18"
       note: "optional free text"
   ```

   `closed_from` / `closed_until` is the time with no quotes. It may touch
   the daily break: the weekly break and the exception are joined.

4. Get the new file sha256 and put it in `settings.yaml`:

   ```bash
   sha256sum service/config/calendar/broker-exceptions.yaml
   ```

   ```yaml
   history_service:
     calendar:
       enabled: true
       kind: broker_exceptions
       path: calendar/broker-exceptions.yaml
       sha256: <new sha256>
   ```

5. Check the file before you open the PR:

   ```bash
   python3 -m service.infrastructure.mt5.broker_exceptions
   ```

6. Open a PR. After merge and deploy, the gap shows
   `classification: expected_session_break` and its calendar evidence has
   `reason: holiday:<id>` and revision `<mt5 revision>+exc:<sha[:12]>`.

## Derived revisions (issue 194, not active)

The file may also hold `derived_revisions` entries: an operator-attested
schedule revision for a past period (for example the summer schedule, the
observed revision shifted by -1 h). The loader validates their shape. A
malformed entry makes the file invalid. The classifier does not use them yet.

```yaml
derived_revisions:
  - id: 2026-summer-xau
    kind: derived_revision
    symbols: [XAUUSDm]
    base_revision: "<observed MT5 revision>"
    shift_seconds: -3600
    valid_from: "2026-03-08T07:00:00Z"
    valid_until: "2026-11-01T06:00:00Z"
    tzdata: {zone: America/New_York, version: "2026a"}
    evidence:
      - type: bar_shape_proof
        series: XAUUSDm|H1
        proof_id: "<proof id from issue 190>"
        bars_digest: "sha256:<digest>"
    approved_by: "<operator>"
    approved_at: "<YYYY-MM-DD>"
```
