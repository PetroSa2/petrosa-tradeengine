"""Restart-safe fill dedupe and day rollover (issue 910)."""

from datetime import datetime, timedelta
from decimal import Decimal
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from shared.constants import UTC
from tradeengine.position_manager import PositionManager
from tradeengine.strategy_position_manager import StrategyPositionManager


@pytest.fixture
def pm():
    return PositionManager(MagicMock())


def _written_days(update):
    return [call.args[0] for call in update.await_args_list]


@pytest.mark.asyncio
async def test_rollover_skips_never_seeded_closing_day(pm):
    yesterday = datetime.now(UTC).date() - timedelta(days=1)
    pm._daily_pnl_date = yesterday
    pm._pending_fills[yesterday.isoformat()] = Decimal("-7")
    update = AsyncMock()
    with patch("tradeengine.position_manager.position_client.update_daily_pnl", update):
        await pm._roll_daily_pnl_if_new_day()

    assert yesterday.isoformat() not in _written_days(update)
    assert pm._pending_fills[yesterday.isoformat()] == Decimal("-7")


@pytest.mark.asyncio
async def test_rollover_writes_seeded_closing_day_with_held_fills(pm):
    yesterday = datetime.now(UTC).date() - timedelta(days=1)
    pm._daily_pnl_date = yesterday
    pm._fill_ledger[yesterday.isoformat()] = Decimal("-50")
    pm.daily_pnl = -50.0
    update = AsyncMock()
    with patch("tradeengine.position_manager.position_client.update_daily_pnl", update):
        await pm._roll_daily_pnl_if_new_day()

    assert update.await_args_list[0].args == (yesterday.isoformat(), -50.0)


@pytest.mark.asyncio
async def test_held_fill_for_previous_day_applies_after_late_seed(pm):
    yesterday = datetime.now(UTC).date() - timedelta(days=1)
    pm._daily_pnl_date = yesterday
    pm._pending_fills[yesterday.isoformat()] = Decimal("-7")
    with patch(
        "tradeengine.position_manager.position_client.update_daily_pnl", AsyncMock()
    ):
        await pm._roll_daily_pnl_if_new_day()
    with (
        patch(
            "tradeengine.position_manager.position_client.get_daily_pnl",
            AsyncMock(return_value=-50.0),
        ),
        patch(
            "tradeengine.position_manager.position_client.update_daily_pnl", AsyncMock()
        ),
    ):
        await pm._apply_to_ledger(yesterday.isoformat(), Decimal("-1"))

    assert pm._fill_ledger[yesterday.isoformat()] == Decimal("-58")


@pytest.mark.asyncio
async def test_seed_marks_todays_fills_recorded_not_old_ones(pm):
    now = datetime.now(UTC)
    old = now - timedelta(days=2)
    rows = [
        {"exit_order_id": "o1", "trade_id": "t1", "exit_time": now.isoformat()},
        {"exit_order_id": "o2", "trade_id": "t2", "exit_time": old.isoformat()},
        {"exit_order_id": "o3", "exit_time": now},
    ]
    pm.position_records = {
        "p": {"order_id": "e1", "trade_id": "et1", "entry_time": now.isoformat()}
    }
    with patch(
        "tradeengine.position_manager.position_client.get_closed_positions",
        AsyncMock(return_value=rows),
    ):
        await pm._seed_fill_dedupe_from_store()

    assert pm._recorded_exit_fill_keys == {("o1", "t1"), ("o3", "")}
    assert pm._recorded_exit_order_ids == {"o3"}
    assert pm._recorded_fill_keys == {("e1", "et1")}


@pytest.mark.asyncio
async def test_seed_failure_leaves_sets_empty(pm):
    with patch(
        "tradeengine.position_manager.position_client.get_closed_positions",
        AsyncMock(side_effect=RuntimeError("down")),
    ):
        await pm._seed_fill_dedupe_from_store()

    assert pm._recorded_exit_fill_keys == set()


@pytest.mark.asyncio
async def test_strategy_manager_seeds_processed_fills_from_today():
    mgr = StrategyPositionManager()
    now = datetime.now(UTC)
    rows = [
        {"exit_order_id": "o1", "trade_id": "t1", "exit_time": now.isoformat()},
        {"exit_order_id": "o2", "trade_id": "t2", "exit_time": "2020-01-01T00:00:00"},
    ]
    with patch(
        "tradeengine.strategy_position_manager.trading_store.get_closed_positions",
        AsyncMock(return_value=rows),
    ):
        await mgr._seed_processed_fills()

    assert mgr._processed_fill_keys == {("o1", "t1")}
