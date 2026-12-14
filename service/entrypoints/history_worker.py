"""Executable composition root for the history worker process."""

import os
import signal

from service.config import load_settings
from service.history.worker import HistoryService, _handle_shutdown_signal
from service.infrastructure.mt5.calendar import calendar_from_mapping
from service.infrastructure.mt5.calendar_composer import CalendarEvidenceComposer
from service.infrastructure.mt5.calendar import UnknownCalendar
from service.infrastructure.mt5.mt5_session_calendar import MT5SessionCalendarAdapter
from service.infrastructure.mt5.quote_session_calendar import (
    QuoteScheduleSessionProvider,
    QuoteScheduleWindowStore,
    owner_quote_schedule_fetcher,
)
from service.infrastructure.mt5.retro_schedule import RetroWindowProver, RetroWindowStore


def build_history_service(config_path=None, *, settings=None,
                          mt5_sessions=None, broker_calendar=None):
    """Build the history process with one, fail-closed calendar seam.

    The process owns the MT5 client, so the optional MT5 session source is
    attached to that client after construction.  Calendar evidence is always
    represented by ``CalendarEvidenceComposer``; disabled or incomplete
    production configuration therefore becomes an explicit ``UnknownCalendar``
    result instead of silently bypassing gap qualification.

    ``mt5_sessions`` and ``broker_calendar`` are injectable for the eventual
    MQL5 bridge and broker evidence adapters and for deterministic tests.  No
    credentials or runtime state are read by this assembly function.
    """
    settings = settings or load_settings(config_path)
    service = HistoryService(settings=settings)
    configured_broker = broker_calendar
    if configured_broker is None:
        configured_broker = calendar_from_mapping(settings.history_service.calendar)
    configured_mt5 = mt5_sessions
    if configured_mt5 is None:
        # The terminal's exported weekly sessions are evidence only inside
        # the observed validity window of their revision (issue 176).
        window_store = QuoteScheduleWindowStore(os.environ.get(
            "MT5_QUOTE_WINDOW_PATH", "/run/trade-data/quote-schedule-windows.json"))
        # Issue 190: proven retroactive windows, computed from fetched bars.
        retro_store = RetroWindowStore(os.environ.get(
            "MT5_QUOTE_RETRO_PATH", "/run/trade-data/quote-schedule-retro.json"))
        session_provider = QuoteScheduleSessionProvider(
            owner_quote_schedule_fetcher(service.mt5_client),
            window_store,
            retro_store=retro_store,
        )
        service.retro_prover = RetroWindowProver(
            session_provider.schedule, window_store, retro_store)
        configured_mt5 = MT5SessionCalendarAdapter(
            mt5_client=service.mt5_client,
            symbol_resolver=service.mt5_client,
            session_provider=session_provider,
        )
    service.calendar_adapter = CalendarEvidenceComposer(
        mt5_sessions=configured_mt5 or UnknownCalendar(),
        broker_calendar=configured_broker or UnknownCalendar(),
    )
    return service


def main():
    service = build_history_service()
    signal.signal(signal.SIGTERM, _handle_shutdown_signal)
    signal.signal(signal.SIGINT, _handle_shutdown_signal)
    try:
        service.run()
    finally:
        service.close()


if __name__ == "__main__":
    main()
