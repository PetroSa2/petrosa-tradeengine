"""#1032: a stop whose fill could not be read gets its profit from the exchange's fills later, once."""

from __future__ import annotations

import json
import logging
from collections.abc import Iterator
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

import tradeengine.dispatcher as dispatcher_module
import tradeengine.position_manager as position_module
from shared.trading_store_client import TradingStoreClient
from tradeengine.dispatcher import Dispatcher, OCOManager
from tradeengine.open_row_reconciler import OpenRowReconciler
from tradeengine.position_manager import PositionManager
from tradeengine.services.data_manager_client import APIError
from tradeengine.services.execution_event_publisher import execution_event_publisher
from tradeengine.strategy_position_manager import StrategyPositionManager

OPENED = datetime.now(UTC) - timedelta(hours=5)
ENTRY = {1: 100.0, 2: 102.0}
ALGO_ID = "55"


def _ms(when: datetime) -> int:
    return int(when.timestamp() * 1000)


def _fill(
    order: int | str = 801,
    qty: float = 1.0,
    price: float = 107.0,
    ago: float = 0.5,
    **extra: Any,
) -> dict[str, Any]:
    return {
        "symbol": "BTCUSDT",
        "id": order,
        "orderId": order,
        "side": "SELL",
        "positionSide": "LONG",
        "price": str(price),
        "qty": str(qty),
        "realizedPnl": str((price - 100.0) * qty),
        "commission": str(0.1 * qty),
        "commissionAsset": "USDT",
        "time": _ms(datetime.now(UTC)) - int(ago * 1000),
        **extra,
    }


def _entry_fill(n: int) -> dict[str, Any]:
    opened = _ms(OPENED + timedelta(minutes=n))
    return _fill(
        900 + n, price=ENTRY[n], side="BUY", realizedPnl="0", commission="0"
    ) | {"time": opened}


class _Engine:
    """The real stop close, row managers, reconciler, day ledger and publisher; store, bus and exchange faked."""

    def __init__(self, rows: int = 1) -> None:
        self.sent: list[dict[str, Any]] = []
        self.fills: list[dict[str, Any]] | None = None
        self.reads = 0
        self.fetched_from = 0
        self.clock_ahead = 61.0
        self.held = 0.0  # the exchange quantity of the side
        self.days: dict[str, float] = {}
        self.pm = PositionManager()
        self.spm = StrategyPositionManager()
        for n in range(1, rows + 1):
            opened = OPENED + timedelta(minutes=n)
            self.pm.position_records[f"P{n}"] = {
                "position_id": f"P{n}",
                "strategy_id": "S",
                "symbol": "BTCUSDT",
                "position_side": "LONG",
                "quantity": 1.0,
                "entry_quantity": 1.0,
                "entry_price": ENTRY[n],
                "entry_time": opened,
                "entry_order_id": f"90{n}",
                "status": "open",
            }
            self.spm.strategy_positions[f"sp{n}"] = {
                "strategy_position_id": f"sp{n}",
                "strategy_id": "S",
                "position_id": f"P{n}",
                "symbol": "BTCUSDT",
                "side": "LONG",
                "entry_quantity": 1.0,
                "entry_price": ENTRY[n],
                "entry_time": opened,
                "entry_order_id": f"90{n}",
                "status": "open",
                "exchange_position_key": "BTCUSDT_LONG",
                "client_order_id": f"cio-{n}",
            }
        self.dispatcher = Dispatcher.__new__(Dispatcher)
        self.dispatcher.position_manager = self.pm
        self.oco = OCOManager(
            MagicMock(), logging.getLogger("oco-1032"), self.dispatcher
        )
        self.reconciler = OpenRowReconciler(
            self.pm,
            mode="close",
            fills_fetcher=self.fetch,
            clock=lambda: datetime.now(UTC).timestamp() + self.clock_ahead,
        )
        self.store = AsyncMock()
        self.store.get_position.return_value = None
        self.store.update_position.return_value = SimpleNamespace(ok=True)
        self.store.correct_closed_position.return_value = SimpleNamespace(ok=True)
        self.store.get_daily_pnl.side_effect = lambda day: self.days.get(day, 0.0)
        self.store.update_daily_pnl.side_effect = self.write_day

    async def write_day(self, day: str, value: float, *_: Any, **__: Any) -> Any:
        self.days[day] = value
        return SimpleNamespace(ok=True)

    async def publish(self, _subject: str, data: bytes) -> None:
        self.sent.append(json.loads(data))

    async def fetch(self, _symbol: str, start: int) -> list[dict[str, Any]]:
        self.reads += 1
        self.fetched_from = start
        if self.fills is None:
            raise RuntimeError("exchange read failed")
        return list(self.fills)

    async def stop(self, n: int = 1, quantity: float = 1.0, algo: str = ALGO_ID) -> Any:
        """A protective stop fills and its fill read fails."""
        pair = {
            "position_id": f"P{n}",
            "strategy_position_id": f"sp{n}",
            "symbol": "BTCUSDT",
            "position_side": "LONG",
            "entry_price": ENTRY[n],
            "quantity": quantity,
            "sl_order_id": algo,
            "tp_order_id": None,
            "sl_is_algo": True,
            "status": "active",
        }
        await self.oco._close_position_on_oco_completion(
            f"P{n}", algo, "stop_loss", pair, self.dispatcher
        )
        return self.pm.position_records[f"P{n}"]

    async def reconcile(self, passes: int = 1) -> None:
        for _ in range(passes):
            await self.reconciler.reconcile(
                {("BTCUSDT", "LONG"): {"positionAmt": str(self.held)}}
            )

    def today(self) -> float:
        return self.days[datetime.now(UTC).date().isoformat()]

    def closes(self) -> list[dict[str, Any]]:
        return [e for e in self.sent if e["event_type"] == "position_closed"]


