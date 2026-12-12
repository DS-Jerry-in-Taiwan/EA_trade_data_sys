from datetime import datetime, timezone
from datetime import timedelta
from types import SimpleNamespace

import pytest

from service.config.time import BrokerTimeSettings
from service.replay_export import ReplayExportError, build_bundle


UTC = timezone.utc
BROKER_TIME = BrokerTimeSettings(source="mt5-server-time")
START = datetime(2024, 1, 2, 12, 0, tzinfo=UTC)
END = datetime(2024, 1, 2, 12, 5, tzinfo=UTC)


def _epoch(value: datetime) -> float:
    return value.timestamp()


def deal(*, ticket, order=20, when=START, entry=0, typ=0, symbol="XAUUSD", **changes):
    values = dict(
        ticket=ticket,
        order=order,
        position_id=77,
        symbol=symbol,
        type=typ,
        entry=entry,
        volume=0.1,
        price=2300.5,
        profit=12.25,
        commission=-0.5,
        swap=-0.1,
        fee=-0.05,
        time=_epoch(when),
        time_msc=int(_epoch(when) * 1000),
        comment="fill",
    )
    values.update(changes)
    return SimpleNamespace(**values)


def order(*, ticket=20, when=START, symbol="XAUUSD", **changes):
    values = dict(
        ticket=ticket,
        symbol=symbol,
        type=0,
        state=4,
        volume_initial=0.2,
        volume_current=0.0,
        price_open=2300.0,
        price_current=2301.0,
        time_setup=_epoch(when),
        time_done=_epoch(when),
        comment="entry",
    )
    values.update(changes)
    return SimpleNamespace(**values)


def bar(when=START, **changes):
    values = dict(
        time=_epoch(when),
        open=2300.0,
        high=2302.0,
        low=2299.0,
        close=2301.0,
        tick_volume=12,
        spread=3,
        real_volume=0,
    )
    values.update(changes)
    return SimpleNamespace(**values)


class FakeClient:
    def __init__(self, *, deals=(), orders=None, bars=(), fingerprint="acct-a", generations=(3, 3), native="XAUUSD"):
        self.deals = deals
        self.orders = {} if orders is None else orders
        self.bars = bars
        self.fingerprint = fingerprint
        self.generations = list(generations)
        self.native = native
        self.calls = []
        self.mt5 = SimpleNamespace(
            TIMEFRAME_M5=5,
            symbols_get=self._symbols,
            history_deals_get=self._deals,
            history_orders_get=self._orders,
            copy_rates_range=self._bars,
        )

    def ensure_connected(self):
        return True

    def session_status(self, refresh=False):
        generation = self.generations.pop(0) if len(self.generations) > 1 else self.generations[0]
        return {
            "ready": True,
            "fingerprint": {"id": self.fingerprint, "server": "DemoBroker-1"},
            "generation": generation,
        }

    def resolve(self, symbol):
        self.calls.append(("resolve", symbol))
        return self.native

    def _symbols(self):
        self.calls.append(("symbols",))
        return [SimpleNamespace(name=self.native)]

    def call(self, fn):
        self.calls.append("call")
        return fn(self.mt5)

    def _deals(self, *_args, **_kwargs):
        return self.deals

    def _orders(self, *, ticket):
        value = self.orders.get(ticket, ())
        return value

    def _bars(self, symbol, timeframe, start, end):
        self.calls.append(("bars", symbol, timeframe, start, end))
        return self.bars


def build(client, **kwargs):
    options = dict(
        expected_fingerprint="acct-a",
        symbol=client.native,
        start=START,
        end=END,
        timeframe="M5",
        broker_time=BROKER_TIME,
    )
    options.update(kwargs)
    return build_bundle(client, **options)


def test_normalizes_native_symbol_and_millisecond_utc_boundary():
    at_start = deal(ticket=1, when=START.replace(microsecond=123000), symbol="xAuUSDm.pro")
    at_end = deal(ticket=2, when=END, symbol="xAuUSDm.pro")
    client = FakeClient(
        deals=[at_start, at_end], orders={20: [order()]}, bars=[bar()],
        native="xAuUSDm.pro",
    )

    result = build(client)

    assert [row["deal_id"] for row in result["deals.csv"]] == [1]
    assert result["deals.csv"][0]["time"] == "2024-01-02T12:00:00.123Z"
    assert ("symbols",) in client.calls
    bar_call = next(call for call in client.calls if isinstance(call, tuple) and call[0] == "bars")
    assert bar_call[1:3] == ("xAuUSDm.pro", 5)


