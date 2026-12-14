"""Retroactive validity windows for an observed quote schedule (issue 190).

The MT5 exporter publishes only the *current* weekly schedule, so a revision
is evidence only from the moment it was first observed (``first_seen``).
Before that moment the history bars themselves can show that the same
schedule held: every scheduled break leaves the same gap shape. This module
turns that shape into a bounded, checkable proof.

A retroactive window ``[B, F)`` for revision ``R`` of one series
``(server, symbol, timeframe)`` is valid only when all of these hold:

1. **Anchor.** ``F`` is the ``first_seen`` of the earliest observed segment
   of ``R``. At classification time the window is used only while that
   segment is the current one, so it never jumps over a silence hole.
2. **Exact edges, both directions,** in every week of ``[B, F)``:
   no bar lies wholly inside a scheduled break (a contradiction), and a
   strict majority of the week's breaks show the exact edges ``R`` predicts
   (last bar before the break, first bar after it). A break whose edge bar is
   missing is tolerated only as an extra in-session gap (holiday, early close,
   outage; check 5); a real shift or a wider break changes every break of the
   week, so the majority fails.
3. **No data holes.** Every UTC day on which ``R`` has a session has at least
   one bar.
4. **Change-point cap.** ``B`` is never earlier than the latest IANA tzdata
   transition of ``America/New_York`` at or before ``F``. The tzdata version
   is recorded. Without a known version there is no cap and no window.

The walk goes back from ``F`` one week at a time and stops at the first week
that fails, or at the cap. ``B`` is the start of the last fully matching week.

The proof is bound to a digest of the checked bars. The history worker
recomputes it whenever the bars change; a failed recomputation removes the
record. D1 has no intraday shape and uses the H1 window of the same symbol.
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import tempfile
import threading
import zoneinfo
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Callable, Mapping
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

import numpy as np

from .calendar import normalize_utc

DEFAULT_RETRO_PATH = "/run/trade-data/quote-schedule-retro.json"
RETRO_SOURCE = "retro:bar-shape"
CHANGE_POINT_ZONE = "America/New_York"
MAX_CAP_LOOKBACK = timedelta(days=400)
PROOF_STEPS = {"M5": 300, "M15": 900, "H1": 3600}
# D1 cannot show intraday shape; it uses the H1 proof of the same symbol.
PROOF_TIMEFRAME = {"M5": "M5", "M15": "M15", "H1": "H1", "D1": "H1"}
MAX_RECORDS_PER_KEY = 8
_WEEK = 7 * 86400
_DAY = 86400


def _iso(value: datetime) -> str:
    return value.astimezone(timezone.utc).isoformat().replace("+00:00", "Z")


def _epoch(value: datetime) -> int:
    return int(value.timestamp())


def _from_epoch(value: int) -> datetime:
    return datetime.fromtimestamp(int(value), tz=timezone.utc)


# --------------------------------------------------------------------------
# Change-point cap from IANA tzdata
# --------------------------------------------------------------------------

def tzdata_version(zone_name: str = CHANGE_POINT_ZONE) -> str | None:
    """IANA version of the tzdata that ``ZoneInfo(zone_name)`` loads, or None.

    ``zoneinfo`` reads ``TZPATH`` first, then the ``tzdata`` package. The
    version comes from the same place. An unknown version means no cap.
    """
    for base in zoneinfo.TZPATH:
        if (Path(base) / zone_name).is_file():
            try:
                with (Path(base) / "tzdata.zi").open(encoding="utf-8") as handle:
                    first = handle.readline()
            except OSError:
                return None
            match = re.match(r"#\s*version\s+(\S+)", first)
            return match.group(1) if match else None
    try:
        import tzdata  # type: ignore
    except ImportError:
        return None
    version = getattr(tzdata, "IANA_VERSION", None)
    return version if isinstance(version, str) and version else None


def latest_transition(at_or_before: datetime, zone_name: str = CHANGE_POINT_ZONE) -> datetime | None:
    """Latest UTC instant ``T <= at_or_before`` where the zone's offset changes."""
    zone = ZoneInfo(zone_name)

    def offset(seconds: int):
        return datetime.fromtimestamp(seconds, tz=timezone.utc).astimezone(zone).utcoffset()

    high = _epoch(normalize_utc(at_or_before, "at_or_before"))
    current = offset(high)
    limit = high - int(MAX_CAP_LOOKBACK.total_seconds())
    low = high - _DAY
    while offset(low) == current:
        if low <= limit:
            return None
        high, low = low, low - _DAY
    while high - low > 1:
        middle = (low + high) // 2
        if offset(middle) == current:
            high = middle
        else:
            low = middle
    return _from_epoch(high)


