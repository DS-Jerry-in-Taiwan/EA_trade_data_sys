"""Classify history gaps from the terminal's exported weekly quote sessions.

The MQL5 exporter publishes only the *current* weekly schedule. It carries no
holidays and no history of earlier schedules (for example the US DST shift
moves the XAUUSDm daily break between 21:00 and 22:00 UTC). A schedule is
therefore evidence only for the period in which it was actually observed.

``QuoteScheduleWindowStore`` persists, per server and symbol, contiguous
observation segments of one schedule revision. ``QuoteScheduleSessionProvider``
classifies a gap only when the whole gap lies inside one segment of the
revision that is valid now; every other gap stays ``unknown``.

Inside a valid segment a gap is ``closed`` only when no missing bar interval
touches a scheduled quote session. Holidays and irregular closures fall in
scheduled sessions, so they are reported ``open`` (the history worker then
verifies the range against MT5 and publishes ``cache_backfill_gap``); the
weekly schedule never turns them into an expected session break.

Issue 191: the composer may pass ``extra_closed`` UTC intervals from the
operator-maintained broker exceptions file. They are subtracted from the
missing bars before the same rule runs, so a holiday is ``closed`` only when
the weekly breaks and the exceptions together cover every missing bar.
``expected_server`` binds that file to the server of the schedule.

Issue 190: before ``first_seen`` a gap may still be classified when a
:mod:`retro_schedule` record proves, from the bars themselves, that the same
revision held back to ``valid_from``. Such answers carry the source suffix
``+retro:bar-shape`` and the revision ``<R>@retro:<proof_id[:12]>``.

Issue 194: the composer may pass ``derived``, a
:class:`~.derived_schedule.DerivedWindow` from an operator-attested entry in
the broker exceptions file. It is used only for a gap outside the observed and
retro windows, only when the schedule in use is the entry's base revision,
and only inside the proven range of the entry. Before the entry's ``cut`` the
base sessions move by ``shift_seconds``; a gap that crosses ``cut`` is judged
piecewise and needs the base revision proven from ``cut`` on. Such answers
carry the source suffix ``+derived:operator-attested`` and the revision
``<R>@derived:<entry id>``.
"""
from __future__ import annotations

import json
import os
import tempfile
import threading
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Callable, Mapping
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from .calendar import CalendarObservation, normalize_utc
from .derived_schedule import DERIVED_SOURCE, DerivedWindow, piecewise_sessions
from .retro_schedule import PROOF_TIMEFRAME, RETRO_SOURCE, usable_record

SOURCE = "mt5:mql5-session"
DEFAULT_WINDOW_PATH = "/run/trade-data/quote-schedule-windows.json"
# The history worker re-classifies remembered gaps at least hourly, so a
# healthy process observes the schedule well inside this bound. A longer
# silence starts a new segment: nothing proves the schedule held meanwhile.
DEFAULT_MAX_SILENCE = timedelta(hours=3)
DEFAULT_FETCH_TTL_SECONDS = 60.0
# Every gap classification observes the schedule. Persist an extension of the
# same segment at most this often; the returned segment still ends at ``now``.
DEFAULT_WRITE_INTERVAL = timedelta(seconds=60)
MAX_SEGMENTS_PER_KEY = 64

_TIMEFRAMES = {
    "M5": timedelta(minutes=5),
    "M15": timedelta(minutes=15),
    "H1": timedelta(hours=1),
    "D1": timedelta(days=1),
}


def _iso(value: datetime) -> str:
    return value.astimezone(timezone.utc).isoformat().replace("+00:00", "Z")


