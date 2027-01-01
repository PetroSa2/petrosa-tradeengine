"""#1045: failed day-total writes from close, fee share, and late stop bookings are retried."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from decimal import Decimal
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, patch

import pytest

import tradeengine.position_manager as position_module
from tradeengine.position_manager import PositionManager


def _make_manager(yesterday_stored: float = -3.0, today_stored: float = 0.0) -> tuple[PositionManager, dict[str, Any], list[tuple[str, float, float | None]]]:
    mgr = PositionManager()
    today = datetime.now(UTC).date().isoformat()
    yesterday = (datetime.now(UTC).date() - timedelta(days=1)).isoformat()
    store: dict[str, float] = {yesterday: yesterday_stored, today: today_stored}
    writes: list[tuple[str, float, float | None]] = []

    async def get_daily_pnl(day: str) -> float | None:
        return store.get(day)

    return mgr, {"store": store, "writes": writes, "today": today, "yesterday": yesterday, "get": get_daily_pnl}, writes


@pytest.mark.asyncio
async def test_late_stop_pnl_failed_write_retried_once_without_double_counting() -> None:
    mgr, ctx, writes = _make_manager(yesterday_stored=-3.0)
    yesterday_dt = datetime.now(UTC) - timedelta(days=1)
    yesterday = yesterday_dt.date().isoformat()

    mgr.position_records["pos-1"] = {
        "position_id": "pos-1",
        "symbol": "BTCUSDT",
        "entry_price": 100.0,
        "entry_quantity": 1.0,
        "exit_time": yesterday_dt,
        "exit_order_id": "algo-1",
        "commission_total": 0.0,
        "final_commission": 0.0,
        "fee_status": "known",
        "fee_asset": "USDT",
        "pnl_unknown": True,
    }
    mgr.unpriced_stops["pos-1"] = (Decimal("1.0"), Decimal("0"))

    outcomes: list[Any] = [SimpleNamespace(ok=False), SimpleNamespace(ok=True)]

    async def update_daily_pnl(day: str, value: float, daily_loss_base: float | None = None) -> Any:
        writes.append((day, value, daily_loss_base))
        outcome = outcomes.pop(0) if outcomes else SimpleNamespace(ok=True)
        if getattr(outcome, "ok", True) is not False:
            ctx["store"][day] = value
        return outcome

    with (
        patch.object(position_module.position_client, "get_daily_pnl", side_effect=ctx["get"]),
        patch.object(position_module.position_client, "update_daily_pnl", side_effect=update_daily_pnl),
    ):
        booked = await mgr.record_late_stop_pnl(
            position_id="pos-1",
            exit_price=Decimal("106.9"),
            exit_quantity=Decimal("1.0"),
            realized_pnl=Decimal("6.9"),
            exit_order_id="fill-1",
            commission=None,
        )
        assert booked is True
        # First write refused: memory updated to 3.9, store still -3.0.
        assert float(mgr._fill_ledger[yesterday]) == pytest.approx(3.9)
        assert ctx["store"][yesterday] == pytest.approx(-3.0)
        assert len(writes) == 1

        # Next catch-up retries and persists 3.9 cleanly.
        await mgr._catch_up_held_days()
        assert ctx["store"][yesterday] == pytest.approx(3.9)
        assert float(mgr._fill_ledger[yesterday]) == pytest.approx(3.9)
        assert len(writes) == 2

        # Confirmed day is not written again.
        await mgr._catch_up_held_days()
        assert len(writes) == 2


@pytest.mark.asyncio
async def test_late_stop_pnl_exception_on_first_write_retried() -> None:
    mgr, ctx, writes = _make_manager(yesterday_stored=-3.0)
    yesterday_dt = datetime.now(UTC) - timedelta(days=1)
    yesterday = yesterday_dt.date().isoformat()

    mgr.position_records["pos-2"] = {
        "position_id": "pos-2",
        "symbol": "BTCUSDT",
        "entry_price": 100.0,
        "entry_quantity": 1.0,
        "exit_time": yesterday_dt,
        "exit_order_id": "algo-2",
        "commission_total": 0.0,
        "final_commission": 0.0,
        "fee_status": "known",
        "fee_asset": "USDT",
        "pnl_unknown": True,
    }
    mgr.unpriced_stops["pos-2"] = (Decimal("1.0"), Decimal("0"))

    calls = 0

    async def update_daily_pnl(day: str, value: float, daily_loss_base: float | None = None) -> Any:
        nonlocal calls
        calls += 1
        writes.append((day, value, daily_loss_base))
        if calls == 1:
            raise RuntimeError("transient store error")
        ctx["store"][day] = value
        return SimpleNamespace(ok=True)

    with (
        patch.object(position_module.position_client, "get_daily_pnl", side_effect=ctx["get"]),
        patch.object(position_module.position_client, "update_daily_pnl", side_effect=update_daily_pnl),
    ):
        booked = await mgr.record_late_stop_pnl(
            position_id="pos-2",
            exit_price=Decimal("106.9"),
            exit_quantity=Decimal("1.0"),
            realized_pnl=Decimal("6.9"),
            exit_order_id="fill-2",
            commission=None,
        )
        assert booked is True
        assert ctx["store"][yesterday] == pytest.approx(-3.0)

        await mgr._catch_up_held_days()
        assert ctx["store"][yesterday] == pytest.approx(3.9)
        await mgr._catch_up_held_days()
        assert len(writes) == 2


@pytest.mark.asyncio
async def test_close_and_fee_share_failed_writes_retried_including_today_loss_base() -> None:
    mgr, ctx, writes = _make_manager(yesterday_stored=-3.0, today_stored=1.0)
    today = ctx["today"]
    yesterday_dt = datetime.now(UTC) - timedelta(days=1)
    yesterday = yesterday_dt.date().isoformat()
    mgr._daily_loss_base = 1000.0

    mgr.position_records["pos-close"] = {
        "position_id": "pos-close",
        "symbol": "BTCUSDT",
        "exchange": "binance",
        "side": "LONG",
        "entry_price": 100.0,
        "avg_price": 100.0,
        "entry_quantity": 1.0,
        "quantity": 1.0,
        "commission_total": 0.0,
        "final_commission": 0.0,
        "fee_asset": "USDT",
    }
    mgr.position_records["pos-fee"] = {
        "position_id": "pos-fee",
        "symbol": "BTCUSDT",
        "exchange": "binance",
        "status": "closed",
        "entry_price": 100.0,
        "entry_quantity": 1.0,
        "commission_total": 0.0,
        "final_commission": 0.0,
        "fee_asset": "USDT",
        "exit_time": yesterday_dt,
    }

    fail_first: set[str] = {today, yesterday}

    async def update_daily_pnl(day: str, value: float, daily_loss_base: float | None = None) -> Any:
        writes.append((day, value, daily_loss_base))
        if day in fail_first:
            fail_first.remove(day)
            return SimpleNamespace(ok=False)
        ctx["store"][day] = value
        return SimpleNamespace(ok=True)

    with (
        patch.object(position_module.position_client, "get_daily_pnl", side_effect=ctx["get"]),
        patch.object(position_module.position_client, "update_daily_pnl", side_effect=update_daily_pnl),
        patch.object(position_module.position_client, "get_position", new=AsyncMock(return_value=None)),
        patch.object(position_module.position_client, "update_position", new=AsyncMock(return_value=SimpleNamespace(ok=True))),
        patch.object(position_module.position_client, "close_position", new=AsyncMock(return_value=SimpleNamespace(ok=True))),
        patch.object(position_module.position_client, "correct_closed_position", new=AsyncMock(return_value=SimpleNamespace(ok=True))),
        patch.object(position_module.execution_event_publisher, "publish", new=AsyncMock()),
    ):
        await mgr.record_position_close(
            position_id="pos-close",
            exit_price=105.0,
            exit_qty=1.0,
            exit_order_id="ord-1",
            exit_time=datetime.now(UTC),
            close_reason="tp",
            commission=0.0,
            fee_asset="USDT",
        )
        await mgr.record_close_fee_share(
            position_id="pos-fee",
            commission=0.5,
            fee_asset="USDT",
            exit_order_id="ord-fee-1",
            exit_time=yesterday_dt,
        )
        # Both failed on first write.
        assert ctx["store"][today] == pytest.approx(1.0)
        assert ctx["store"][yesterday] == pytest.approx(-3.0)

        await mgr._catch_up_held_days()
        assert ctx["store"][today] == pytest.approx(6.0)
        assert ctx["store"][yesterday] == pytest.approx(-3.5)
        # Today's retry kept daily_loss_base=1000.0
        today_writes = [w for w in writes if w[0] == today]
        assert today_writes[-1][2] == pytest.approx(1000.0)
