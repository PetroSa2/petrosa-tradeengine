"""#1048: bookings that wait for data-manager do not delay the check for positions without a stop."""

from __future__ import annotations

import asyncio
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, MagicMock

import pytest

from tests.test_e2e_orphan_lifecycle import (
    ReconcileExchange,
    _algo_order,
    _position_info,
)
from tests.test_unknown_stop_pnl_1032 import (  # noqa: F401  (fixture)
    _Engine,
    _entry_fill,
    _fill,
    engine,
)
from tradeengine.exchange_truth_store import ExchangeTruthStore
from tradeengine.naked_position_remediator import NakedPositionRemediator
from tradeengine.position_reconciler import PositionReconciler

NAKED = _position_info("ETHUSDT", "LONG", 0.5, 3000.0)
YESTERDAY = (datetime.now(UTC) - timedelta(days=1)).date()


def _reconciler(
    engine: _Engine,  # noqa: F811
    exchange: Any,
    remediator: Any = None,
    **kwargs: Any,
) -> PositionReconciler:
    return PositionReconciler(
        exchange=exchange,
        position_manager=engine.pm,
        remediator=remediator
        or NakedPositionRemediator(
            exchange=exchange,
            position_manager=engine.pm,
            close_position=AsyncMock(),
            mode="arm_only",
        ),
        row_reconciler=engine.reconciler,
        **kwargs,
    )


async def _until(done: Callable[[], Any], what: str) -> None:
    try:
        async with asyncio.timeout(3):
            while not done():
                await asyncio.sleep(0.005)
    except TimeoutError:
        pytest.fail(f"{what} did not happen while data-manager hangs")


def _hold(mock: AsyncMock, when: Callable[..., bool] = lambda *_: True) -> Any:
    """The call waits like a data-manager that does not answer, until ``gate`` is set; then it is answered."""
    held = SimpleNamespace(gate=asyncio.Event(), calls=0)
    answer, value = mock.side_effect, mock.return_value

    async def call(*args: Any, **kwargs: Any) -> Any:
        if when(*args):
            held.calls += 1
            await held.gate.wait()
        return await answer(*args, **kwargs) if answer else value

    mock.side_effect = call
    return held


async def _hang(*_: Any, **__: Any) -> None:
    await asyncio.Event().wait()


async def _closed_row(engine: _Engine) -> Any:  # noqa: F811
    engine.fills = [_entry_fill(1), _fill(801)]
    await engine.reconcile()  # the first of the two passes a plan needs
    return _hold(engine.store.update_position)


async def _late_profit(engine: _Engine) -> Any:  # noqa: F811
    await engine.stop()
    engine.fills = [_entry_fill(1), _fill(801)]
    return _hold(engine.store.update_daily_pnl)


async def _fee_share(engine: _Engine) -> Any:  # noqa: F811
    await engine.pm.record_position_close(
        position_id="P1",
        exit_price=107.0,
        exit_qty=1.0,
        exit_order_id="801",
        exit_time=datetime.now(UTC),
        close_reason="stop_loss",
    )
    engine.fills = [
        _entry_fill(1),
        _entry_fill(2),
        _fill(801, qty=2.0, realizedPnl="12.0"),
    ]
    await engine.reconcile()
    return _hold(engine.store.update_position, lambda pid, *_: pid == "P1")


