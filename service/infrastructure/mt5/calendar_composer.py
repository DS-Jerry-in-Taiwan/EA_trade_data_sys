"""Composition of MT5 sessions and broker calendar exceptions.

Production uses :class:`BrokerExceptionCalendar` (issue 191). Its rule table:

=========  ===================================  ==============================
MT5        exceptions file                      result
=========  ===================================  ==============================
unknown    any                                  unknown (never closed alone)
any        invalid                              unknown, revision ``unknown``
closed     any valid answer                     closed (MT5 reason)
open       none touches the gap                 open
open       weekly breaks + exceptions cover     closed, reason ``holiday:<ids>``
           every missing bar
open       partial cover                        open (``cache_backfill_gap``)
open       gap outside coverage                 open, revision
                                                ``...+exc:out-of-coverage``
=========  ===================================  ==============================

Issue 194: when MT5 answers ``unknown`` only because the gap lies before the
observed (and retro) window, an active ``derived_revisions`` entry of the file
may supply the schedule for that past period. The MT5 provider then
classifies again with that derived schedule; every check stays on its side,
and any failure keeps ``unknown``.

Other broker sources (``BrokerSessionCalendarAdapter``) are kept for tests
only and use the older agree-or-unknown rule.
"""
from __future__ import annotations
from datetime import datetime
from .broker_exceptions import NO_DERIVED, BrokerExceptionCalendar
from .calendar import BrokerSessionCalendar, CalendarObservation, UnconfiguredCalendar, UnknownCalendar, normalize_utc

EXCEPTIONS_SOURCE = "broker:exceptions"

