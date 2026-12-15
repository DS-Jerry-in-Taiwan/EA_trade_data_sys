"""Operator-attested derived schedule revisions (issue 194).

The MT5 exporter publishes only the current weekly quote schedule. During US
daylight saving time (2026-03-08 -> 2026-11-01) the history bars show the same
schedule moved by -1 h. No source publishes that summer schedule, so it is an
inference. Decision D3 on issue 190 allows it only as an operator-attested
``derived_revisions`` entry in the broker exceptions file (issue 191), with a
bar-shape proof attached per series. A pull request approval is the sign-off.

This module holds the pure parts:

* :func:`piecewise_sessions` - the open intervals of the derived schedule:
  the base sessions shifted by ``shift_seconds`` before ``until`` and the base
  sessions themselves from ``until`` on. The same function is used by the
  proof and by gap classification, so they cannot disagree.
* :func:`week_report` - the issue 190 checks, evaluated for every week of a
  period on its own (not a walk that stops at the first failure): no bar
  inside a scheduled break, a strict majority of breaks with exact edges in
  both directions, and no trading day without bars.
* :func:`derived_proof_id` - a stable id over the fields of one proof, so a
  hand edit of the proof in the file is detected.

Nothing here derives a schedule automatically. The classifier uses a derived
schedule only when an approved, valid entry names it.
"""
from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Iterable

import numpy as np

from .retro_schedule import merged_sessions

DERIVED_SOURCE = "derived:operator-attested"
# The rule that the proof applies; part of the proof id.
PROOF_RULE = "issue-190-strict-majority-v1"
_WEEK = 7 * 86400
_DAY = 86400


@dataclass(frozen=True)
class DerivedWindow:
    """One usable derived schedule for one series, handed to the classifier.

    ``cut`` is the end of the derived period (``valid_until`` of the entry):
    before it the base sessions move by ``shift_seconds``. A gap may be
    classified only inside ``[proven_from, proven_until)`` and outside every
    ``excluded`` week. It may cross ``cut`` only when ``proven_until == cut``
    and the base revision is proven from ``cut`` on (observed or issue 190).
    """

    id: str
    base_revision: str
    shift_seconds: int
    cut: datetime
    proven_from: datetime
    proven_until: datetime
    excluded: tuple = ()  # ((from, until), ...) failed weeks of the proof


def _epoch(value: datetime) -> int:
    return int(value.timestamp())


def _iso_epoch(value: int) -> str:
    return datetime.fromtimestamp(int(value), tz=timezone.utc).isoformat().replace("+00:00", "Z")


def piecewise_sessions(lower: datetime, upper: datetime, sessions, zone, shift_seconds: int,
                       until: datetime) -> list[tuple[int, int]]:
    """Merged UTC ``[open, close)`` epoch intervals near ``[lower, upper]``.

    Before ``until`` the base sessions are moved by ``shift_seconds``; from
    ``until`` on the base sessions apply unchanged. ``until`` is the end of
    the derived period (a tzdata transition), so a gap or a break that spans
    it is judged by the schedule in force on each side.
    """
    base = merged_sessions(lower - timedelta(days=1), upper + timedelta(days=1), sessions, zone)
    cut = _epoch(until)
    pieces = []
    for start, end in base:
        s, e = start + shift_seconds, min(end + shift_seconds, cut)
        if s < e:
            pieces.append((s, e))
        s, e = max(start, cut), end
        if s < e:
            pieces.append((s, e))
    pieces.sort()
    merged: list[list[int]] = []
    for start, end in pieces:
        if merged and start <= merged[-1][1]:
            merged[-1][1] = max(merged[-1][1], end)
        else:
            merged.append([start, end])
    return [(start, end) for start, end in merged]