async def _new_day(engine: _Engine) -> Any:  # noqa: F811
    day = YESTERDAY.isoformat()
    engine.days[day] = -2.0  # the closing write still has to land
    engine.pm._fill_ledger[day] = Decimal("-3")
    engine.pm._daily_pnl_date = YESTERDAY
    engine.fills = [_entry_fill(1), _fill(801)]
    await engine.reconcile()
    return _hold(engine.store.update_daily_pnl, lambda d, *_: d == day)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("engine", "prepare", "pnl", "total"),
    [
        pytest.param(1, _closed_row, [7.0], 6.9, id="closed_row"),
        pytest.param(1, _late_profit, [7.0], 6.9, id="late_stop_profit"),
        pytest.param(2, _fee_share, [7.0, 5.0], 11.8, id="fee_share"),
        pytest.param(1, _new_day, [7.0], 6.9, id="first_pass_of_a_day"),
    ],
    indirect=["engine"],
)
async def test_the_stop_is_placed_while_a_booking_hangs_and_the_booking_lands_once(
    engine: _Engine,  # noqa: F811
    prepare: Callable[[_Engine], Any],
    pnl: list[float],
    total: float,
) -> None:
    held = await prepare(engine)
    records, sent = engine.pm.position_records, len(engine.closes())
    still_open = [pid for pid, r in records.items() if r["status"] == "open"]
    before = engine.store.update_position.await_count
    exchange = ReconcileExchange(positions=[NAKED])
    reconciler = _reconciler(engine, exchange)
    running = asyncio.create_task(reconciler.reconcile_once())
    try:
        await _until(lambda: held.calls, "the booking under test")
        await _until(lambda: len(exchange.executed) == 2, "the stop order")
        assert not running.done()

        # Another pass while it hangs: no second stop, no second booking.
        await asyncio.wait_for(reconciler.reconcile_once(), timeout=3)
        assert (held.calls, len(exchange.executed)) == (1, 2)
    finally:
        held.gate.set()
        await running

    for _ in range(3):
        await reconciler.reconcile_once()
    rows = list(engine.pm.position_records.values())
    assert [r["status"] for r in rows] == ["closed"] * len(rows)
    assert [r["pnl"] for r in rows] == pnl
    assert [r["final_commission"] for r in rows] == [0.1] * len(rows)
    assert engine.today() == pytest.approx(total)
    assert engine.days.get(YESTERDAY.isoformat(), -3.0) == -3.0
    # One event per row these passes closed; a late profit or fee share sends none.
    assert [e["position_id"] for e in engine.closes()[sent:]] == still_open
    writes = [c.args for c in engine.store.update_position.await_args_list]
    assert [p for p, data in writes[before:] if data.get("status")] == still_open
    late = prepare is _late_profit
    assert engine.store.correct_closed_position.await_count == int(late)
    assert len(exchange.executed) == 2


@pytest.mark.asyncio
async def test_the_next_minutes_are_checked_too_while_a_booking_hangs(
    engine: _Engine,  # noqa: F811
    caplog: pytest.LogCaptureFixture,
) -> None:
    held = await _closed_row(engine)
    exchange = ReconcileExchange(positions=[])
    reconciler = _reconciler(engine, exchange, interval_seconds=0)
    await reconciler.start()
    try:
        await _until(lambda: held.calls, "the booking under test")
        exchange._positions = [NAKED]
        await _until(lambda: len(exchange.executed) == 2, "the stop order")
        assert held.calls == 1
    finally:
        await reconciler.stop()
    assert reconciler._bookings is not None and reconciler._bookings.done()
    assert "bookings of an earlier pass still run" in caplog.text


class _Changing(ReconcileExchange):
    """Runs ``change`` once, after read number ``after`` of the open orders."""

    change: Callable[[], None] | None = None
    after = 1

    async def get_open_algo_orders(self, symbol: str | None = None, **_: Any) -> Any:
        orders = await super().get_open_algo_orders(symbol)
        self.after -= 1
        if self.change is not None and self.after <= 0:
            change, self.change = self.change, None
            change()
        return orders


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "case",
    [
        "closed",
        "closed_last",
        "protected",
        "unreadable",
        "orders_unreadable",
        "smaller",
    ],
)
async def test_the_check_acts_on_a_second_read_of_the_exchange(
    engine: _Engine,  # noqa: F811
    case: str,
) -> None:
    exchange = _Changing(positions=[NAKED])
    exchange.after = 2 if case == "closed_last" else 1
    remediator = MagicMock(remediate=AsyncMock())

    def change() -> None:
        if case.startswith("closed"):
            exchange._positions = []
        elif case == "protected":
            exchange.orders_by_symbol["ETHUSDT"] = [
                _algo_order("ETHUSDT", "LONG", "STOP_MARKET", "1"),
                _algo_order("ETHUSDT", "LONG", "TAKE_PROFIT_MARKET", "2"),
            ]
        elif case == "unreadable":
            exchange.get_position_info = AsyncMock(side_effect=RuntimeError("down"))  # type: ignore[method-assign]
        elif case == "orders_unreadable":
            exchange.get_open_algo_orders = AsyncMock(side_effect=RuntimeError("down"))  # type: ignore[method-assign]
        else:
            exchange._positions = [_position_info("ETHUSDT", "LONG", 0.2, 3100.0)]

    exchange.change = change
    await _reconciler(engine, exchange, remediator).reconcile_once()
    calls = remediator.remediate.await_args_list
    if case.endswith("unreadable"):
        assert (
            calls == []
        )  # unknown: its timers stay as they are, the next pass decides
    else:
        quantities = [d["binance_qty"] for d in calls[0].args[0]]
        assert quantities == ([0.2] if case == "smaller" else [])
    if case == "smaller":
        seen = calls[0].kwargs["binance_positions"][("ETHUSDT", "LONG")]
        assert seen["entryPrice"] == "3100.0"