class CalendarEvidenceComposer:
    """Combine sources and remain unknown when evidence is missing/conflicting."""
    def __init__(self, mt5_sessions: BrokerSessionCalendar | None = None, broker_calendar: BrokerSessionCalendar | None = None):
        self.mt5_sessions, self.broker_calendar = mt5_sessions or UnknownCalendar(), broker_calendar or UnknownCalendar()
    def classify_gap(self, symbol: str, start: datetime, end: datetime, timeframe: str) -> CalendarObservation:
        start, end = normalize_utc(start, "start"), normalize_utc(end, "end")
        if isinstance(self.broker_calendar, BrokerExceptionCalendar):
            return self._classify_with_exceptions(symbol, start, end, timeframe)
        mt5 = self.mt5_sessions.classify_gap(symbol, start, end, timeframe)
        if isinstance(self.broker_calendar, UnconfiguredCalendar):
            # No broker exception source is configured. The MT5 weekly
            # schedule only answers ``closed`` inside scheduled breaks, and a
            # holiday falls in a scheduled session (``open``), so it cannot
            # mark a holiday as an expected break. A configured source that
            # answers ``unknown`` or disagrees below stays fail-closed.
            return CalendarObservation(
                state=mt5.state, effective_from=start, effective_until=end,
                source=f"{mt5.source}+broker:unconfigured",
                # Issue 183: no MT5 revision means no calendar revision. A
                # suffixed "unknown+none" would pass "!= unknown" checks.
                revision="unknown" if mt5.revision == "unknown" else f"{mt5.revision}+none",
                reason=mt5.reason if mt5.state != "unknown" else f"calendar evidence incomplete: {mt5.reason}",
            )
        broker = self.broker_calendar.classify_gap(symbol, start, end, timeframe)
        source, revision = f"{mt5.source}+{broker.source}", f"{mt5.revision}+{broker.revision}"
        if mt5.state == "unknown" or broker.state == "unknown":
            return CalendarObservation(state="unknown", effective_from=start, effective_until=end, source=source, revision=revision, reason="calendar evidence incomplete")
        if mt5.state != broker.state:
            return CalendarObservation(state="unknown", effective_from=start, effective_until=end, source=source, revision=revision, reason="calendar evidence conflict")
        return CalendarObservation(state=mt5.state, effective_from=start, effective_until=end, source=source, revision=revision, reason=f"{mt5.reason}; {broker.reason}")
    def _classify_with_exceptions(self, symbol, start, end, timeframe) -> CalendarObservation:
        exceptions: BrokerExceptionCalendar = self.broker_calendar
        server = exceptions.server
        def unknown(source, reason):
            return CalendarObservation(state="unknown", effective_from=start, effective_until=end,
                                       source=source, revision="unknown", reason=reason)
        if server is None:
            return unknown(f"mt5+{EXCEPTIONS_SOURCE}", f"calendar evidence incomplete: broker exceptions invalid: {exceptions.error}")
        try:
            mt5 = self.mt5_sessions.classify_gap(symbol, start, end, timeframe, expected_server=server)
        except Exception as exc:  # a source without issue 191 options fails closed
            return unknown(f"mt5+{EXCEPTIONS_SOURCE}", f"calendar evidence incomplete: {exc}")
        options = {"expected_server": server}
        if (mt5.state == "unknown" and mt5.revision != "unknown"
                and mt5.reason == "outside_observed_schedule_window"):
            window, why = exceptions.derived_window(symbol, timeframe, start, end)
            if window is None and why != NO_DERIVED:
                return unknown(f"{mt5.source}+{EXCEPTIONS_SOURCE}",
                               f"calendar evidence incomplete: {mt5.reason}; {why}")
            if window is not None:
                options["derived"] = window
                try:
                    mt5 = self.mt5_sessions.classify_gap(symbol, start, end, timeframe, **options)
                except Exception as exc:
                    return unknown(f"mt5+{EXCEPTIONS_SOURCE}", f"calendar evidence incomplete: {exc}")
        source = f"{mt5.source}+{EXCEPTIONS_SOURCE}"
        if mt5.state == "unknown" or mt5.revision == "unknown":
            # Holidays never classify alone: the MT5 side proves the schedule.
            return unknown(source, f"calendar evidence incomplete: {mt5.reason}")
        answer = exceptions.answer(symbol, start, end)
        if answer.status == "invalid":
            return unknown(source, f"calendar evidence incomplete: broker exceptions invalid: {answer.detail}")
        revision = f"{mt5.revision}+{answer.revision}"
        def result(state, reason):
            return CalendarObservation(state=state, effective_from=start, effective_until=end,
                                       source=source, revision=revision, reason=reason)
        if mt5.state == "closed" or answer.status != "covered" or not answer.exceptions:
            # An exception never re-opens a weekly break, and outside coverage
            # it never closes anything.
            return result(mt5.state, mt5.reason)
        try:
            joined = self.mt5_sessions.classify_gap(
                symbol, start, end, timeframe, **options,
                extra_closed=tuple((item.closed_from, item.closed_until) for item in answer.exceptions),
            )
        except Exception as exc:
            return unknown(source, f"calendar evidence incomplete: {exc}")
        if joined.state == "unknown" or joined.revision != mt5.revision:
            return unknown(source, f"calendar evidence incomplete: {joined.reason}")
        if joined.state == "closed":
            return result("closed", "holiday:" + ",".join(item.id for item in answer.exceptions))
        return result("open", mt5.reason)

    def _current_with_exceptions(self, symbol, at) -> CalendarObservation | None:
        exceptions: BrokerExceptionCalendar = self.broker_calendar
        server = exceptions.server
        current = getattr(self.mt5_sessions, "current_session", None)
        if server is None or not callable(current):
            return None
        try:
            mt5 = current(symbol, at, expected_server=server)
        except Exception:
            return None
        if not isinstance(mt5, CalendarObservation) or mt5.state == "unknown" or mt5.revision == "unknown":
            return None
        answer = exceptions.at(symbol, mt5.effective_from)
        if answer.status == "invalid":
            return None
        state, reason = mt5.state, mt5.reason
        if answer.status == "covered" and answer.exceptions:
            state, reason = "closed", "holiday:" + ",".join(item.id for item in answer.exceptions)
        return CalendarObservation(
            state=state, effective_from=mt5.effective_from, effective_until=mt5.effective_until,
            source=f"{mt5.source}+{EXCEPTIONS_SOURCE}", revision=f"{mt5.revision}+{answer.revision}",
            reason=reason,
        )

    def current_session(self, symbol: str, at: datetime | None = None) -> CalendarObservation | None:
        """Positive session evidence for a series without gaps.

        The MT5 schedule answers. With the broker exceptions file, an
        exception in force at ``at`` makes the state ``closed`` (issue 191);
        an invalid file gives no answer. Any other configured broker calendar
        has no current-session answer, so the result stays absent.
        """
        if isinstance(self.broker_calendar, BrokerExceptionCalendar):
            return self._current_with_exceptions(symbol, at)
        if not isinstance(self.broker_calendar, UnconfiguredCalendar):
            return None
        current = getattr(self.mt5_sessions, "current_session", None)
        if not callable(current):
            return None
        mt5 = current(symbol, at)
        if not isinstance(mt5, CalendarObservation) or mt5.state == "unknown":
            return None
        return CalendarObservation(
            state=mt5.state, effective_from=mt5.effective_from, effective_until=mt5.effective_until,
            source=f"{mt5.source}+broker:unconfigured", revision=f"{mt5.revision}+none", reason=mt5.reason,
        )

__all__ = ["CalendarEvidenceComposer"]