# --------------------------------------------------------------------------
# Schedule geometry
# --------------------------------------------------------------------------

def merged_sessions(lower: datetime, upper: datetime, sessions, zone) -> list[tuple[int, int]]:
    """Sorted, merged UTC ``[open, close)`` epoch intervals near the range."""
    local_lower = lower.astimezone(zone).date() - timedelta(days=1)
    local_upper = upper.astimezone(zone).date() + timedelta(days=1)
    intervals = []
    day = local_lower
    while day <= local_upper:
        midnight = datetime(day.year, day.month, day.day, tzinfo=zone)
        for session in sessions:
            if int(session["weekday"]) != day.weekday():
                continue
            start, end = int(session["start"]), int(session["end"])
            if not 0 <= start < end <= 86400:
                raise ValueError("invalid session bounds")
            intervals.append((_epoch(midnight + timedelta(seconds=start)),
                              _epoch(midnight + timedelta(seconds=end))))
        day += timedelta(days=1)
    intervals.sort()
    merged: list[list[int]] = []
    for start, end in intervals:
        if merged and start <= merged[-1][1]:
            merged[-1][1] = max(merged[-1][1], end)
        else:
            merged.append([start, end])
    return [(start, end) for start, end in merged]


def prove_window(times, step: int, sessions: list[tuple[int, int]], anchor: int, cap: int) -> dict:
    """Walk back week by week from ``anchor``; return the proven window.

    ``times`` are the bar open times (epoch seconds) of one series.
    ``sessions`` are merged session intervals covering ``[cap, anchor]``.
    The result has ``valid_from`` (epoch, or None), ``weeks`` and
    ``first_mismatch`` (epoch of the failing evidence, or None at the cap).
    """
    times = np.unique(np.asarray(times, dtype=np.int64))
    opens = np.array([s for s, _ in sessions], dtype=np.int64)
    closes = np.array([e for _, e in sessions], dtype=np.int64)
    if cap >= anchor or opens.size == 0:
        return {"valid_from": None, "weeks": 0, "first_mismatch": None}
    present = set(times.tolist())
    in_range = times[(times >= cap) & (times < anchor)]

    # Check 2a: a bar wholly inside a scheduled break contradicts R.
    index = np.searchsorted(closes, in_range, side="right")
    overlaps = (index < opens.size) & (opens[np.minimum(index, opens.size - 1)] < in_range + step)
    contradictions = in_range[~overlaps]

    # Check 2b: exact edges of each break that removes at least one bar.
    breaks = []  # (break start, exact?)
    for i in range(opens.size - 1):
        break_start, break_end = int(closes[i]), int(opens[i + 1])
        if not cap <= break_start < anchor:
            continue
        last_before = ((break_start - 1) // step) * step
        first_after = (break_end // step) * step
        if first_after - last_before <= step:
            continue  # the break is shorter than one bar at this timeframe
        breaks.append((break_start, last_before in present and first_after in present))

    # Check 3: every UTC day with a session has at least one bar.
    holes = []
    day = (cap // _DAY) * _DAY
    while day < anchor:
        lower, upper = max(day, cap), min(day + _DAY, anchor)
        trading = bool(np.any((opens < upper) & (closes > lower)))
        if trading:
            first = np.searchsorted(times, lower, side="left")
            if first >= times.size or times[first] >= upper:
                holes.append(lower)
        day += _DAY

    valid_from, weeks, mismatch = None, 0, None
    upper = anchor
    while upper > cap:
        lower = max(upper - _WEEK, cap)
        failed = [int(t) for t in contradictions if lower <= t < upper]
        failed += [t for t in holes if lower <= t < upper]
        week_breaks = [(t, exact) for t, exact in breaks if lower <= t < upper]
        exact = sum(1 for _, ok in week_breaks if ok)
        if week_breaks and exact * 2 <= len(week_breaks):
            failed += [t for t, ok in week_breaks if not ok]
        if failed:
            mismatch = max(failed)
            break
        valid_from, weeks, upper = lower, weeks + 1, lower
    return {"valid_from": valid_from, "weeks": weeks, "first_mismatch": mismatch}


def bars_digest(frame, lower: int, upper: int) -> str:
    """sha256 of the bars (time, OHLC) with ``lower <= time < upper``."""
    times = _frame_times(frame)
    mask = (times >= lower) & (times < upper)
    rows = frame.loc[mask, ["open", "high", "low", "close"]]
    digest = hashlib.sha256()
    for stamp, values in zip(times[mask].tolist(), rows.itertuples(index=False, name=None)):
        digest.update((str(stamp) + "," + ",".join(repr(float(v)) for v in values) + "\n").encode())
    return "sha256:" + digest.hexdigest()


def _frame_times(frame) -> np.ndarray:
    import pandas as pd
    stamps = pd.to_datetime(frame["time"], utc=True)
    return (stamps.dt.tz_convert(None).to_numpy().astype("datetime64[s]").astype(np.int64))


# --------------------------------------------------------------------------
# Store
# --------------------------------------------------------------------------

class RetroWindowStore:
    """Persist proven retroactive windows, keyed per series.

    Records live in memory and in one JSON file written atomically. An
    unreadable file starts empty (no window). A failed write leaves no
    record in memory either, so a window never outlives its evidence.
    """

    def __init__(self, path: str | os.PathLike = DEFAULT_RETRO_PATH):
        self.path = Path(path)
        self._lock = threading.Lock()
        self._data = self._load()

    @staticmethod
    def key(server: str, symbol: str, timeframe: str) -> str:
        return f"{server}|{symbol}|{timeframe}"

    def _load(self) -> dict:
        try:
            raw = json.loads(self.path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return {}
        if not isinstance(raw, dict):
            return {}
        return {key: [r for r in value if isinstance(r, dict)]
                for key, value in raw.items() if isinstance(value, list)}

    def _save(self, data: Mapping) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        fd, tmp = tempfile.mkstemp(dir=self.path.parent, prefix=".quote-retro.", suffix=".tmp")
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as handle:
                json.dump(data, handle, sort_keys=True)
            os.replace(tmp, self.path)
        except BaseException:
            try:
                os.unlink(tmp)
            except OSError:
                pass
            raise

    def get(self, server: str, symbol: str, timeframe: str, revision: str) -> dict | None:
        with self._lock:
            for record in reversed(self._data.get(self.key(server, symbol, timeframe), [])):
                if record.get("revision") == revision:
                    return dict(record)
        return None

    def _replace(self, key: str, revision: str, record: dict | None) -> bool:
        with self._lock:
            records = [r for r in self._data.get(key, []) if r.get("revision") != revision]
            if record is not None:
                records.append(record)
            changed = dict(self._data)
            if records:
                changed[key] = records[-MAX_RECORDS_PER_KEY:]
            else:
                changed.pop(key, None)
            if changed == self._data:
                return True
            try:
                self._save(changed)
            except OSError:
                # Keep memory equal to disk; drop the series' record of this
                # revision so nothing unproven survives.
                self._data[key] = [r for r in self._data.get(key, []) if r.get("revision") != revision]
                return False
            self._data = changed
            return True

    def put(self, server: str, symbol: str, timeframe: str, record: dict) -> bool:
        return self._replace(self.key(server, symbol, timeframe), record["revision"], dict(record))

    def remove(self, server: str, symbol: str, timeframe: str, revision: str) -> None:
        self._replace(self.key(server, symbol, timeframe), revision, None)


def proof_id(record: Mapping) -> str:
    body = json.dumps({
        "revision": record["revision"], "valid_from": record["valid_from"],
        "valid_until": record["valid_until"], "change_point": record["change_point"],
        "bars_digest": record["proof"]["bars_digest"],
    }, sort_keys=True)
    return hashlib.sha256(body.encode()).hexdigest()


def usable_record(record, revision: str, anchor: datetime) -> tuple[datetime, str] | None:
    """Return ``(valid_from, proof_id)`` when the record proves ``revision``
    up to exactly ``anchor``; otherwise None (fail-closed)."""
    if not isinstance(record, Mapping) or record.get("revision") != revision:
        return None
    try:
        valid_from = normalize_utc(record["valid_from"], "valid_from")
        valid_until = normalize_utc(record["valid_until"], "valid_until")
        change_point = record["change_point"]
        cap = normalize_utc(change_point["at"], "change_point.at")
        if record.get("basis") != "bar_shape" or not change_point.get("version"):
            return None
        if change_point.get("source") != "iana-tzdata" or change_point.get("zone") != CHANGE_POINT_ZONE:
            return None
        if proof_id(record) != record.get("proof_id"):
            return None
    except (KeyError, TypeError, ValueError, AttributeError):
        return None
    if valid_until != anchor or not cap <= valid_from < valid_until:
        return None
    return valid_from, record["proof_id"]


# --------------------------------------------------------------------------
# Prover (runs in the history worker after a fetch)
# --------------------------------------------------------------------------

class RetroWindowProver:
    """Compute and keep the retroactive window of each series current.

    ``schedule(symbol)`` returns the owner's ``quote_schedule`` mapping (the
    provider's cached fetch). ``window_store`` is the observation store and
    ``retro_store`` the store read by :class:`QuoteScheduleSessionProvider`.
    """

    def __init__(self, schedule: Callable[[str], Mapping | None], window_store, retro_store: RetroWindowStore, *,
                 clock: Callable[[], datetime] | None = None,
                 tz_version: Callable[[], str | None] = tzdata_version):
        self.schedule = schedule
        self.window_store = window_store
        self.retro_store = retro_store
        self.clock = clock or (lambda: datetime.now(timezone.utc))
        self.tz_version = tz_version

    def update(self, symbol: str, timeframe: str, frame) -> dict | None:
        """Re-check the proof of one series. ``symbol`` is the broker symbol
        (the name the quote schedule and observation store use)."""
        timeframe = str(timeframe).upper()
        step = PROOF_STEPS.get(timeframe)
        if step is None:
            return None
        schedule = self.schedule(symbol)
        if not isinstance(schedule, Mapping) or schedule.get("state") != "known":
            return None
        server, revision = schedule.get("server"), schedule.get("revision")
        tz_name, sessions = schedule.get("timezone"), schedule.get("sessions")
        if not all(isinstance(v, str) and v for v in (server, revision, tz_name)) or not isinstance(sessions, list):
            return None
        try:
            return self._update(server, symbol, timeframe, revision, ZoneInfo(tz_name), sessions, step, frame)
        except (ZoneInfoNotFoundError, KeyError, TypeError, ValueError):
            self.retro_store.remove(server, symbol, timeframe, revision)
            raise

    def _update(self, server, symbol, timeframe, revision, zone, sessions, step, frame):
        anchor = self.window_store.earliest_first_seen(server, symbol, revision)
        version = self.tz_version()
        cap = latest_transition(anchor) if anchor is not None and version else None
        if anchor is None or cap is None or frame is None or len(frame) == 0:
            self.retro_store.remove(server, symbol, timeframe, revision)
            return None
        anchor_s, cap_s = _epoch(anchor), _epoch(cap)
        scan_digest = bars_digest(frame, cap_s, anchor_s)
        change_point = {"source": "iana-tzdata", "version": version,
                        "zone": CHANGE_POINT_ZONE, "at": _iso(cap)}
        existing = self.retro_store.get(server, symbol, timeframe, revision)
        if (existing is not None and usable_record(existing, revision, anchor) is not None
                and existing.get("change_point") == change_point
                and existing["proof"].get("scan_digest") == scan_digest):
            return existing
        times = _frame_times(frame)
        result = prove_window(times, step, merged_sessions(cap, anchor, sessions, zone), anchor_s, cap_s)
        if result["valid_from"] is None:
            self.retro_store.remove(server, symbol, timeframe, revision)
            return None
        record = {
            "revision": revision,
            "valid_from": _iso(_from_epoch(result["valid_from"])),
            "valid_until": _iso(anchor),
            "basis": "bar_shape",
            "change_point": change_point,
            "proof": {
                "weeks": result["weeks"],
                "first_mismatch": (_iso(_from_epoch(result["first_mismatch"]))
                                   if result["first_mismatch"] is not None else None),
                "bars_digest": bars_digest(frame, result["valid_from"], anchor_s),
                "scan_digest": scan_digest,
            },
            "created_at": _iso(self.clock()),
        }
        record["proof_id"] = proof_id(record)
        if not self.retro_store.put(server, symbol, timeframe, record):
            return None
        return record


__all__ = [
    "PROOF_TIMEFRAME",
    "RETRO_SOURCE",
    "RetroWindowProver",
    "RetroWindowStore",
    "bars_digest",
    "latest_transition",
    "merged_sessions",
    "prove_window",
    "proof_id",
    "tzdata_version",
    "usable_record",
]