@pytest.mark.asyncio
async def test_a_symbol_whose_second_order_read_fails_waits_for_the_next_pass(
    engine: _Engine,  # noqa: F811
) -> None:
    """Unread orders are not "no orders": a second stop could land beside an existing one."""
    exchange = ReconcileExchange(
        positions=[NAKED, _position_info("BTCUSDT", "LONG", 0.1, 60000.0)]
    )
    read, eth_reads = exchange.get_open_algo_orders, 0

    async def second_eth_read_fails(symbol: str | None = None, **_: Any) -> Any:
        nonlocal eth_reads
        eth_reads += symbol == "ETHUSDT"
        if symbol == "ETHUSDT" and eth_reads == 2:
            raise RuntimeError("down")
        return await read(symbol)

    exchange.get_open_algo_orders = second_eth_read_fails  # type: ignore[method-assign]
    reconciler = _reconciler(engine, exchange)
    await reconciler.reconcile_once()
    assert eth_reads == 2
    assert [o.symbol for o in exchange.executed] == ["BTCUSDT", "BTCUSDT"]
    assert len({o.type for o in exchange.executed}) == 2

    await reconciler.reconcile_once()
    assert [o.symbol for o in exchange.executed[2:]] == ["ETHUSDT", "ETHUSDT"]


@pytest.mark.asyncio
async def test_a_position_closed_and_another_side_opened_between_the_reads(
    engine: _Engine,  # noqa: F811
) -> None:
    """The new side's orders are younger than the order read, so it must wait for the next pass."""
    exchange = ReconcileExchange(positions=[NAKED])
    reads = [[NAKED], [_position_info("ETHUSDT", "SHORT", 0.5, 3000.0)]]
    exchange.get_position_info = AsyncMock(side_effect=reads)  # type: ignore[method-assign]
    await _reconciler(engine, exchange).reconcile_once()
    assert exchange.executed == []


@pytest.mark.asyncio
async def test_two_passes_at_once_place_one_pair_of_orders(
    engine: _Engine,  # noqa: F811
) -> None:
    exchange = ReconcileExchange(positions=[NAKED])
    place = exchange.execute

    async def slow(order: Any) -> Any:
        await asyncio.sleep(0.05)
        return await place(order)

    exchange.execute = slow  # type: ignore[method-assign]
    reconciler = _reconciler(engine, exchange)
    await asyncio.gather(reconciler.reconcile_once(), reconciler.reconcile_once())
    assert len(exchange.executed) == 2


@pytest.mark.asyncio
@pytest.mark.parametrize("fault", ["fails", "hangs"])
async def test_a_bad_check_does_not_stop_the_bookings(
    engine: _Engine,  # noqa: F811
    fault: str,
) -> None:
    engine.fills = [_entry_fill(1), _fill(801)]
    await engine.reconcile()

    async def remediate(*_: Any, **__: Any) -> None:
        if fault == "fails":
            raise RuntimeError("check failed")
        await _hang()

    reconciler = _reconciler(
        engine,
        ReconcileExchange(positions=[NAKED]),
        MagicMock(remediate=remediate),
    )
    running = asyncio.create_task(reconciler.reconcile_once())
    await _until(lambda: len(engine.closes()) == 1, "the booking")
    assert engine.today() == pytest.approx(6.9)
    running.cancel()
    await asyncio.gather(running, return_exceptions=True)


@pytest.mark.asyncio
async def test_a_slow_stream_reconnect_does_not_delay_the_check(
    engine: _Engine,  # noqa: F811
) -> None:
    store = ExchangeTruthStore()
    await store.update_from_rest([], [])  # the stream then misses the new position
    exchange = ReconcileExchange(positions=[NAKED])
    stuck = MagicMock(force_reconnect=AsyncMock(side_effect=_hang))
    reconciler = _reconciler(engine, exchange, store=store, stream_consumer=stuck)
    running = asyncio.create_task(reconciler.reconcile_once())
    await _until(lambda: stuck.force_reconnect.await_count, "the reconnect")
    assert len(exchange.executed) == 2
    running.cancel()
    await asyncio.gather(running, return_exceptions=True)


@pytest.mark.asyncio
async def test_a_caller_that_gives_up_does_not_cut_off_a_booking(
    engine: _Engine,  # noqa: F811
) -> None:
    held = await _closed_row(engine)
    reconciler = _reconciler(engine, ReconcileExchange(positions=[]))
    with pytest.raises(TimeoutError):
        await asyncio.wait_for(reconciler.reconcile_once(), timeout=0.1)
    held.gate.set()
    await _until(lambda: engine.closes(), "the booking")
    assert engine.today() == pytest.approx(6.9)
