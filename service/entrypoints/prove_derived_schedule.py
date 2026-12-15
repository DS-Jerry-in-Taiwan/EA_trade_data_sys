"""Issue 194 bar-shape proof of the 2026 US DST summer schedule (read-only).

Reads M5, M15 and H1 bars with ``copy_rates_range`` through the owner socket
and checks every week of 2026-03-08T07:00Z -> 2026-11-01T06:00Z on its own
with the issue 190 rule (:func:`derived_schedule.week_report`): the current
exported schedule shifted by -3600 s before the DST end, unshifted after.
``control_unshifted_passed`` counts the weeks that the *unshifted* schedule
would pass: a negative control, it must be 0. No write, no trade, no account
data.

It produced ``service/config/calendar/proofs/2026-summer-bar-shape.json`` (the
``series`` part). After deploy, in trade-data-service:

    python3 -m service.entrypoints.prove_derived_schedule > proof-out.json

Before deploy (as for the first proof) copy both files, run, and remove them:

    docker cp service/infrastructure/mt5/derived_schedule.py trade-data-service:/tmp/x194_derived_schedule.py
    docker cp service/entrypoints/prove_derived_schedule.py trade-data-service:/tmp/x194proof.py
    docker exec -w /app trade-data-service python3 /tmp/x194proof.py > proof-out.json
    docker exec trade-data-service rm -f /tmp/x194proof.py /tmp/x194_derived_schedule.py
"""
import importlib.util
import json
import sys
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

UTC = timezone.utc
SERVER = "Exness-MT5Trial5"
SYMBOLS = ("XAUUSDm", "EURUSDm", "GBPUSDm")
VALID_FROM = datetime(2026, 3, 8, 7, tzinfo=UTC)
VALID_UNTIL = datetime(2026, 11, 1, 6, tzinfo=UTC)
SHIFT = -3600
STEPS = {"M5": 300, "M15": 900, "H1": 3600}
CHUNK_DAYS = {"M5": 7, "M15": 21, "H1": 60}
OWNER_SOCKET = "/run/trade-data/mt5-owner.sock"
WINDOWS_PATH = "/run/trade-data/quote-schedule-windows.json"


def _derived_module():
    try:
        from service.infrastructure.mt5 import derived_schedule
        return derived_schedule
    except ImportError:  # before deploy: the copied module
        spec = importlib.util.spec_from_file_location(
            "service.infrastructure.mt5.derived_schedule", "/tmp/x194_derived_schedule.py")
        module = importlib.util.module_from_spec(spec)
        sys.modules[spec.name] = module
        spec.loader.exec_module(module)
        return module


def _iso(value):
    return value.strftime("%Y-%m-%dT%H:%M:%SZ")


def main():
    sys.path.insert(0, "/app")
    import pandas as pd
    from service.config import load_settings
    from service.infrastructure.mt5.owner_client import OwnerClient
    from service.infrastructure.mt5.retro_schedule import (
        bars_digest, latest_transition, merged_sessions, tzdata_version)
    from service.infrastructure.mt5.terminal_quote_schedule import read_terminal_quote_schedule

    ds = _derived_module()
    settings = load_settings()
    tz_name = settings.broker_time.documented_timezone
    with open(WINDOWS_PATH, encoding="utf-8") as handle:
        windows = json.load(handle)
    client = OwnerClient(OWNER_SOCKET, settings=settings, timeout_seconds=60)
    out = {"tzdata": tzdata_version(),
           "transition_until": str(latest_transition(VALID_UNTIL)),
           "transition_from": str(latest_transition(VALID_UNTIL - timedelta(seconds=1))),
           "revisions": {}, "series": {}}
    lo, hi = int(VALID_FROM.timestamp()), int(VALID_UNTIL.timestamp())
    for symbol in SYMBOLS:
        schedule = read_terminal_quote_schedule(symbol, SERVER, tz_name)
        stored = (windows.get(f"{SERVER}|{symbol}") or [{}])[-1].get("revision")
        out["revisions"][symbol] = {"export": schedule["revision"], "store": stored,
                                    "state": schedule["state"]}
        zone = ZoneInfo(tz_name)
        derived = ds.piecewise_sessions(VALID_FROM, VALID_UNTIL, schedule["sessions"], zone,
                                        SHIFT, VALID_UNTIL)
        control = merged_sessions(VALID_FROM - timedelta(days=1), VALID_UNTIL + timedelta(days=1),
                                  schedule["sessions"], zone)
        for timeframe, step in STEPS.items():
            rows = []
            lower, end = VALID_FROM - timedelta(days=3), VALID_UNTIL + timedelta(days=3)
            while lower < end:
                upper = min(lower + timedelta(days=CHUNK_DAYS[timeframe]), end)
                rows.extend(client.call(
                    lambda mt5, a=lower, b=upper: mt5.copy_rates_range(symbol, timeframe, a, b)) or [])
                lower = upper
            frame = pd.DataFrame(rows).drop_duplicates("time").sort_values("time")
            times = frame["time"].astype("int64").to_numpy()
            frame["time"] = pd.to_datetime(frame["time"], unit="s", utc=True)
            summary = ds.summarize(ds.week_report(times, step, derived, lo, hi))
            control_passed = sum(r["passed"] for r in ds.week_report(times, step, control, lo, hi))
            digest = bars_digest(frame, lo - step, hi + 86400)
            proof_id = ds.derived_proof_id(
                series=f"{symbol}|{timeframe}", base_revision=schedule["revision"], shift_seconds=SHIFT,
                proven_from=_iso(VALID_FROM), proven_until=_iso(VALID_UNTIL),
                failed_weeks=summary["failed_weeks"], bars_digest=digest)
            out["series"][f"{symbol}|{timeframe}"] = {
                "bars": len(frame), "summary": summary, "control_unshifted_passed": control_passed,
                "bars_digest": digest, "proof_id": proof_id}
    print(json.dumps(out, indent=1))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