@pytest.fixture
def engine(request: pytest.FixtureRequest) -> Iterator[_Engine]:
    built = _Engine(getattr(request, "param", 1))
    nats = MagicMock(is_connected=True, is_closed=False, publish=built.publish)
    execution_event_publisher._published_idempotency_keys.clear()
    saved = AsyncMock(return_value=SimpleNamespace(ok=True))
    manager = "tradeengine.strategy_position_manager.strategy_position_manager"
    with (
        patch.object(
            execution_event_publisher, "_ensure_connected", AsyncMock(return_value=nats)
        ),
        patch.object(dispatcher_module, "strategy_position_manager", built.spm),
        patch(manager, built.spm),
        patch.object(position_module, "position_client", built.store),
        patch.object(built.spm, "_update_strategy_position_closure", AsyncMock()),
        patch.object(built.spm, "_close_contribution", AsyncMock()),
        patch.object(built.spm, "_reduce_exchange_position", AsyncMock()),
        patch.object(built.spm, "_persist_call", saved),
        patch.object(
            built.oco, "_fetch_oco_exit_details", side_effect=RuntimeError("down")
        ),
        patch.object(built.oco, "exit_rp", return_value=None),
        patch.object(built.oco, "_emit_oco_exit_filled_event", AsyncMock()),
        patch.object(built.pm, "_export_position_closed_metrics", AsyncMock()),
    ):
        yield built
    execution_event_publisher._published_idempotency_keys.clear()


def _unknown(row: dict[str, Any]) -> bool:
    return row["pnl"] is None and row["pnl_unknown"] is True


@pytest.mark.asyncio
async def test_a_stop_gets_its_profit_once_the_fills_are_readable(
    engine: _Engine,
) -> None:
    row = await engine.stop()
    await engine.reconcile()
    assert _unknown(row) and row["exit_order_id"] == ALGO_ID
    assert engine.today() == 0.0

    engine.fills = [_entry_fill(1), _fill(801)]
    await engine.reconcile()
    booked = dict(row)
    assert (row["pnl"], row["pnl_unknown"], row["exit_order_id"]) == (7.0, False, "801")
    assert (row["exit_price"], row["final_commission"]) == (107.0, 0.1)
    assert row["pnl_after_fees"] == pytest.approx(6.9)
    assert row["pnl_pct"] == pytest.approx(7.0)
    assert engine.today() == pytest.approx(6.9)
    assert engine.pm.daily_pnl == pytest.approx(6.9)

    reads = engine.reads
    await engine.reconcile(3)
    assert row == booked
    assert engine.today() == pytest.approx(6.9)
    assert engine.reads == reads
    engine.store.correct_closed_position.assert_awaited_once()