def test_preserves_multiple_fills_and_order_set_up_before_window():
    first = deal(ticket=1, order=20, when=START, volume=0.1, profit=2, commission=-0.2, swap=-0.1)
    second = deal(ticket=2, order=20, when=START + timedelta(seconds=2), volume=0.1, profit=-1, commission=-0.3, swap=0.0)
    client = FakeClient(
        deals=[first, second],
        orders={20: [order(ticket=20, when=START - timedelta(days=6))]},
        bars=[bar()],
    )

    result = build(client)

    assert [row["deal_id"] for row in result["deals.csv"]] == [1, 2]
    assert result["deals.csv"][0]["profit"] == pytest.approx(2)
    assert result["deals.csv"][0]["commission"] == pytest.approx(-0.2)
    assert result["deals.csv"][0]["swap"] == pytest.approx(-0.1)
    assert result["deals.csv"][0]["fee"] == pytest.approx(-0.05)
    assert result["deals.csv"][1]["profit"] == pytest.approx(-1)
    assert result["deals.csv"][1]["commission"] == pytest.approx(-0.3)
    assert [row["order_id"] for row in result["orders.csv"]] == [20]
    assert result["orders.csv"][0]["time"] == "2023-12-27T12:00:00.000Z"


def test_session_fingerprint_and_generation_are_bound_to_entire_read():
    with pytest.raises(ReplayExportError) as mismatch:
        build(FakeClient(fingerprint="other"))
    assert mismatch.value.code == "session_mismatch"

    drifting = FakeClient(generations=(3, 4), deals=[], orders={}, bars=[])
    with pytest.raises(ReplayExportError) as changed:
        build(drifting)
    assert changed.value.code == "session_changed_during_export"


def test_none_history_results_are_errors_but_empty_sequences_are_valid():
    empty = build(FakeClient(deals=[], orders={}, bars=[]))
    assert empty["deals.csv"] == []
    assert empty["orders.csv"] == []
    assert empty["bars.csv"] == []

    for field, code in (("deals", "deals_read_failed"), ("bars", "bars_read_failed")):
        kwargs = {field: None}
        with pytest.raises(ReplayExportError) as error:
            build(FakeClient(**kwargs))
        assert error.value.code == code

    client = FakeClient(deals=[deal(ticket=1)], orders={20: None}, bars=[bar()])
    with pytest.raises(ReplayExportError) as error:
        build(client)
    assert error.value.code == "orders_read_failed"


def test_manifest_marks_calendar_coverage_incomplete_and_keeps_identity_opaque():
    result = build(FakeClient(deals=[], orders={}, bars=[]))
    manifest = result["manifest.json"]

    assert manifest["coverage"]["complete"] is False
    assert manifest["coverage"]["closed_bars_only"] is True
    assert manifest["account"] != "acct-a"
    assert "acct-a" not in str(manifest)
    assert result["diagnostics"]["status"] == "empty"


def test_export_does_not_infer_stop_loss_or_start_flat():
    result = build(FakeClient(deals=[deal(ticket=1)], orders={20: [order()]}, bars=[]))
    assert "start_flat" not in result["manifest.json"]
    assert result["orders.csv"][0]["stop_loss"] == ""


def test_missing_referenced_order_is_counted_not_invented():
    result = build(FakeClient(deals=[deal(ticket=1, order=20)], orders={}, bars=[]))

    assert result["orders.csv"] == []
    assert result["manifest.json"]["missing_referenced_orders"] == 1
    assert result["diagnostics"]["missing_referenced_orders"] == 1
    assert result["diagnostics"]["status"] == "partial"


def test_independent_accounting_deals_are_excluded_and_counted():
    balance = deal(ticket=9, order=0, typ=2, symbol="", entry=0, profit=100.0)
    trade = deal(ticket=1, order=20)
    result = build(FakeClient(deals=[balance, trade], orders={20: [order()]}, bars=[]))

    assert [row["deal_id"] for row in result["deals.csv"]] == [1]
    assert result["manifest.json"]["excluded_independent_accounting_deals"] == 1
    assert result["diagnostics"]["excluded_independent_accounting_deals"] == 1
