from service.infrastructure.mt5 import terminal_quote_schedule as reader


def test_midnight_and_week_rollover(monkeypatch, tmp_path):
    monkeypatch.setenv("MT5_QUOTE_SCHEDULE_DIR", str(tmp_path))
    monkeypatch.setattr(reader.time, "time", lambda: 12345)
    file = tmp_path / "XAUUSDm.tsv"
    file.write_text("v1\tDemo\tXAUUSDm\t12340\t1\n0\t82800\t3600\n")
    get = lambda: reader.read_terminal_quote_schedule("XAUUSDm", "Demo", "UTC")
    assert get()["sessions"] == [
        {"weekday": 6, "start": 82800, "end": 86400},
        {"weekday": 0, "start": 0, "end": 3600},
    ]
    assert reader.read_terminal_quote_schedule("XAUUSDm", "Other", "UTC")["state"] == "unknown"
    monkeypatch.setattr(reader.time, "time", lambda: 13000)
    assert get()["reason"] == "expired_snapshot"


def test_partial_export_and_unknown_timezone(monkeypatch, tmp_path):
    monkeypatch.setenv("MT5_QUOTE_SCHEDULE_DIR", str(tmp_path))
    monkeypatch.setattr(reader.time, "time", lambda: 12000)
    file = tmp_path / "XAUUSDm.tsv"
    file.write_text("v1\tDemo\tXAUUSDm\t12000\t2\n1\t0\t86400\n")
    assert reader.read_terminal_quote_schedule("XAUUSDm", "Demo", "UTC")["state"] == "unknown"
    assert reader.read_terminal_quote_schedule("XAUUSDm", "Demo", "invalid")["state"] == "unknown"