@pytest.mark.asyncio
@pytest.mark.parametrize("engine", [2], indirect=True)
async def test_two_rows_closed_by_one_stop_both_get_their_profit(
    engine: _Engine,
) -> None:
    first = await engine.stop(quantity=2.0)
    second = engine.pm.position_records["P2"]
    engine.fills = [
        _entry_fill(1),
        _entry_fill(2),
        _fill(801, qty=2.0, realizedPnl="12.0"),
    ]
    await engine.reconcile(2)
    assert [r["pnl"] for r in (first, second)] == [7.0, 5.0]
    assert [r["pnl_unknown"] for r in (first, second)] == [False, False]
    assert [r["exit_order_id"] for r in (first, second)] == ["801", "801"]
    assert engine.today() == pytest.approx(12.0 - 0.2)

    booked = dict(first), dict(second)
    await engine.reconcile(3)
    assert (first, second) == booked
    assert engine.today() == pytest.approx(11.8)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "specs",
    [
        pytest.param([{"qty": 0.5}], id="fill_too_small"),
        pytest.param([{"qty": 2.0}], id="fill_too_big"),
        pytest.param([{}, {"order": 802}], id="two_orders"),
        pytest.param([{}, {"order": 802, "qty": 0.5}], id="two_orders_one_fits"),
        pytest.param([], id="no_fill"),
        pytest.param(None, id="still_unreadable"),
        pytest.param([{"realizedPnl": None}], id="profit_missing"),
        pytest.param([{"realizedPnl": "NaN"}], id="profit_nan"),
        pytest.param([{"price": 100.3, "realizedPnl": None}], id="small_one_missing"),
        pytest.param([{"realizedPnl": "60"}], id="profit_disagrees"),
        pytest.param([{"side": "BUY"}], id="not_a_close"),
        pytest.param([{"positionSide": "SHORT"}], id="other_side"),
        pytest.param([{"ago": 90.0}], id="too_early"),
        pytest.param([{}, {"order": 802, "ago": 300.0}], id="older_free_order"),
        pytest.param(
            [{"ago": -0.3}, {"order": 802, "price": 104.0, "ago": 5.0}],
            id="the_real_stop_just_after_the_exit_time_and_a_rival",
        ),
        pytest.param(
            [{"ago": -0.3}], id="the_real_stop_alone_just_after_the_exit_time"
        ),
    ],
)
async def test_an_unproven_fill_leaves_the_row_unknown_and_names_it_once(
    engine: _Engine,
    specs: list[dict[str, Any]] | None,
    caplog: pytest.LogCaptureFixture,
) -> None:
    row = await engine.stop()
    engine.fills = None if specs is None else [_fill(**s) for s in specs]
    with caplog.at_level(logging.WARNING):
        await engine.reconcile(3)
    assert _unknown(row)
    assert engine.today() == 0.0
    engine.store.correct_closed_position.assert_not_awaited()
    named = [r for r in caplog.records if "UNKNOWN_STOP_PNL" in r.getMessage()]
    assert len(named) == 1
    assert named[0].levelno == logging.WARNING
    assert "P1" in named[0].getMessage()


@pytest.mark.asyncio
@pytest.mark.parametrize("engine", [2], indirect=True)
async def test_one_order_that_fits_two_rows_prices_neither(engine: _Engine) -> None:
    rows = [await engine.stop(1), await engine.stop(2, algo="56")]
    engine.fills = [_fill(801)]
    await engine.reconcile(2)
    assert all(_unknown(r) for r in rows)
    assert engine.today() == 0.0


@pytest.mark.asyncio
@pytest.mark.parametrize("engine", [2], indirect=True)
async def test_an_order_another_row_booked_is_not_used_again(engine: _Engine) -> None:
    row = await engine.stop(1)
    await engine.pm.record_position_close(
        position_id="P2",
        exit_price=107.0,
        exit_qty=1.0,
        exit_order_id="801",
        exit_time=datetime.now(UTC),
        close_reason="stop_loss",
        commission=0.1,
    )
    before = engine.today()
    engine.fills = [_fill(801)]
    await engine.reconcile(2)
    assert _unknown(row)
    assert engine.today() == before


@pytest.mark.asyncio
@pytest.mark.parametrize("engine", [2], indirect=True)
async def test_with_other_rows_open_the_row_is_priced_from_its_own_entry(
    engine: _Engine,
) -> None:
    """The exchange's profit then uses the average entry of the side (101), not this row's 100."""
    row = await engine.stop(1)
    engine.held = 1.0
    engine.fills = [_fill(801, realizedPnl="6.0")]
    await engine.reconcile(2)
    assert row["pnl"] == 7.0
    assert engine.pm.position_records["P2"]["status"] == "open"
    assert engine.today() == pytest.approx(6.9)


