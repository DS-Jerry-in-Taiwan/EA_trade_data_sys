"""Composition-root boundaries for history calendar evidence."""

from types import SimpleNamespace

from service.entrypoints import history_worker
from service.infrastructure.mt5.calendar import UnconfiguredCalendar, UnknownCalendar
from service.infrastructure.mt5.calendar_composer import CalendarEvidenceComposer
from service.infrastructure.mt5.mt5_session_calendar import MT5SessionCalendarAdapter
from service.infrastructure.mt5.quote_session_calendar import QuoteScheduleSessionProvider


def _settings(calendar=None):
    return SimpleNamespace(
        history_service=SimpleNamespace(calendar=calendar or {"enabled": False}),
    )


def test_history_composition_always_injects_fail_closed_calendar(monkeypatch):
    created = {}

    class FakeHistoryService:
        def __init__(self, *, settings):
            self.mt5_client = object()
            self.calendar_adapter = None
            created["service"] = self

    monkeypatch.setattr(history_worker, "HistoryService", FakeHistoryService)
    service = history_worker.build_history_service(settings=_settings())

    assert service is created["service"]
    assert isinstance(service.calendar_adapter, CalendarEvidenceComposer)
    assert isinstance(service.calendar_adapter.mt5_sessions, MT5SessionCalendarAdapter)
    assert isinstance(service.calendar_adapter.broker_calendar, UnknownCalendar)
    # Issue 176: the MT5 source reads exported quote sessions, and a disabled
    # broker calendar is "unconfigured" rather than a failed source.
    assert isinstance(service.calendar_adapter.mt5_sessions.session_provider, QuoteScheduleSessionProvider)
    assert isinstance(service.calendar_adapter.broker_calendar, UnconfiguredCalendar)
    # Issue 190: the provider reads proven retro windows that the worker's
    # prover writes, through the same store and schedule cache.
    from service.infrastructure.mt5.retro_schedule import RetroWindowProver
    provider = service.calendar_adapter.mt5_sessions.session_provider
    assert isinstance(service.retro_prover, RetroWindowProver)
    assert service.retro_prover.retro_store is provider.retro_store
    assert service.retro_prover.window_store is provider.store


def test_history_composition_preserves_injected_evidence_sources(monkeypatch):
    class FakeHistoryService:
        def __init__(self, *, settings):
            self.mt5_client = object()
            self.calendar_adapter = None

    mt5_source = object()
    broker_source = object()
    monkeypatch.setattr(history_worker, "HistoryService", FakeHistoryService)
    service = history_worker.build_history_service(
        settings=_settings({"enabled": True, "complete": True}),
        mt5_sessions=mt5_source,
        broker_calendar=broker_source,
    )

    assert service.calendar_adapter.mt5_sessions is mt5_source
    assert service.calendar_adapter.broker_calendar is broker_source


def test_history_composition_uses_the_broker_exceptions_file_from_settings(monkeypatch):
    """Issue 191: production settings enable the exceptions-only source."""
    from pathlib import Path

    from service.config import load_settings
    from service.infrastructure.mt5.broker_exceptions import BrokerExceptionCalendar

    class FakeHistoryService:
        def __init__(self, *, settings):
            self.mt5_client = object()
            self.calendar_adapter = None

    monkeypatch.setattr(history_worker, "HistoryService", FakeHistoryService)
    settings = load_settings(Path(__file__).parents[2] / "config" / "settings.yaml")
    service = history_worker.build_history_service(settings=settings)
    broker = service.calendar_adapter.broker_calendar
    assert isinstance(broker, BrokerExceptionCalendar)
    assert broker.error == ""
    assert broker.revision.startswith("exc:")
