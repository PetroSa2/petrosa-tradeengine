"""Restart-safe day rollover (issue 910)."""

from datetime import datetime, timedelta
from decimal import Decimal
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from shared.constants import UTC
from tradeengine.position_manager import PositionManager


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
async def test_refresh_catches_up_held_closing_day_without_later_fill(pm):
    yesterday = datetime.now(UTC).date() - timedelta(days=1)
    today = datetime.now(UTC).date()
    pm._daily_pnl_date = today
    pm._pending_fills[yesterday.isoformat()] = Decimal("-7")
    update = AsyncMock()
    get = AsyncMock(
        side_effect=lambda day: -50.0 if day == yesterday.isoformat() else 0.0
    )
    with (
        patch("tradeengine.position_manager.position_client.get_daily_pnl", get),
        patch("tradeengine.position_manager.position_client.update_daily_pnl", update),
    ):
        await pm._refresh_daily_pnl_from_store()

    assert (yesterday.isoformat(), -57.0) in [c.args for c in update.await_args_list]
    assert yesterday.isoformat() not in pm._pending_fills


@pytest.mark.asyncio
@pytest.mark.parametrize("first_write", ["raises", "not_ok"])
async def test_failed_catch_up_write_is_retried_next_refresh(pm, first_write):
    yesterday = (datetime.now(UTC).date() - timedelta(days=1)).isoformat()
    pm._daily_pnl_date = datetime.now(UTC).date()
    pm._pending_fills[yesterday] = Decimal("-7")
    bad = RuntimeError("down") if first_write == "raises" else MagicMock(ok=False)
    update = AsyncMock(side_effect=[bad, MagicMock(ok=True), MagicMock(ok=True)])
    get = AsyncMock(side_effect=lambda day: -50.0 if day == yesterday else 0.0)
    with (
        patch("tradeengine.position_manager.position_client.get_daily_pnl", get),
        patch("tradeengine.position_manager.position_client.update_daily_pnl", update),
    ):
        await pm._refresh_daily_pnl_from_store()
        assert yesterday in pm._unpersisted_days
        await pm._refresh_daily_pnl_from_store()

    assert yesterday not in pm._unpersisted_days
    written = [c.args for c in update.await_args_list if c.args[0] == yesterday]
    assert written == [(yesterday, -57.0), (yesterday, -57.0)]


@pytest.mark.asyncio
async def test_catch_up_seeds_zero_when_day_has_no_row(pm):
    yesterday = (datetime.now(UTC).date() - timedelta(days=1)).isoformat()
    pm._daily_pnl_date = datetime.now(UTC).date()
    pm._pending_fills[yesterday] = Decimal("-7")
    update = AsyncMock(return_value=MagicMock(ok=True))
    get = AsyncMock(side_effect=lambda day: None if day == yesterday else 0.0)
    with (
        patch("tradeengine.position_manager.position_client.get_daily_pnl", get),
        patch("tradeengine.position_manager.position_client.update_daily_pnl", update),
    ):
        await pm._catch_up_held_days()

    assert pm._fill_ledger[yesterday] == Decimal("-7")
    assert (yesterday, -7.0) in [c.args for c in update.await_args_list]
    assert yesterday not in pm._pending_fills


@pytest.mark.asyncio
async def test_fill_during_catch_up_read_keeps_both(pm):
    yesterday = (datetime.now(UTC).date() - timedelta(days=1)).isoformat()
    pm._daily_pnl_date = datetime.now(UTC).date()
    pm._pending_fills[yesterday] = Decimal("-7")
    update = AsyncMock(return_value=MagicMock(ok=True))
    reads = 0

    async def get(day):
        nonlocal reads
        reads += 1
        if reads == 1:  # catch-up read: a fill seeds the day while it is pending
            await pm._apply_to_ledger(day, Decimal("-1"))
        return -50.0

    with (
        patch("tradeengine.position_manager.position_client.get_daily_pnl", get),
        patch("tradeengine.position_manager.position_client.update_daily_pnl", update),
    ):
        await pm._catch_up_held_days()

    assert pm._fill_ledger[yesterday] == Decimal("-58")


@pytest.mark.asyncio
@pytest.mark.parametrize("first_write", ["raises", "not_ok"])
async def test_failed_rollover_write_of_closing_day_is_retried(pm, first_write):
    yesterday = datetime.now(UTC).date() - timedelta(days=1)
    day = yesterday.isoformat()
    pm._daily_pnl_date = yesterday
    pm._fill_ledger[day] = Decimal("-50")
    pm.daily_pnl = -50.0
    pm._pending_fills[day] = Decimal("-7")
    bad = RuntimeError("down") if first_write == "raises" else MagicMock(ok=False)
    ok = MagicMock(ok=True)
    update = AsyncMock(side_effect=[bad, ok, ok, ok, ok])
    get = AsyncMock(return_value=0.0)
    with (
        patch("tradeengine.position_manager.position_client.get_daily_pnl", get),
        patch("tradeengine.position_manager.position_client.update_daily_pnl", update),
    ):
        await pm._roll_daily_pnl_if_new_day()
        assert day in pm._unpersisted_days
        await pm._refresh_daily_pnl_from_store()

    assert day not in pm._unpersisted_days
    written = [c.args for c in update.await_args_list if c.args[0] == day]
    assert written == [(day, -57.0), (day, -57.0)]


@pytest.mark.asyncio
async def test_late_fill_during_failing_rollover_write_is_kept(pm):
    yesterday = datetime.now(UTC).date() - timedelta(days=1)
    day = yesterday.isoformat()
    pm._daily_pnl_date = yesterday
    pm._fill_ledger[day] = Decimal("-50")
    pm.daily_pnl = -50.0
    calls = []

    async def update(d, value):
        calls.append((d, value))
        if len(calls) == 1:  # a late previous-day fill lands during the write
            await pm._apply_to_ledger(day, Decimal("-1"))
            raise RuntimeError("down")
        return MagicMock(ok=True)

    with (
        patch(
            "tradeengine.position_manager.position_client.get_daily_pnl",
            AsyncMock(return_value=0.0),
        ),
        patch("tradeengine.position_manager.position_client.update_daily_pnl", update),
    ):
        await pm._roll_daily_pnl_if_new_day()
        await pm._refresh_daily_pnl_from_store()

    assert pm._fill_ledger[day] == Decimal("-51")
    assert (day, -51.0) in calls
    assert day not in pm._unpersisted_days


@pytest.mark.asyncio
async def test_fill_during_successful_merged_write_is_persisted_later(pm):
    yesterday = (datetime.now(UTC).date() - timedelta(days=1)).isoformat()
    pm._daily_pnl_date = datetime.now(UTC).date()
    pm._fill_ledger[yesterday] = Decimal("-50")
    pm._unpersisted_days.add(yesterday)
    calls = []

    async def update(d, value):
        calls.append((d, value))
        if len(calls) == 1:
            pm._fill_ledger[yesterday] += Decimal("-1")
        return MagicMock(ok=True)

    with patch("tradeengine.position_manager.position_client.update_daily_pnl", update):
        await pm._persist_merged(yesterday, Decimal("0"))
        assert yesterday in pm._unpersisted_days
        await pm._persist_merged(yesterday, Decimal("0"))

    assert calls == [(yesterday, -50.0), (yesterday, -51.0)]
    assert yesterday not in pm._unpersisted_days
