"""Broker timezone reaches the session owner only with documented provenance."""
import importlib
import sys
from types import SimpleNamespace

from service.config import load_settings
from service.infrastructure.mt5 import terminal_quote_schedule as reader


def _settings(tmp_path, body):
    path = tmp_path / "settings.yaml"
    path.write_text(body, encoding="utf-8")
    return load_settings(path, environ={})


def _build_owner(monkeypatch, broker_time):
    captured = {}

    class FakeOwner:
        def __init__(self, **kwargs):
            captured.update(kwargs)

        def stop(self):
            pass

    settings = SimpleNamespace(
        tick_service=SimpleNamespace(symbols=("XAUUSDm",)),
        history_service=SimpleNamespace(symbols=()),
        symbol_aliases={}, symbol_routing=None, broker_time=broker_time,
    )
    monkeypatch.setattr("service.config.load_settings", lambda: settings)
    monkeypatch.setattr(
        "service.infrastructure.mt5.session_owner.SessionOwner", FakeOwner
    )
    monkeypatch.setitem(
        sys.modules, "service.infrastructure.mt5.client",
        SimpleNamespace(MT5Client=lambda **_: object()),
    )
    monkeypatch.setattr("atexit.register", lambda *_: None)
    monkeypatch.delitem(sys.modules, "service.entrypoints.session_owner", raising=False)
    importlib.import_module("service.entrypoints.session_owner")
    monkeypatch.delitem(sys.modules, "service.entrypoints.session_owner", raising=False)
    return captured


def test_entrypoint_passes_documented_timezone(monkeypatch, tmp_path):
    broker_time = _settings(
        tmp_path, "broker_time: {timezone: UTC, source: 'raw tick vs UTC check'}\n"
    ).broker_time
    assert _build_owner(monkeypatch, broker_time)["broker_timezone"] == "UTC"


def test_entrypoint_withholds_default_timezone(monkeypatch, tmp_path):
    broker_time = _settings(tmp_path, "connection: {port: 8001}\n").broker_time
    assert _build_owner(monkeypatch, broker_time)["broker_timezone"] is None


def _snapshot(monkeypatch, tmp_path):
    monkeypatch.setenv("MT5_QUOTE_SCHEDULE_DIR", str(tmp_path))
    monkeypatch.setattr(reader.time, "time", lambda: 12000)
    (tmp_path / "XAUUSDm.tsv").write_text("v1\tDemo\tXAUUSDm\t12000\t1\n1\t0\t86400\n")


def test_documented_timezone_yields_known_schedule(monkeypatch, tmp_path):
    _snapshot(monkeypatch, tmp_path)
    broker_time = _settings(
        tmp_path, "broker_time: {timezone: UTC, source: 'raw tick vs UTC check'}\n"
    ).broker_time
    result = reader.read_terminal_quote_schedule(
        "XAUUSDm", "Demo", broker_time.documented_timezone
    )
    assert result["state"] == "known"
    assert result["timezone"] == "UTC"


def test_default_timezone_yields_unknown_schedule(monkeypatch, tmp_path):
    _snapshot(monkeypatch, tmp_path)
    broker_time = _settings(tmp_path, "connection: {port: 8001}\n").broker_time
    result = reader.read_terminal_quote_schedule(
        "XAUUSDm", "Demo", broker_time.documented_timezone
    )
    assert result["state"] == "unknown"
    assert result["reason"] == "broker_timezone_unknown"