@pytest.mark.asyncio
@pytest.mark.parametrize("engine", [2], indirect=True)
async def test_a_row_closed_earlier_still_shifts_the_exchange_average(
    engine: _Engine,
) -> None:
    await engine.pm.record_position_close(
        position_id="P2",
        exit_price=104.0,
        exit_qty=1.0,
        exit_order_id="700",
        exit_time=datetime.now(UTC) - timedelta(minutes=5),
        close_reason="stop_loss",
        commission=0.0,
    )
    row = await engine.stop(1)
    engine.fills = [
        _fill(700, price=104.0, ago=300.0),
        _fill(801, realizedPnl="6.0"),
    ]
    await engine.reconcile(2)
    assert row["pnl"] == 7.0


@pytest.mark.asyncio
@pytest.mark.parametrize("engine", [2], indirect=True)
async def test_a_neighbour_that_left_memory_does_not_change_the_profit(
    engine: _Engine,
) -> None:
    """The exchange's 6.6 uses the average entry (100.4) of both rows, but only this row is still known."""
    engine.pm.position_records["P2"]["entry_price"] = 100.8
    del engine.pm.position_records["P1"]
    row = await engine.stop(2)
    engine.fills = [_fill(801, realizedPnl="6.6")]
    await engine.reconcile(2)
    assert row["pnl"] == pytest.approx(6.2)
    assert engine.today() == pytest.approx(6.1)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "row_changes,entry_changes,expected",
    [
        pytest.param({}, {}, 7.0, id="whole"),
        pytest.param({"entry_quantity": None}, {}, 7.0, id="opened_since_the_start"),
        pytest.param({}, {"qty": "0.5"}, 6.7, id="incomplete"),
        pytest.param({}, {"price": None}, 6.7, id="unreadable"),
        pytest.param({}, {"side": "SELL"}, 6.7, id="not_an_entry"),
        pytest.param({}, {"orderId": "999"}, 6.7, id="another_order"),
        pytest.param({"entry_order_id": None}, {"orderId": None}, 6.7, id="no_ids"),
    ],
)
async def test_the_entry_orders_own_fills_beat_an_inexact_recorded_price(
    engine: _Engine,
    row_changes: dict[str, Any],
    entry_changes: dict[str, Any],
    expected: float,
) -> None:
    filled = _ms(OPENED + timedelta(minutes=1)) - 800  # before the engine's entry time
    engine.pm.position_records["P1"].update({"entry_price": 100.3, **row_changes})
    row = await engine.stop()
    engine.fills = [_entry_fill(1) | {"time": filled, **entry_changes}, _fill(801)]
    await engine.reconcile(2)
    assert row["pnl"] == pytest.approx(expected)
    assert engine.fetched_from <= filled


@pytest.mark.asyncio
@pytest.mark.parametrize("order", ["700", ALGO_ID])
async def test_an_exit_before_the_entry_is_no_exit_of_this_row(
    engine: _Engine, order: str
) -> None:
    """The trades are read from a minute before the entry, for the entry price only."""
    opened = _ms(OPENED + timedelta(minutes=1))
    row = engine.pm.position_records["P1"]
    await engine.pm.record_position_close(
        position_id="P1",
        exit_price=None,
        exit_qty=1.0,
        exit_order_id=ALGO_ID,
        exit_time=OPENED + timedelta(minutes=1, seconds=20),
        close_reason="stop_loss",
        pnl_unknown=True,
    )
    earlier = {"price": 90.0, "commission": "5", "time": opened - 30_000}
    engine.fills = [
        _fill(order, **earlier),
        _entry_fill(1) | {"time": opened - 800},
        _fill(801, time=opened + 19_000),
    ]
    await engine.reconcile(2)
    assert (row["pnl"], row["exit_order_id"]) == (7.0, "801")
    assert (row["exit_price"], row["final_commission"]) == (107.0, 0.1)


@pytest.mark.asyncio
@pytest.mark.parametrize("own,expected", [("801", 7.0), ("999", None)])
async def test_a_known_real_order_id_needs_no_time_window(
    engine: _Engine, own: str, expected: float | None
) -> None:
    """#977: the order was named at the close, only its fill read failed."""
    await engine.pm.record_position_close(
        position_id="P1",
        exit_price=None,
        exit_qty=1.0,
        exit_order_id=own,
        exit_time=datetime.now(UTC),
        close_reason="stop_loss",
        pnl_unknown=True,
    )
    engine.fills = [_fill(801, ago=600.0), _fill(802, ago=5.0)]
    await engine.reconcile(2)
    assert engine.pm.position_records["P1"]["pnl"] == expected


