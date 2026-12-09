"""Daily loss base survives a restart (issue 910, item 1)."""

from datetime import datetime, timedelta
from decimal import Decimal
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from shared.constants import UTC
from shared.trading_store_client import TradingStoreClient
from tradeengine.position_manager import PositionManager

STORE = "tradeengine.position_manager.trading_store"


@pytest.fixture
def pm():
    return PositionManager(MagicMock())


def _load_patch(record):
    return patch(f"{STORE}.get_daily_pnl_record", AsyncMock(return_value=record))


@pytest.mark.asyncio
async def test_restart_keeps_stored_base_over_post_loss_balance(pm):
    with _load_patch({"daily_pnl": -100.0, "daily_loss_base": 1000.0}):
        await pm._load_daily_pnl_from_store()
    # A balance sample after the restart (900) must not replace the base.
    pm.set_portfolio_value(900.0)

    assert pm._daily_loss_base == 1000.0
    assert pm._loss_base_persisted is True


@pytest.mark.asyncio
@pytest.mark.parametrize("base", [None, 0.0, -5.0])
async def test_missing_or_nonpositive_stored_base_is_not_restored(pm, base):
    with _load_patch({"daily_pnl": 0.0, "daily_loss_base": base}):
        await pm._load_daily_pnl_from_store()

    assert pm._daily_loss_base is None


@pytest.mark.asyncio
async def test_store_down_falls_back_to_sampling(pm):
    with patch(f"{STORE}.get_daily_pnl_record", AsyncMock(side_effect=RuntimeError)):
        await pm._load_daily_pnl_from_store()
    pm.set_portfolio_value(900.0)

    assert pm._daily_loss_base == 900.0


@pytest.mark.asyncio
async def test_capture_persists_base_once_then_writes_carry_it(pm):
    today = datetime.now(UTC).date().isoformat()
    pm._fill_ledger[today] = Decimal("-20")
    pm._daily_loss_base = 1000.0
    update = AsyncMock(return_value=MagicMock(ok=True))
    with patch(f"{STORE}.update_daily_pnl", update):
        await pm._persist_loss_base()
        await pm._persist_loss_base()  # already persisted: no second write
        await pm._write_daily_pnl(today, -21.0)

    assert update.await_count == 2
    assert update.await_args_list[0].args == (today, -20.0)
    assert update.await_args_list[0].kwargs == {"daily_loss_base": 1000.0}
    assert update.await_args_list[1].kwargs == {"daily_loss_base": 1000.0}


@pytest.mark.asyncio
async def test_capture_on_unseeded_day_does_not_write_pnl(pm):
    pm._daily_loss_base = 1000.0
    update = AsyncMock()
    with patch(f"{STORE}.update_daily_pnl", update):
        await pm._persist_loss_base()

    assert update.await_count == 0


@pytest.mark.asyncio
async def test_rollover_clears_base_and_previous_day_gets_none_for_today(pm):
    yesterday = datetime.now(UTC).date() - timedelta(days=1)
    pm._daily_pnl_date = yesterday
    pm._fill_ledger[yesterday.isoformat()] = Decimal("-5")
    pm._daily_loss_base = 1000.0
    pm._loss_base_persisted = True
    update = AsyncMock(return_value=MagicMock(ok=True))
    with patch(f"{STORE}.update_daily_pnl", update):
        await pm._roll_daily_pnl_if_new_day()

    assert pm._daily_loss_base is None
    assert pm._loss_base_persisted is False
    today = datetime.now(UTC).date().isoformat()
    today_calls = [c for c in update.await_args_list if c.args[0] == today]
    assert today_calls and all("daily_loss_base" not in c.kwargs for c in today_calls)


@pytest.mark.asyncio
async def test_client_sends_base_only_when_given_and_reads_it():
    client = TradingStoreClient()
    request = AsyncMock(return_value={"daily_pnl": -3, "daily_loss_base": 900})
    client.data_manager_client = MagicMock(_client=MagicMock(request=request))

    await client.update_daily_pnl("2026-12-09", -3.0)
    assert "daily_loss_base" not in request.await_args.kwargs["json"]
    await client.update_daily_pnl("2026-12-09", -3.0, daily_loss_base=900.0)
    assert request.await_args.kwargs["json"]["daily_loss_base"] == 900.0

    record = await client.get_daily_pnl_record("2026-12-09")
    assert record == {"daily_pnl": -3.0, "daily_loss_base": 900.0}
    assert await client.get_daily_pnl("2026-12-09") == -3.0


@pytest.mark.asyncio
async def test_store_down_at_start_then_back_restores_base_over_post_loss_sample(pm):
    with patch(f"{STORE}.get_daily_pnl_record", AsyncMock(side_effect=RuntimeError)):
        await pm._load_daily_pnl_from_store()
    # A risk check captured the post-loss balance while the store was down.
    pm._daily_loss_base = 900.0

    record = {"daily_pnl": -100.0, "daily_loss_base": 1000.0}
    with _load_patch(record):
        await pm._refresh_daily_pnl_from_store()

    assert pm._daily_loss_base == 1000.0
    assert pm._daily_pnl_refresh_stale is False
