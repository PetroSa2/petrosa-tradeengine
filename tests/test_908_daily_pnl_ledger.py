"""Daily P&L ledger: restart seeding and fee sign (issue 908)."""

from datetime import datetime, timedelta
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
        "tradeengine.position_manager.trading_store.get_daily_pnl_record",
        new_callable=AsyncMock,
        return_value=None if value is None else {"daily_pnl": value},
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


@pytest.mark.asyncio
async def test_refresh_seeds_ledger_when_startup_load_failed(pm):
    with patch(
        "tradeengine.position_manager.trading_store.get_daily_pnl_record",
        new_callable=AsyncMock,
        side_effect=RuntimeError("data-manager down"),
    ):
        await pm._load_daily_pnl_from_store()
    assert pm._fill_ledger == {}

    with patch(
        "tradeengine.position_manager.trading_store.get_daily_pnl_record",
        new_callable=AsyncMock,
        return_value={"daily_pnl": -50.0},
    ):
        await pm._refresh_daily_pnl_from_store()
    with patch(
        "tradeengine.position_manager.position_client.update_daily_pnl", AsyncMock()
    ):
        await pm._book_fill(datetime.now(UTC), Decimal("-10"), Decimal("0.5"))

    assert pm.daily_pnl == pytest.approx(-60.5)


@pytest.mark.asyncio
async def test_late_fill_for_past_day_adds_to_stored_value(pm):
    await _load(pm, -50.0)
    persist = AsyncMock()
    yesterday = datetime.now(UTC) - timedelta(days=1)
    with (
        patch(
            "tradeengine.position_manager.trading_store.get_daily_pnl",
            new_callable=AsyncMock,
            return_value=-20.0,
        ),
        patch("tradeengine.position_manager.position_client.update_daily_pnl", persist),
    ):
        await pm._book_fill(yesterday, Decimal("-5"), Decimal("1"))

    assert persist.await_args.args[1] == pytest.approx(-26.0)
    assert pm.daily_pnl == pytest.approx(-50.0)


@pytest.mark.asyncio
async def test_late_fill_skipped_when_past_day_unknown(pm):
    await _load(pm, -50.0)
    persist = AsyncMock()
    yesterday = datetime.now(UTC) - timedelta(days=1)
    with (
        patch(
            "tradeengine.position_manager.trading_store.get_daily_pnl",
            new_callable=AsyncMock,
            return_value=None,
        ),
        patch("tradeengine.position_manager.position_client.update_daily_pnl", persist),
    ):
        await pm._book_fill(yesterday, Decimal("-5"), Decimal("1"))

    persist.assert_not_awaited()


@pytest.mark.asyncio
async def test_non_usdt_fee_is_not_subtracted(pm):
    await _load(pm, -50.0)
    with patch(
        "tradeengine.position_manager.position_client.update_daily_pnl", AsyncMock()
    ):
        await pm._book_fill(datetime.now(UTC), Decimal("-10"), Decimal("0.5"), "BNB")

    assert pm.daily_pnl == pytest.approx(-60.0)


@pytest.mark.asyncio
async def test_fill_before_refresh_reads_store_and_adds(pm):
    """Startup load failed and a fill arrives before any refresh."""
    with patch(
        "tradeengine.position_manager.trading_store.get_daily_pnl_record",
        new_callable=AsyncMock,
        side_effect=RuntimeError("down"),
    ):
        await pm._load_daily_pnl_from_store()
    persist = AsyncMock()
    with (
        patch(
            "tradeengine.position_manager.trading_store.get_daily_pnl",
            new_callable=AsyncMock,
            return_value=-50.0,
        ),
        patch("tradeengine.position_manager.position_client.update_daily_pnl", persist),
    ):
        await pm._book_fill(datetime.now(UTC), Decimal("-10"), Decimal("0.5"))

    assert persist.await_args.args[1] == pytest.approx(-60.5)


@pytest.mark.asyncio
async def test_fill_with_store_down_is_held_then_added_on_refresh(pm):
    persist = AsyncMock()
    down = AsyncMock(side_effect=RuntimeError("down"))
    with (
        patch("tradeengine.position_manager.trading_store.get_daily_pnl", down),
        patch("tradeengine.position_manager.position_client.update_daily_pnl", persist),
    ):
        await pm._book_fill(datetime.now(UTC), Decimal("-10"), Decimal("0.5"))
    persist.assert_not_awaited()

    with (
        patch(
            "tradeengine.position_manager.trading_store.get_daily_pnl_record",
            new_callable=AsyncMock,
            return_value={"daily_pnl": -50.0},
        ),
        patch("tradeengine.position_manager.position_client.update_daily_pnl", persist),
    ):
        await pm._refresh_daily_pnl_from_store()

    assert pm._fill_ledger[datetime.now(UTC).date().isoformat()] == Decimal("-60.5")
    assert pm.daily_pnl == pytest.approx(-60.5)
    assert persist.await_args.args[1] == pytest.approx(-60.5)


@pytest.mark.asyncio
async def test_held_fill_survives_day_roll(pm):
    persist = AsyncMock()
    with (
        patch(
            "tradeengine.position_manager.trading_store.get_daily_pnl_record",
            new_callable=AsyncMock,
            side_effect=RuntimeError("down"),
        ),
        patch("tradeengine.position_manager.position_client.update_daily_pnl", persist),
    ):
        await pm._load_daily_pnl_from_store()
        await pm._book_fill(datetime.now(UTC), Decimal("-10"), Decimal("0.5"))
        await pm._roll_daily_pnl_if_new_day(force=True)

    assert pm.daily_pnl == pytest.approx(-10.5)
    assert persist.await_args.args[1] == pytest.approx(-10.5)


@pytest.mark.asyncio
async def test_close_pnl_after_fees_skips_bnb_commission(pm):
    pm.position_records = {
        "P": {
            "position_id": "P",
            "symbol": "BTCUSDT",
            "position_side": "LONG",
            "entry_price": 100.0,
            "entry_quantity": 1.0,
            "quantity": 1.0,
            "entry_time": datetime(2026, 1, 1, tzinfo=UTC),
            "commission_total": 0.3,
            "commission_asset": "BNB",
            "exchange": "binance",
            "strategy_id": "t",
            "entry_order_id": "e",
            "status": "open",
        }
    }
    await _load(pm, 0.0)
    with (
        patch(
            "shared.mysql_client.position_client.update_position",
            new_callable=AsyncMock,
        ) as update,
        patch(
            "tradeengine.position_manager.trading_store.update_daily_pnl", AsyncMock()
        ),
    ):
        await pm.record_position_close(
            "P",
            110.0,
            1.0,
            "x1",
            datetime.now(UTC),
            "take_profit",
            commission=0.2,
            fee_asset="USDT",
        )

    body = update.await_args.args[1]
    assert body["pnl_after_fees"] == pytest.approx(9.8)
    assert pm.daily_pnl == pytest.approx(9.8)