@pytest.mark.asyncio
async def test_a_fresh_close_waits_until_every_fill_is_listed(engine: _Engine) -> None:
    engine.clock_ahead = 0.0
    row = await engine.stop()
    engine.fills = [_fill(801)]
    await engine.reconcile(2)
    assert _unknown(row)
    engine.clock_ahead = 61.0
    await engine.reconcile()
    assert row["pnl"] == 7.0


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "asset,day_total,status",
    [("USDT", 6.9, "known"), ("BNB", 7.0, "unknown"), (None, 7.0, "unknown")],
)
async def test_only_a_readable_usdt_fee_is_booked(
    engine: _Engine, asset: str | None, day_total: float, status: str
) -> None:
    row = await engine.stop()
    engine.fills = [_fill(801, commissionAsset=asset)]
    await engine.reconcile()
    assert (row["pnl"], row["fee_status"]) == (7.0, status)
    assert engine.today() == pytest.approx(day_total)


@pytest.mark.asyncio
async def test_a_fee_missing_on_one_trade_is_unknown_not_too_low(
    engine: _Engine,
) -> None:
    row = await engine.stop()
    engine.fills = [
        _fill(qty=0.5, id=1),
        _fill(qty=0.5, id=2, commission=None),
    ]
    await engine.reconcile()
    assert (row["pnl"], row["fee_status"]) == (7.0, "unknown")
    assert engine.today() == pytest.approx(7.0)


@pytest.mark.asyncio
async def test_a_share_of_another_quantity_is_refused(engine: _Engine) -> None:
    row = await engine.stop()
    booked = await engine.pm.record_late_stop_pnl(
        position_id="P1",
        exit_price=Decimal("107"),
        exit_quantity=Decimal("0.9"),
        realized_pnl=Decimal("6.3"),
        exit_order_id="801",
        commission=0.1,
    )
    assert booked is False
    assert _unknown(row)


@pytest.mark.asyncio
async def test_a_fee_booked_at_the_close_is_not_booked_again(engine: _Engine) -> None:
    await engine.pm.record_position_close(
        position_id="P1",
        exit_price=None,
        exit_qty=1.0,
        exit_order_id=ALGO_ID,
        exit_time=datetime.now(UTC),
        close_reason="stop_loss",
        commission=0.1,
        fee_asset="USDT",
        pnl_unknown=True,
    )
    assert engine.today() == pytest.approx(-0.1)
    engine.fills = [_fill(801)]
    await engine.reconcile(2)
    assert engine.pm.position_records["P1"]["final_commission"] == 0.1
    assert engine.today() == pytest.approx(6.9)


@pytest.mark.asyncio
async def test_a_known_part_closed_earlier_stays_in_the_row(engine: _Engine) -> None:
    row = engine.pm.position_records["P1"]
    now = datetime.now(UTC)
    part = {"position_id": "P1", "exit_qty": 0.5, "exit_time": now, "commission": 0.0}
    await engine.pm.record_position_close(
        **part, exit_price=104.0, exit_order_id="700", close_reason="cio_scale_out"
    )
    await engine.pm.record_position_close(
        **part,
        exit_price=None,
        exit_order_id=ALGO_ID,
        close_reason="stop_loss",
        pnl_unknown=True,
    )
    engine.fills = [_fill(801, qty=0.5)]
    await engine.reconcile(2)
    assert row["pnl"] == pytest.approx(2.0 + 3.5)
    assert engine.today() == pytest.approx(5.5)


@pytest.mark.asyncio
async def test_an_unknown_part_closed_earlier_keeps_the_row_unknown(
    engine: _Engine,
) -> None:
    for order in ("700", ALGO_ID):
        await engine.pm.record_position_close(
            position_id="P1",
            exit_price=None,
            exit_qty=0.5,
            exit_order_id=order,
            exit_time=datetime.now(UTC),
            close_reason="stop_loss",
            pnl_unknown=True,
        )
    engine.fills = [_fill(801, qty=0.5)]
    await engine.reconcile(2)
    assert _unknown(engine.pm.position_records["P1"])
    assert engine.today() == 0.0


