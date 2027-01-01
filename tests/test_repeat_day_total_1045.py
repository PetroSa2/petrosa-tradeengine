"""#1045: a day total the store did not take is written again until the store confirms it."""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable, Iterator
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, patch

import pytest

import tradeengine.position_manager as position_module
from tradeengine.position_manager import PositionManager
from tradeengine.services.execution_event_publisher import execution_event_publisher

BASE = 1000.0
STORED = -3.0


class _Store:
    """The stored day rows; the next ``failures`` day writes are refused, raise or hang."""

    def __init__(self) -> None:
        self.days: dict[str, dict[str, float | None]] = {}
        self.writes: list[tuple[str, float]] = []
        self.failures = 0
        self.failure = "refused"

    async def get_record(self, day: str) -> dict[str, float | None] | None:
        return self.days.get(day)

    async def get(self, day: str) -> float | None:
        row = self.days.get(day)
        return None if row is None else row["daily_pnl"]

    async def update(
        self, day: str, value: float, daily_loss_base: float | None = None
    ) -> SimpleNamespace:
        self.writes.append((day, value))
        if self.failures:
            self.failures -= 1
            if self.failure == "raises":
                raise RuntimeError("store down")
            if self.failure == "hangs":
                await asyncio.sleep(60)
            return SimpleNamespace(ok=False, error="refused")
        row = self.days.setdefault(day, {"daily_loss_base": None})
        row["daily_pnl"] = value
        if daily_loss_base is not None:
            row["daily_loss_base"] = daily_loss_base
        return SimpleNamespace(ok=True, error=None)


class _Engine:
    def __init__(self, days_ago: int) -> None:
        now = datetime.now(UTC)
        self.closed_at = now - timedelta(days=days_ago)
        self.today = now.date().isoformat()
        self.day = self.closed_at.date().isoformat()
        self.store = _Store()
        for day in {self.day, self.today}:
            self.store.days[day] = {"daily_pnl": STORED, "daily_loss_base": BASE}
        self.pm = PositionManager()
        self.pm._daily_pnl_date = now.date()
        # A row opened since the engine started: no ``entry_quantity``.
        self.pm.position_records["P1"] = {
            "position_id": "P1",
            "strategy_id": "S",
            "symbol": "BTCUSDT",
            "position_side": "LONG",
            "quantity": 1.0,
            "entry_price": 100.0,
            "entry_time": self.closed_at - timedelta(hours=1),
            "status": "open",
        }

    async def close(self, **extra: Any) -> dict[str, Any] | None:
        fields: dict[str, Any] = {
            "position_id": "P1",
            "exit_price": 107.0,
            "exit_qty": 1.0,
            "exit_order_id": "801",
            "exit_time": self.closed_at,
            "close_reason": "stop_loss",
            "commission": 0.1,
            "fee_asset": "USDT",
            **extra,
        }
        return await self.pm.record_position_close(**fields)

    async def unpriced_close(self) -> None:
        await self.close(exit_price=None, commission=None, pnl_unknown=True)

    async def check(self, times: int = 1) -> None:
        for _ in range(times):
            await self.pm.check_daily_loss_limits()

    def stored(self, day: str | None = None) -> float | None:
        return self.store.days[day or self.day]["daily_pnl"]

    def written(self) -> list[float]:
        return [value for day, value in self.store.writes if day == self.day]


@pytest.fixture
def publish() -> AsyncMock:
    return AsyncMock()


@pytest.fixture
def engine(request: pytest.FixtureRequest, publish: AsyncMock) -> Iterator[_Engine]:
    built = _Engine(getattr(request, "param", 1))
    client = SimpleNamespace(
        get_position=AsyncMock(return_value=None),
        update_position=AsyncMock(return_value=SimpleNamespace(ok=True)),
        upsert_position=AsyncMock(return_value=SimpleNamespace(ok=True, error=None)),
        get_daily_pnl=built.store.get,
        get_daily_pnl_record=built.store.get_record,
        update_daily_pnl=built.store.update,
    )
    with (
        patch.object(position_module, "position_client", client),
        patch.object(position_module, "RISK_MANAGEMENT_ENABLED", True),
        patch.object(execution_event_publisher, "publish", publish),
        patch.object(
            built.pm, "_refresh_portfolio_value", AsyncMock(return_value=True)
        ),
        patch.object(built.pm, "_export_position_closed_metrics", AsyncMock()),
    ):
        yield built


async def _no_setup(_: _Engine) -> None:
    return None


async def _late_stop(engine: _Engine) -> None:
    assert await engine.pm.record_late_stop_pnl(
        "P1", Decimal("107"), Decimal("1"), Decimal("7"), "801", 0.1
    )


async def _close(engine: _Engine) -> None:
    assert await engine.close()


async def _close_without_fee(engine: _Engine) -> None:
    await engine.close(commission=None, fee_asset=None)


async def _fee_share(engine: _Engine) -> None:
    assert await engine.pm.record_close_fee_share(
        "P1", 0.1, "USDT", "801", engine.closed_at
    )