def week_report(times, step: int, sessions: list[tuple[int, int]], lower: int, upper: int) -> list[dict]:
    """Evaluate every week of ``[lower, upper)`` on its own.

    ``times`` are bar open times (epoch seconds) of one series, ``sessions``
    merged UTC session intervals that cover the period with a margin. Weeks
    start at ``lower``; the last one may be shorter. A week passes when:

    * no bar lies wholly inside a scheduled break (a contradiction: the
      schedule is too wide or shifted one way);
    * it has at least one break that removes a bar at this timeframe, and a
      strict majority of those breaks show the exact edges (the last bar
      before and the first bar after are present; the schedule is too narrow
      or shifted the other way otherwise);
    * every UTC day with a session has at least one bar.
    """
    times = np.unique(np.asarray(times, dtype=np.int64))
    opens = np.array([s for s, _ in sessions], dtype=np.int64)
    closes = np.array([e for _, e in sessions], dtype=np.int64)
    present = set(times.tolist())
    reports = []
    week = lower
    while week < upper:
        end = min(week + _WEEK, upper)
        bars = times[(times >= week) & (times < end)]
        index = np.searchsorted(closes, bars, side="right")
        overlaps = (index < opens.size) & (opens[np.minimum(index, opens.size - 1)] < bars + step)
        contradictions = [int(t) for t in bars[~overlaps]]
        breaks = []
        for i in range(opens.size - 1):
            break_start, break_end = int(closes[i]), int(opens[i + 1])
            if not week <= break_start < end:
                continue
            last_before = ((break_start - 1) // step) * step
            first_after = (break_end // step) * step
            if first_after - last_before <= step:
                continue
            breaks.append({"start": break_start, "end": break_end,
                           "exact": last_before in present and first_after in present,
                           "last_before": last_before, "first_after": first_after})
        holes = []
        day = (week // _DAY) * _DAY
        while day < end:
            lo, hi = max(day, week), min(day + _DAY, end)
            if bool(np.any((opens < hi) & (closes > lo))):
                first = np.searchsorted(times, lo, side="left")
                if first >= times.size or times[first] >= hi:
                    holes.append(lo)
            day += _DAY
        exact = sum(1 for item in breaks if item["exact"])
        passed = bool(breaks) and not contradictions and not holes and exact * 2 > len(breaks)
        reports.append({"from": week, "until": end, "bars": int(bars.size), "breaks": len(breaks),
                        "exact": exact, "inexact": [b for b in breaks if not b["exact"]],
                        "contradictions": contradictions, "holes": holes, "passed": passed})
        week = end
    return reports


def derived_proof_id(*, series: str, base_revision: str, shift_seconds: int, proven_from: str,
                     proven_until: str, failed_weeks: Iterable[str], bars_digest: str) -> str:
    """sha256 over the canonical fields of one series proof."""
    body = json.dumps({
        "rule": PROOF_RULE, "series": series, "base_revision": base_revision,
        "shift_seconds": int(shift_seconds), "proven_from": proven_from,
        "proven_until": proven_until, "failed_weeks": sorted(failed_weeks),
        "bars_digest": bars_digest,
    }, sort_keys=True)
    return hashlib.sha256(body.encode()).hexdigest()


def summarize(reports: list[dict]) -> dict:
    """Short, JSON-ready summary of :func:`week_report` output."""
    failed = [r for r in reports if not r["passed"]]
    return {
        "weeks": len(reports),
        "passed": len(reports) - len(failed),
        "failed_weeks": [_iso_epoch(r["from"]) for r in failed],
        "failures": [{
            "week": _iso_epoch(r["from"]),
            "breaks": r["breaks"], "exact": r["exact"],
            "inexact_breaks": [_iso_epoch(b["start"]) for b in r["inexact"]],
            "contradictions": [_iso_epoch(t) for t in r["contradictions"][:5]],
            "holes": [_iso_epoch(t) for t in r["holes"]],
        } for r in failed],
        "tolerated_inexact": [_iso_epoch(b["start"]) for r in reports if r["passed"] for b in r["inexact"]],
    }


__all__ = [
    "DERIVED_SOURCE",
    "DerivedWindow",
    "PROOF_RULE",
    "derived_proof_id",
    "piecewise_sessions",
    "summarize",
    "week_report",
]