@pytest.mark.asyncio
async def test_the_profit_goes_to_the_day_the_row_closed(engine: _Engine) -> None:
    closed = datetime.now(UTC).replace(hour=0, minute=0, second=0) - timedelta(
        minutes=1
    )
    yesterday = closed.date().isoformat()
    engine.days[yesterday] = -3.0
    engine.pm.position_records["P1"]["entry_time"] = closed - timedelta(hours=1)
    await engine.pm.record_position_close(
        position_id="P1",
        exit_price=None,
        exit_qty=1.0,
        exit_order_id=ALGO_ID,
        exit_time=closed,
        close_reason="stop_loss",
        pnl_unknown=True,
    )
    engine.fills = [_fill(801, time=_ms(closed) - 500)]
    await engine.reconcile(2)
    assert engine.days[yesterday] == pytest.approx(-3.0 + 6.9)
    assert engine.pm.daily_pnl == 0.0


@pytest.mark.asyncio
async def test_a_refused_store_write_is_sent_again_without_a_second_booking(
    engine: _Engine,
) -> None:
    await engine.stop()
    engine.fills = [_fill(801)]
    refused = SimpleNamespace(ok=False, error="position is not closed")
    write = engine.store.correct_closed_position
    write.side_effect = [refused, RuntimeError("down"), SimpleNamespace(ok=True)]
    await engine.reconcile(5)
    assert write.await_count == 3
    assert len({json.dumps(c.args, sort_keys=True) for c in write.await_args_list}) == 1
    assert engine.today() == pytest.approx(6.9)


@pytest.mark.asyncio
async def test_a_store_that_always_refuses_is_given_up_with_one_error(
    engine: _Engine, caplog: pytest.LogCaptureFixture
) -> None:
    await engine.stop()
    engine.fills = [_fill(801)]
    write = engine.store.correct_closed_position
    write.return_value = SimpleNamespace(ok=False, error="refused")
    with caplog.at_level(logging.WARNING):
        await engine.reconcile(65)
    assert write.await_count == 60
    lines = [r for r in caplog.records if "not stored" in r.getMessage()]
    assert [r.levelno for r in lines] == [logging.WARNING] * 59 + [logging.ERROR]
    assert engine.today() == pytest.approx(6.9)


@pytest.mark.asyncio
async def test_dry_run_books_nothing(engine: _Engine) -> None:
    row = await engine.stop()
    engine.reconciler.mode = "dry_run"
    engine.fills = [_fill(801)]
    await engine.reconcile(2)
    assert _unknown(row)


@pytest.mark.asyncio
async def test_both_close_events_carry_one_order_id_and_the_late_value_adds_none(
    engine: _Engine,
) -> None:
    """data-manager keeps the first event of a close; the late value reaches its row as a correction."""
    await engine.stop()
    closes = engine.closes()
    assert [(e["order_id"], e["entry_order_id"], e["position_id"]) for e in closes] == [
        (ALGO_ID, "901", "P1")
    ] * 2
    sent = len(engine.sent)
    engine.fills = [_fill(801)]
    await engine.reconcile(2)
    assert len(engine.sent) == sent
    position_id, correction, fields = (
        engine.store.correct_closed_position.await_args.args
    )
    assert position_id == "P1"
    assert correction == {
        "exit_price": 107.0,
        "pnl": 7.0,
        "final_commission": 0.1,
        "fee_status": "known",
        "fee_asset": "USDT",
        "correction_source": "te1032-stop-fill:801",
        "evidence": {"exit_order_id": "801", "exit_algo_id": ALGO_ID},
    }
    assert fields == {
        "exit_order_id": "801",
        "pnl_pct": pytest.approx(7.0),
        "pnl_after_fees": pytest.approx(6.9),
    }


@pytest.mark.asyncio
@pytest.mark.parametrize("failing", [None, "POST", "PUT"])
async def test_the_store_call_corrects_the_row_then_sets_the_order_id(
    failing: str | None,
) -> None:
    client = TradingStoreClient()
    calls: list[tuple[str, str, Any]] = []

    async def request(method: str, path: str, json: Any) -> dict[str, Any]:
        calls.append((method, path, json))
        if method == failing:
            raise APIError("refused", status_code=409)
        return {}

    with patch.object(client.data_manager_client._client, "request", request):
        result = await client.correct_closed_position(
            "P1", {"pnl": 7.0}, {"exit_order_id": "801"}
        )
    path = "/api/v1/trading/positions/P1"
    expected = [
        ("POST", f"{path}/pnl-correction", {"pnl": 7.0}),
        ("PUT", path, {"exit_order_id": "801"}),
    ]
    assert calls == expected[: 1 if failing == "POST" else 2]
    assert result.ok is (failing is None)