class QuoteScheduleWindowStore:
    """Persist observed validity segments of each schedule revision."""

    def __init__(self, path: str | os.PathLike = DEFAULT_WINDOW_PATH, *,
                 max_silence: timedelta = DEFAULT_MAX_SILENCE,
                 write_interval: timedelta = DEFAULT_WRITE_INTERVAL):
        if max_silence <= timedelta(0):
            raise ValueError("max_silence must be positive")
        if write_interval < timedelta(0) or write_interval >= max_silence:
            raise ValueError("write_interval must be non-negative and below max_silence")
        self.path = Path(path)
        self.max_silence = max_silence
        self.write_interval = write_interval
        self._lock = threading.Lock()

    @staticmethod
    def _key(server: str, symbol: str) -> str:
        return f"{server}|{symbol}"

    def _load(self) -> dict:
        try:
            raw = json.loads(self.path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return {}
        return raw if isinstance(raw, dict) else {}

    def _save(self, data: Mapping) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        fd, tmp = tempfile.mkstemp(dir=self.path.parent, prefix=".quote-windows.", suffix=".tmp")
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

    def observe(self, server: str, symbol: str, revision: str, now: datetime) -> dict:
        """Record one observation and return the segment that now contains it."""
        now = normalize_utc(now, "now")
        with self._lock:
            data = self._load()
            segments = data.get(self._key(server, symbol))
            if not isinstance(segments, list):
                segments = []
            last = segments[-1] if segments else None
            extend = False
            since = None
            if isinstance(last, dict) and last.get("revision") == revision:
                try:
                    since = now - normalize_utc(last.get("last_seen"), "last_seen")
                    extend = timedelta(0) <= since <= self.max_silence
                except (TypeError, ValueError):
                    extend = False
            if extend and since < self.write_interval:
                # Recently persisted; the stored segment already proves
                # continuity up to ``now`` within the write interval.
                return dict(last, last_seen=_iso(now))
            if extend:
                last["last_seen"] = _iso(now)
                current = last
            else:
                current = {"revision": revision, "first_seen": _iso(now), "last_seen": _iso(now)}
                segments.append(current)
            data[self._key(server, symbol)] = segments[-MAX_SEGMENTS_PER_KEY:]
            try:
                self._save(data)
            except OSError:
                # Without durable evidence the window cannot outlive this
                # call; report a zero-length segment so no gap qualifies.
                return {"revision": revision, "first_seen": _iso(now), "last_seen": _iso(now)}
            return dict(current)

    def earliest_first_seen(self, server: str, symbol: str, revision: str) -> datetime | None:
        """``first_seen`` of the earliest stored segment of ``revision``."""
        with self._lock:
            segments = self._load().get(self._key(server, symbol))
        earliest = None
        for segment in segments if isinstance(segments, list) else ():
            if not isinstance(segment, dict) or segment.get("revision") != revision:
                continue
            try:
                first_seen = normalize_utc(segment.get("first_seen"), "first_seen")
            except (TypeError, ValueError):
                return None  # a damaged store proves nothing
            if earliest is None or first_seen < earliest:
                earliest = first_seen
        return earliest


class QuoteScheduleSessionProvider:
    """``session_provider`` for :class:`MT5SessionCalendarAdapter`.

    ``fetch_schedule(symbol)`` returns the shared owner's ``quote_schedule``
    mapping. Any failure, an unknown schedule, or a gap outside the observed
    segment yields ``unknown``.
    """

    def __init__(self, fetch_schedule: Callable[[str], Mapping], store: QuoteScheduleWindowStore, *,
                 clock: Callable[[], datetime] | None = None,
                 fetch_ttl_seconds: float = DEFAULT_FETCH_TTL_SECONDS,
                 monotonic: Callable[[], float] = time.monotonic,
                 retro_store=None):
        self.fetch_schedule = fetch_schedule
        self.store = store
        self.retro_store = retro_store
        self.clock = clock or (lambda: datetime.now(timezone.utc))
        self.fetch_ttl_seconds = float(fetch_ttl_seconds)
        self.monotonic = monotonic
        self._cache: dict[str, tuple[float, Mapping | None]] = {}

    def _schedule(self, symbol: str):
        cached = self._cache.get(symbol)
        now = self.monotonic()
        if cached is not None and now - cached[0] < self.fetch_ttl_seconds:
            return cached[1]
        try:
            result = self.fetch_schedule(symbol)
        except Exception:
            result = None
        if not isinstance(result, Mapping):
            result = None
        self._cache[symbol] = (now, result)
        return result

    def schedule(self, symbol: str):
        """The cached ``quote_schedule`` mapping of ``symbol``, or None."""
        return self._schedule(symbol)

    def _retro_window(self, server, symbol, timeframe, revision, first_seen):
        """``(valid_from, proof_id)`` of a retro record anchored at ``first_seen``."""
        if self.retro_store is None:
            return None
        proof_timeframe = PROOF_TIMEFRAME.get(str(timeframe).upper())
        if proof_timeframe is None:
            return None
        try:
            record = self.retro_store.get(server, symbol, proof_timeframe, revision)
        except Exception:
            return None
        return usable_record(record, revision, first_seen)

    @staticmethod
    def _unknown(start, end, revision, reason):
        return CalendarObservation(state="unknown", effective_from=start, effective_until=end,
                                   source=SOURCE, revision=revision or "unknown", reason=reason)

    def __call__(self, symbol: str, start: datetime, end: datetime, timeframe: str, *,
                 extra_closed=(), expected_server: str | None = None,
                 derived: DerivedWindow | None = None) -> CalendarObservation:
        start, end = normalize_utc(start, "start"), normalize_utc(end, "end")
        if end <= start:
            raise ValueError("gap end must be after start")
        step = _TIMEFRAMES.get(str(timeframe).upper())
        if step is None:
            return self._unknown(start, end, None, "unsupported_timeframe")
        schedule = self._schedule(symbol)
        if schedule is None or schedule.get("state") != "known":
            reason = schedule.get("reason") if isinstance(schedule, Mapping) else "schedule_unavailable"
            return self._unknown(start, end, None, f"schedule_{reason or 'unknown'}")
        server, revision = schedule.get("server"), schedule.get("revision")
        tz_name, sessions = schedule.get("timezone"), schedule.get("sessions")
        if not all(isinstance(v, str) and v for v in (server, revision, tz_name)) or not isinstance(sessions, list):
            return self._unknown(start, end, None, "schedule_invalid")
        if expected_server is not None and server != expected_server:
            return self._unknown(start, end, revision, "schedule_server_mismatch")
        try:
            zone = ZoneInfo(tz_name)
        except (ZoneInfoNotFoundError, ValueError):
            return self._unknown(start, end, revision, "schedule_timezone_invalid")
        segment = self.store.observe(server, symbol, revision, self.clock())
        try:
            first_seen = normalize_utc(segment["first_seen"], "first_seen")
            last_seen = normalize_utc(segment["last_seen"], "last_seen")
        except (KeyError, TypeError, ValueError):
            return self._unknown(start, end, revision, "schedule_window_invalid")
        source, published, shift = SOURCE, revision, None
        if not (first_seen <= start and end <= last_seen):
            # Issue 190: only the current segment can be extended, and only
            # by a proof anchored exactly at its first_seen.
            retro = self._retro_window(server, symbol, timeframe, revision, first_seen)
            if retro is not None and retro[0] <= start and end <= last_seen:
                source, published = f"{SOURCE}+{RETRO_SOURCE}", f"{revision}@retro:{retro[1][:12]}"
            elif derived is None:
                return self._unknown(start, end, revision, "outside_observed_schedule_window")
            else:
                covered_from = retro[0] if retro is not None else first_seen
                reason = self._derived_misfit(derived, revision, start, end, covered_from, last_seen)
                if reason:
                    return self._unknown(start, end, revision, reason)
                shift = (derived.shift_seconds, normalize_utc(derived.cut, "cut"))
                source, published = f"{SOURCE}+{DERIVED_SOURCE}", f"{revision}@derived:{derived.id}"
                if end > shift[1] and retro is not None and start < first_seen:
                    published += f"@retro:{retro[1][:12]}"
        try:
            closed = tuple((normalize_utc(lo, "extra_closed"), normalize_utc(hi, "extra_closed"))
                           for lo, hi in extra_closed)
            touches_session = self._missing_bars_touch_sessions(start, end, step, sessions, zone, closed,
                                                                shift=shift)
        except (TypeError, ValueError, KeyError):
            return self._unknown(start, end, revision, "schedule_invalid")
        if touches_session:
            return CalendarObservation(state="open", effective_from=start, effective_until=end,
                                       source=source, revision=published, reason="scheduled_quote_session")
        return CalendarObservation(state="closed", effective_from=start, effective_until=end,
                                   source=source, revision=published, reason="weekly_quote_session_break")

    @staticmethod
    def _derived_misfit(derived, revision, start, end, covered_from, last_seen) -> str:
        """Empty when ``derived`` may classify ``[start, end)``; else the reason."""
        if not isinstance(derived, DerivedWindow):
            return "derived_schedule_invalid"
        if derived.base_revision != revision:
            return "derived_base_revision_mismatch"
        try:
            proven_from = normalize_utc(derived.proven_from, "proven_from")
            proven_until = normalize_utc(derived.proven_until, "proven_until")
            cut = normalize_utc(derived.cut, "cut")
            excluded = [(normalize_utc(lo, "excluded"), normalize_utc(hi, "excluded"))
                        for lo, hi in derived.excluded]
        except (TypeError, ValueError):
            return "derived_schedule_invalid"
        if start < proven_from or start >= proven_until:
            return "outside_derived_proof"
        if any(lo < end and start < hi for lo, hi in excluded):
            return "derived_proof_week_failed"
        if end <= proven_until:
            return ""
        # Crossing the end of the derived period: the base revision must be
        # proven from the cut on, with no unproven time in between.
        if proven_until == cut and covered_from <= cut and end <= last_seen:
            return ""
        return "outside_derived_proof"

    def current_session(self, symbol: str, at: datetime | None = None, *,
                        expected_server: str | None = None) -> CalendarObservation:
        """Session state of ``symbol`` at ``at`` (default: now) from the schedule.

        This is positive evidence for a series that has no gaps: it names the
        schedule revision in use and whether a session is open right now. An
        unknown or invalid schedule yields ``unknown``.
        """
        at = normalize_utc(at or self.clock(), "at")
        until = at + timedelta(seconds=1)
        schedule = self._schedule(symbol)
        if schedule is None or schedule.get("state") != "known":
            reason = schedule.get("reason") if isinstance(schedule, Mapping) else "schedule_unavailable"
            return self._unknown(at, until, None, f"schedule_{reason or 'unknown'}")
        server, revision = schedule.get("server"), schedule.get("revision")
        tz_name, sessions = schedule.get("timezone"), schedule.get("sessions")
        if not all(isinstance(v, str) and v for v in (server, revision, tz_name)) or not isinstance(sessions, list):
            return self._unknown(at, until, None, "schedule_invalid")
        if expected_server is not None and server != expected_server:
            return self._unknown(at, until, revision, "schedule_server_mismatch")
        try:
            zone = ZoneInfo(tz_name)
            is_open = any(open_at <= at < close_at
                          for open_at, close_at in self._open_intervals(at, at, sessions, zone))
        except (ZoneInfoNotFoundError, TypeError, ValueError, KeyError):
            return self._unknown(at, until, revision, "schedule_invalid")
        # Keep the observation window continuous for later gap classification.
        self.store.observe(server, symbol, revision, at)
        return CalendarObservation(
            state="open" if is_open else "closed", effective_from=at, effective_until=until,
            source=SOURCE, revision=revision,
            reason="current_quote_session" if is_open else "current_quote_session_break",
        )

    @staticmethod
    def _open_intervals(lower: datetime, upper: datetime, sessions, zone):
        """Yield UTC [open, close) intervals of scheduled sessions near the range."""
        local_lower = lower.astimezone(zone).date() - timedelta(days=1)
        local_upper = upper.astimezone(zone).date() + timedelta(days=1)
        day = local_lower
        while day <= local_upper:
            midnight = datetime(day.year, day.month, day.day, tzinfo=zone)
            for session in sessions:
                if int(session["weekday"]) != day.weekday():
                    continue
                s, e = int(session["start"]), int(session["end"])
                if not 0 <= s < e <= 86400:
                    raise ValueError("invalid session bounds")
                yield ((midnight + timedelta(seconds=s)).astimezone(timezone.utc),
                       (midnight + timedelta(seconds=e)).astimezone(timezone.utc))
            day += timedelta(days=1)

    @classmethod
    def _missing_bars_touch_sessions(cls, start, end, step, sessions, zone, extra_closed=(),
                                     shift=None) -> bool:
        """True when any absent bar interval overlaps a scheduled session.

        Bars exist at ``start`` and ``end``; the absent bars cover
        ``[start + step, end)``. A bar is produced when any quote arrives in
        its interval, so any overlap with a session means a bar was expected.
        ``extra_closed`` intervals (broker exceptions) are removed from the
        sessions first: a session that they cover fully expects no bar.
        ``shift`` is ``(seconds, cut)`` of a derived schedule (issue 194).
        """
        missing_from = start + step
        if missing_from >= end:
            return False
        closed = sorted(extra_closed)
        if shift is None:
            intervals = cls._open_intervals(missing_from, end, sessions, zone)
        else:
            intervals = [(datetime.fromtimestamp(lo, tz=timezone.utc), datetime.fromtimestamp(hi, tz=timezone.utc))
                         for lo, hi in piecewise_sessions(missing_from, end, sessions, zone, shift[0], shift[1])]
        for open_at, close_at in intervals:
            lower, upper = max(open_at, missing_from), min(close_at, end)
            if lower >= upper:
                continue
            for closed_from, closed_until in closed:
                if closed_from <= lower < closed_until:
                    lower = closed_until
                if lower >= upper:
                    break
            if lower < upper:
                return True
        return False


def owner_quote_schedule_fetcher(client) -> Callable[[str], Mapping]:
    """Read ``quote_schedule`` through the shared owner client, if present."""
    def fetch(symbol: str):
        call = getattr(client, "call", None)
        if not callable(call):
            return None
        return call({"op": "quote_schedule", "symbol": symbol})
    return fetch


__all__ = [
    "QuoteScheduleSessionProvider",
    "QuoteScheduleWindowStore",
    "owner_quote_schedule_fetcher",
]
