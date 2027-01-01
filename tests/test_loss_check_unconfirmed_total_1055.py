"""#1055: the daily loss check never trusts a stored total that lacks an unconfirmed loss."""

from __future__ import annotations

import asyncio
from collections.abc import Iterator
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from unittest.mock import AsyncMock, patch

import pytest

import tradeengine.position_manager as position_module
from tests.test_repeat_day_total_1045 import (
    BASE,
    STORED,
    _Engine,
    _SlowWrite,
    engine,
    publish,
)
from tradeengine.position_manager import daily_pnl_persist_failures_consecutive

__all__ = ["engine", "publish"]  # fixtures

pytestmark = [
    pytest.mark.asyncio,
    pytest.mark.parametrize("engine", [0], indirect=True, ids=["today"]),
]

LOSS = -100.0
REAL = STORED + LOSS


@pytest.fixture(autouse=True)
def limits(engine: _Engine) -> Iterator[None]:
    """A loss limit of 50, and a short wait for the repeat step."""
    engine.pm.max_daily_loss_pct = 0.05
    with patch.object(position_module, "DAY_TOTAL_REPEAT_LIMIT_S", 0.02):
        yield


async def _lose(engine: _Engine, loss: float = LOSS) -> None:
    await engine.close(exit_price=100.0 + loss, commission=0.0)


async def _allowed(engine: _Engine) -> bool:
    return await engine.pm.check_daily_loss_limits()


@pytest.mark.parametrize("failure", ["refused", "raises"])
async def test_a_loss_the_store_refuses_stops_orders(
    engine: _Engine, failure: str
) -> None:
    engine.store.failure, engine.store.failures = failure, 4
    await _lose(engine)
    for _ in range(3):
        assert await _allowed(engine) is False
        assert engine.stored() == STORED
    assert engine.pm.get_daily_pnl() == REAL
    # The store takes the write again: its total is used, and the base is kept.
    assert await _allowed(engine) is False
    assert engine.store.days[engine.day] == {"daily_pnl": REAL, "daily_loss_base": BASE}
    assert engine.day not in engine.pm._unpersisted_days


async def test_a_loss_whose_write_hangs_stops_orders(engine: _Engine) -> None:
    engine.store.failures = 1
    await _lose(engine)
    hanging = _SlowWrite()
    engine.store.slow = [hanging]
    assert await _allowed(engine) is False
    assert await _allowed(engine) is False
    hanging.land.set()
    hanging.answer.set()
    await asyncio.sleep(0.01)
    assert await _allowed(engine) is False
    assert engine.stored() == REAL


async def test_a_loss_booked_while_the_repeat_is_busy_with_an_older_day_counts(
    engine: _Engine,
) -> None:
    """The busy repeat step does not take in a day that was added after it started."""
    older = (datetime.now(UTC) - timedelta(days=1)).date().isoformat()
    engine.store.days[older] = {"daily_pnl": 0.0, "daily_loss_base": BASE}
    assert await engine.pm._apply_to_ledger(older, Decimal("-1"))
    busy = _SlowWrite()
    engine.store.slow = [busy]
    assert await _allowed(engine) is True
    assert busy.started.is_set()
    engine.store.failures = 1
    await _lose(engine)
    assert await _allowed(engine) is False
    assert engine.stored() == STORED
    busy.land.set()
    busy.answer.set()
    await asyncio.sleep(0.01)
    assert await _allowed(engine) is False
    assert engine.stored() == REAL
    assert engine.stored(older) == -1.0


@pytest.mark.parametrize(
    ("stored", "booked", "allowed"),
    [
        (-60.0, 100.0, False),
        (-60.0, 20.0, False),
        (-3.0, 20.0, True),
        (-3.0, -47.0, True),
        (-3.0, -47.01, False),
    ],
    ids=["gain", "small-gain", "both-fine", "at-limit", "past-limit"],
)
async def test_the_lower_total_counts_while_unconfirmed(
    engine: _Engine, stored: float, booked: float, allowed: bool
) -> None:
    engine.store.days[engine.day]["daily_pnl"] = stored
    engine.store.failures = 3
    await _lose(engine, booked)
    assert await _allowed(engine) is allowed
    assert engine.pm.get_daily_pnl() == pytest.approx(min(stored, stored + booked))


