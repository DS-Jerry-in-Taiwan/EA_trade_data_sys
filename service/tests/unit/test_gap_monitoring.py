"""Issue 199: gap monitoring alerts once per new gap and never blocks."""

from datetime import datetime, timezone

from service.gateway.app import _update_gap_metrics
from service.history.worker import HistoryService
from service.tests.unit.test_history_service import (
    FakeMT5Client, _bar, _write_config,
)


class FakeCounter:
    def __init__(self):
        self.counts = {}

    def labels(self, **labels):
        key = tuple(sorted(labels.items()))
        counter = self

        class _Child:
            def inc(self, amount=1):
                counter.counts[key] = counter.counts.get(key, 0) + amount

            def set(self, value):
                counter.counts[key] = value

        return _Child()

    def clear(self):
        self.counts.clear()


class FakeMetrics:
    def __init__(self):
        self.history_gap_alerts_total = FakeCounter()
        self.history_gaps = FakeCounter()


def _gap(start, end, classification):
    return {"start": start, "end": end, "session_close": None,
            "session_reopen": None, "classification": classification}


def _worker(tmp_path, rates=()):
    config = tmp_path / "settings.yaml"
    _write_config(config, tmp_path / "history", timeframes=["H1"], minimum_bars={"H1": 2})
    worker = HistoryService(config_path=config, mt5_client=FakeMT5Client(list(rates)))
    worker.metrics = FakeMetrics()
    return worker


def _alerts(worker):
    return worker.metrics.history_gap_alerts_total.counts


def test_new_unexpected_gap_is_reported_once_across_cycles(tmp_path, capsys):
    worker = _worker(tmp_path)
    gaps = [
        _gap("2026-12-08T21:00:00Z", "2026-12-08T23:00:00Z", "unknown"),
        _gap("2026-12-09T01:00:00Z", "2026-12-09T03:00:00Z", "expected_session_break"),
        _gap("2026-12-09T04:00:00Z", "2026-12-09T06:00:00Z", "cache_backfill_gap"),
    ]
    for _ in range(3):
        worker._report_new_gaps("BTC", "H1", gaps)

    assert _alerts(worker) == {
        (("classification", "unknown"), ("symbol", "BTC"), ("timeframe", "H1")): 1,
        (("classification", "cache_backfill_gap"), ("symbol", "BTC"), ("timeframe", "H1")): 1,
    }
    warnings = [line for line in capsys.readouterr().out.splitlines()
                if "WARNING history gap" in line]
    assert len(warnings) == 2
    assert ("symbol=BTC timeframe=H1 classification=unknown "
            "start=2026-12-08T21:00:00Z end=2026-12-08T23:00:00Z") in warnings[0]


def test_reclassified_gap_is_not_reported_again_and_new_gap_is(tmp_path):
    worker = _worker(tmp_path)
    first = _gap("2026-12-08T21:00:00Z", "2026-12-08T23:00:00Z", "unknown")
    worker._report_new_gaps("BTC", "H1", [first])
    # Evidence later proves the gap is a session break: no new alert.
    worker._report_new_gaps("BTC", "H1", [dict(first, classification="expected_session_break")])
    # A gap on another series is new for that series.
    worker._report_new_gaps("XAUUSDm", "H1", [first])
    # A new gap on the first series is reported.
    second = _gap("2026-12-09T21:00:00Z", "2026-12-09T23:00:00Z", "unknown")
    worker._report_new_gaps("BTC", "H1", [first, second])
    assert sum(_alerts(worker).values()) == 3


def test_reported_gaps_stay_bounded_and_restart_reports_once_more(tmp_path):
    worker = _worker(tmp_path)
    gap = _gap("2026-12-08T21:00:00Z", "2026-12-08T23:00:00Z", "unknown")
    worker._report_new_gaps("BTC", "H1", [gap])
    # Retention drops the gap: it is forgotten.
    worker._report_new_gaps("BTC", "H1", [])
    assert worker._reported_gaps[("BTC", "H1")] == set()
    restarted = _worker(tmp_path)
    restarted._report_new_gaps("BTC", "H1", [gap])
    assert sum(_alerts(restarted).values()) == 1


def test_monitoring_failure_does_not_raise(tmp_path):
    worker = _worker(tmp_path)

    class Broken:
        def labels(self, **_):
            raise RuntimeError("registry down")

    worker.metrics.history_gap_alerts_total = Broken()
    worker._report_new_gaps("BTC", "H1", [_gap("a", "b", "unknown"), "not-a-gap"])
    worker._report_new_gaps("BTC", "H1", None)


def test_fetch_cycle_alerts_once_and_series_stays_ready(tmp_path):
    """A gap in fetched bars is reported once; the series is still ready."""
    rates = [_bar("2026-12-08T19:00:00Z"), _bar("2026-12-08T20:00:00Z"),
             _bar("2026-12-08T23:00:00Z"), _bar("2026-12-09T00:00:00Z")]
    worker = _worker(tmp_path, rates)
    now = datetime(2026, 12, 9, 3, 0, tzinfo=timezone.utc)
    worker.fetch_incremental(now=now)
    worker.fetch_incremental(now=now)

    status = worker.get_sync_status()["BTC:H1"]
    assert status["state"] == "ready"
    assert [gap["classification"] for gap in status["gaps"]] == ["unknown"]
    assert _alerts(worker) == {
        (("classification", "unknown"), ("symbol", "BTC"), ("timeframe", "H1")): 1,
    }


def test_gateway_exports_gap_counts_per_series():
    metrics = FakeMetrics()
    metrics.history_gaps.counts[(("classification", "unknown"), ("series", "OLD:H1"))] = 4
    status = {"cache_readiness": {
        "BTC:H1": {"gaps": [
            _gap("2026-12-08T21:00:00Z", "2026-12-08T23:00:00Z", "unknown"),
            _gap("2026-12-09T01:00:00Z", "2026-12-09T03:00:00Z", "expected_session_break"),
        ]},
        "BAD:H1": "not-a-dict",
    }}
    _update_gap_metrics(metrics, status)
    assert metrics.history_gaps.counts == {
        (("classification", "cache_backfill_gap"), ("series", "BTC:H1")): 0,
        (("classification", "expected_session_break"), ("series", "BTC:H1")): 1,
        (("classification", "unknown"), ("series", "BTC:H1")): 1,
    }
    # Missing status clears stale series; a metrics object without the gauge is ignored.
    _update_gap_metrics(metrics, {"state": "unknown"})
    assert metrics.history_gaps.counts == {}
    _update_gap_metrics(object(), status)
