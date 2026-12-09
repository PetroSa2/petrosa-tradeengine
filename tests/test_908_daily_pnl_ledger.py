"""Daily P&L ledger: restart seeding and fee sign (issue 908)."""

from datetime import datetime
from decimal import Decimal
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from shared.constants import UTC
from tradeengine.position_manager import PositionManager


@pytest.fixture
def pm():
    return PositionManager(MagicMock())


async def _load(pm, value):
    with patch(
        "tradeengine.position_manager.trading_store.get_daily_pnl",
        new_callable=AsyncMock,
        return_value=value,
    ):
        await pm._load_daily_pnl_from_store()


@pytest.mark.asyncio
async def test_fill_after_restart_adds_to_stored_pnl(pm):
    await _load(pm, -50.0)
    persist = AsyncMock()
    with patch(
        "tradeengine.position_manager.position_client.update_daily_pnl", persist
    ):
        await pm._book_fill(datetime.now(UTC), Decimal("-10"), Decimal("0.5"))

    # X + P - F with a positive Binance-style fee
    assert pm.daily_pnl == pytest.approx(-60.5)
    assert persist.await_args.args[1] == pytest.approx(-60.5)


@pytest.mark.asyncio
async def test_positive_and_negative_fee_both_lower_pnl(pm):
    await _load(pm, 0.0)
    with patch(
        "tradeengine.position_manager.position_client.update_daily_pnl", AsyncMock()
    ):
        await pm._book_fill(datetime.now(UTC), Decimal("0"), Decimal("1"))
        await pm._book_fill(datetime.now(UTC), Decimal("0"), Decimal("-1"))

    assert pm.daily_pnl == pytest.approx(-2.0)


@pytest.mark.asyncio
async def test_day_roll_resets_ledger_for_new_day(pm):
    await _load(pm, -50.0)
    with patch(
        "tradeengine.position_manager.position_client.update_daily_pnl", AsyncMock()
    ):
        await pm._roll_daily_pnl_if_new_day(force=True)
        await pm._book_fill(datetime.now(UTC), Decimal("5"), Decimal("1"))

    assert pm.daily_pnl == pytest.approx(4.0)