async def _entry_fee(engine: _Engine) -> None:
    assert await engine.pm.persist_entry_fill(
        {
            "symbol": "BTCUSDT",
            "order_id": "700",
            "trade_id": "1",
            "trade_time": engine.closed_at,
            "commission": 0.1,
            "fee_asset": "USDT",
        }
    )


Step = Callable[[_Engine], Awaitable[None]]
BOOKINGS = [
    pytest.param(_Engine.unpriced_close, _late_stop, 3.9, id="late-stop"),
    pytest.param(_no_setup, _close, 3.9, id="close"),
    pytest.param(_close_without_fee, _fee_share, 3.9, id="fee-share"),
    pytest.param(_no_setup, _entry_fee, -3.1, id="entry-fee"),
]


@pytest.mark.asyncio
@pytest.mark.parametrize("engine", [1, 0], indirect=True, ids=["past-day", "today"])
@pytest.mark.parametrize("failure", ["refused", "raises"])
@pytest.mark.parametrize("failed_writes", [1, 3])
@pytest.mark.parametrize(("before", "book", "total"), BOOKINGS)
async def test_a_failed_day_total_is_repeated_until_confirmed(
    engine: _Engine,
    failure: str,
    failed_writes: int,
    before: Step,
    book: Step,
    total: float,
) -> None:
    await before(engine)
    old = engine.stored()
    engine.store.failure, engine.store.failures = failure, failed_writes
    engine.store.writes.clear()

    await book(engine)
    assert engine.stored() == old
    memory = engine.pm._fill_ledger[engine.day]
    assert float(memory) == pytest.approx(total)

    await engine.check(failed_writes)
    assert engine.stored() == pytest.approx(total)
    assert engine.pm._fill_ledger[engine.day] == memory
    assert engine.written() == [pytest.approx(total)] * (failed_writes + 1)

    await engine.check(3)
    assert len(engine.written()) == failed_writes + 1
    assert engine.store.days[engine.day]["daily_loss_base"] == BASE
    assert engine.store.days[engine.today]["daily_loss_base"] == BASE
    if engine.day == engine.today:
        assert engine.pm.daily_pnl == pytest.approx(total)
    else:
        assert engine.stored(engine.today) == STORED


@pytest.mark.asyncio
@pytest.mark.parametrize("engine", [1, 0], indirect=True, ids=["past-day", "today"])
@pytest.mark.parametrize(("before", "book", "total"), BOOKINGS)
async def test_a_confirmed_day_total_is_written_once(
    engine: _Engine, before: Step, book: Step, total: float
) -> None:
    await before(engine)
    engine.store.writes.clear()
    await book(engine)
    await engine.check(3)
    assert engine.written() == [pytest.approx(total)]


@pytest.mark.asyncio
@pytest.mark.parametrize("engine", [0], indirect=True)
async def test_a_base_known_only_in_memory_goes_with_the_repeated_write(
    engine: _Engine,
) -> None:
    engine.store.days[engine.day]["daily_loss_base"] = None
    engine.pm._daily_loss_base = 900.0
    engine.store.failures = 1
    await engine.close()
    await engine.check()
    assert engine.store.days[engine.day] == {
        "daily_pnl": pytest.approx(3.9),
        "daily_loss_base": 900.0,
    }


@pytest.mark.asyncio
async def test_a_second_booking_on_a_failed_day_keeps_both_values(
    engine: _Engine,
) -> None:
    engine.store.failures = 2
    await engine.close(exit_qty=0.5)
    await engine.close(exit_qty=0.5, exit_order_id="802")
    await engine.check(2)
    assert engine.stored() == pytest.approx(STORED + 7.0 - 0.2)
    assert len(engine.written()) == 3


@pytest.mark.asyncio
async def test_a_cancelled_write_is_repeated(engine: _Engine) -> None:
    engine.store.failure, engine.store.failures = "hangs", 1
    with pytest.raises(asyncio.TimeoutError):
        await asyncio.wait_for(engine.close(), 0.05)
    await engine.check()
    assert engine.stored() == pytest.approx(3.9)


@pytest.mark.asyncio
async def test_a_raising_day_write_does_not_lose_the_close_event(
    engine: _Engine, publish: AsyncMock
) -> None:
    engine.store.failure, engine.store.failures = "raises", 1
    assert await engine.close()
    publish.assert_awaited_once()


@pytest.mark.asyncio
@pytest.mark.parametrize("engine", [0], indirect=True)
async def test_a_failed_total_of_today_survives_the_change_of_day(
    engine: _Engine,
) -> None:
    engine.store.failures = 1
    await engine.close()
    # The next day starts: today's date moves back by one in the engine.
    yesterday = (datetime.now(UTC).date() - timedelta(days=1)).isoformat()
    engine.pm._daily_pnl_date = datetime.now(UTC).date() - timedelta(days=1)
    engine.pm._fill_ledger[yesterday] = engine.pm._fill_ledger.pop(engine.day)
    engine.pm._unpersisted_days = {
        yesterday if day == engine.day else day for day in engine.pm._unpersisted_days
    }
    engine.store.failures = 1  # the rollover's own write of the closing day
    await engine.check(2)
    assert engine.stored(yesterday) == pytest.approx(3.9)