@pytest.mark.parametrize(
    ("stored", "allowed"), [(-49.99, True), (-50.0, True), (-50.01, False)]
)
@pytest.mark.parametrize("memory", [-500.0, 500.0])
async def test_a_confirmed_day_still_uses_the_stored_total(
    engine: _Engine, stored: float, memory: float, allowed: bool
) -> None:
    engine.pm._fill_ledger[engine.day] = Decimal(str(memory))
    engine.store.days[engine.day]["daily_pnl"] = stored
    assert await _allowed(engine) is allowed
    assert engine.pm.get_daily_pnl() == stored


async def test_a_failed_read_still_refuses(engine: _Engine) -> None:
    with patch.object(
        position_module.position_client,
        "get_daily_pnl_record",
        AsyncMock(side_effect=RuntimeError("store down")),
    ):
        assert await _allowed(engine) is False
    assert await _allowed(engine) is True


@pytest.mark.parametrize("listed_before", [True, False])
async def test_a_loss_confirmed_during_the_read_counts(
    engine: _Engine, listed_before: bool
) -> None:
    await engine.check()
    if listed_before:
        engine.store.failures = 2
        await _lose(engine)
    reading, read = asyncio.Event(), asyncio.Event()

    async def slow_read(day: str) -> dict[str, float | None]:
        row = dict(engine.store.days[day])
        reading.set()
        await read.wait()
        return row

    with patch.object(
        position_module.position_client, "get_daily_pnl_record", slow_read
    ):
        check = asyncio.create_task(_allowed(engine))
        await asyncio.wait_for(reading.wait(), 1)
        if listed_before:
            await engine.pm._persist_merged(engine.day, Decimal("0"))
        else:
            await _lose(engine)
        assert engine.stored() == REAL
        assert engine.day not in engine.pm._unpersisted_days
        read.set()
        assert await check is False


async def test_a_loss_booked_before_the_change_of_day_was_seen_counts(
    engine: _Engine,
) -> None:
    engine.pm._daily_pnl_date = datetime.now(UTC).date() - timedelta(days=1)
    assert await engine.pm._apply_to_ledger(engine.day, Decimal(str(LOSS)))
    engine.store.failures = 3
    assert await _allowed(engine) is False
    assert await _allowed(engine) is False
    assert await _allowed(engine) is False
    assert engine.stored() == REAL


async def test_a_loss_held_since_a_restart_counts(engine: _Engine) -> None:
    with patch.object(
        position_module.position_client,
        "get_daily_pnl",
        AsyncMock(side_effect=RuntimeError("store down")),
    ):
        await _lose(engine)
    engine.store.failures = 3
    for _ in range(3):
        assert await _allowed(engine) is False
        assert engine.stored() == STORED
    assert await _allowed(engine) is False
    assert engine.stored() == REAL


@pytest.mark.parametrize("held", [0.0, -30.0])
@pytest.mark.parametrize("failures", [0, 1])
async def test_the_sync_after_a_failed_start_keeps_the_stored_loss(
    engine: _Engine, held: float, failures: int
) -> None:
    engine.store.days[engine.day]["daily_pnl"] = -60.0
    engine.pm._daily_loss_base = 900.0  # sampled after the loss
    if held:
        engine.pm._pending_fills[engine.day] = Decimal(str(held))
    with patch.object(
        position_module.position_client,
        "get_daily_pnl_record",
        AsyncMock(side_effect=RuntimeError("store down")),
    ):
        await engine.pm._load_daily_pnl_from_store()
        daily_pnl_persist_failures_consecutive.set(0)
        await engine.pm._sync_positions_to_store()
    assert engine.stored() == -60.0
    assert daily_pnl_persist_failures_consecutive._value.get() == 1
    engine.store.failures = failures
    await engine.pm._sync_positions_to_store()
    assert await _allowed(engine) is False
    assert engine.store.days[engine.day] == {
        "daily_pnl": -60.0 + held,
        "daily_loss_base": BASE,
    }


async def test_the_sync_still_opens_a_day_that_has_no_row(engine: _Engine) -> None:
    del engine.store.days[engine.day]
    assert await _allowed(engine) is False
    await engine.pm._sync_positions_to_store()
    assert engine.stored() == 0.0
    assert await _allowed(engine) is True
