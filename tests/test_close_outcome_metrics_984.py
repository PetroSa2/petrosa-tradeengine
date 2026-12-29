"""te#984: every final close counts once as win, loss, breakeven or unknown."""

from datetime import UTC, datetime

import pytest

from tradeengine.metrics import (
    positions_breakeven_total,
    positions_closed_total,
    positions_losing_total,
    positions_unknown_pnl_total,
    positions_winning_total,
)
from tradeengine.position_manager import PositionManager


def _val(counter, strategy):
    return counter.labels(
        strategy_id=strategy, symbol="BTCUSDT", position_side="LONG", exchange="binance"
    )._value.get()


def _closed(strategy):
    return positions_closed_total.labels(
        strategy_id=strategy,
        symbol="BTCUSDT",
        position_side="LONG",
        close_reason="take_profit",
        exchange="binance",
    )._value.get()


def _row(strategy, status, pnl):
    return {
        "strategy_id": strategy,
        "symbol": "BTCUSDT",
        "position_side": "LONG",
        "exchange": "binance",
        "status": status,
        "close_reason": "take_profit",
        "entry_price": 100.0,
        "exit_price": 101.0,
        "quantity": 1.0,
        "pnl_after_fees": pnl,
        "commission_total": 0.05,
        "final_commission": 0.05,
        "duration_seconds": 5,
    }


@pytest.mark.asyncio
async def test_outcomes_add_up_to_closed():
    pm = PositionManager()
    s = "s984"
    for status, pnl in [
        ("closed", 1.5),
        ("closed", -0.4),
        ("closed", 0.0),
        ("closed", None),
        ("open", 2.0),  # partial close: counts nothing
    ]:
        await pm._export_position_closed_metrics(_row(s, status, pnl))
    assert _val(positions_winning_total, s) == 1
    assert _val(positions_losing_total, s) == 1
    assert _val(positions_breakeven_total, s) == 1
    assert _val(positions_unknown_pnl_total, s) == 1
    assert _closed(s) == 4


@pytest.mark.asyncio
async def test_record_position_close_counts_win_and_closed_once():
    pm = PositionManager()
    s = "s984b"
    pm.position_records["p984"] = {
        "position_id": "p984",
        "strategy_id": s,
        "symbol": "BTCUSDT",
        "position_side": "LONG",
        "exchange": "binance",
        "entry_price": 100.0,
        "quantity": 1.0,
        "entry_time": datetime.now(UTC),
        "commission_total": 0.0,
        "status": "open",
    }
    await pm.record_position_close(
        position_id="p984",
        exit_price=105.0,
        exit_qty=1.0,
        exit_order_id="o1",
        exit_time=datetime.now(UTC),
        close_reason="take_profit",
        commission=0.01,
    )
    assert _val(positions_winning_total, s) == 1
    assert _closed(s) == 1
