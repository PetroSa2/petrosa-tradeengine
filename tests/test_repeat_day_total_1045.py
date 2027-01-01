"""#1045: a day total the store did not take is written again until the store confirms it."""

from __future__ import annotations

import asyncio
import itertools
from collections.abc import Awaitable, Callable, Iterator
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from types import SimpleNamespace
from typing import Any, cast
from unittest.mock import AsyncMock, patch

import pytest

import tradeengine.position_manager as position_module
from tradeengine.position_manager import PositionManager
from tradeengine.services.execution_event_publisher import execution_event_publisher

BASE = 1000.0
STORED = -3.0


class _SlowWrite:
    """A day write that lands and answers when told, also after its caller gave up."""

    def __init__(self, ok: bool = True) -> None:
        self.ok = ok
        self.started = asyncio.Event()
        self.land = asyncio.Event()
        self.answer = asyncio.Event()


class _Store:
    """The stored day rows; the next ``failures`` day writes are refused, raise or hang.

    Each entry of ``slow`` takes one day write instead.
    """

    def __init__(self) -> None:
        self.days: dict[str, dict[str, float | None]] = {}
        self.writes: list[tuple[str, float]] = []
        self.failures = 0
        self.failure = "refused"
        self.slow: list[_SlowWrite] = []

    async def get_record(self, day: str) -> dict[str, float | None] | None:
        return self.days.get(day)

    async def get(self, day: str) -> float | None:
        row = self.days.get(day)
        return None if row is None else row["daily_pnl"]

    async def update(
        self, day: str, value: float, daily_loss_base: float | None = None
    ) -> SimpleNamespace:
        self.writes.append((day, value))
        if self.slow:
            # The server finishes a request its client no longer waits for.
            write = self.slow.pop(0)
            return await asyncio.shield(
                asyncio.ensure_future(self._slowly(write, day, value, daily_loss_base))
            )
        if self.failures:
            self.failures -= 1
            if self.failure == "raises":
                raise RuntimeError("store down")
            if self.failure == "hangs":
                await asyncio.sleep(60)
            return SimpleNamespace(ok=False, error="refused")
        self._take(day, value, daily_loss_base)
        return SimpleNamespace(ok=True, error=None)

    async def _slowly(
        self, write: _SlowWrite, day: str, value: float, daily_loss_base: float | None
    ) -> SimpleNamespace:
        write.started.set()
        await write.land.wait()
        self._take(day, value, daily_loss_base)
        await write.answer.wait()
        return SimpleNamespace(ok=write.ok, error=None if write.ok else "timeout")

    def _take(self, day: str, value: float, daily_loss_base: float | None) -> None:
        row = self.days.setdefault(day, {"daily_loss_base": None})
        row["daily_pnl"] = value
        if daily_loss_base is not None:
            row["daily_loss_base"] = daily_loss_base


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
        disconnect=AsyncMock(),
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


HALF = {"exit_qty": 0.5, "commission": 0.0}
REAL = STORED + 7.0  # both halves of the close booked


async def _settle() -> None:
    for _ in range(20):
        await asyncio.sleep(0)


async def _first_half(engine: _Engine) -> None:
    await engine.close(**HALF)


async def _second_half(engine: _Engine) -> None:
    await engine.close(**HALF, exit_order_id="802")


async def _sync(engine: _Engine) -> None:
    await engine.pm._sync_positions_to_store()


@pytest.fixture
def short_limit() -> Iterator[None]:
    with patch.object(position_module, "DAY_TOTAL_REPEAT_LIMIT_S", 0.02):
        yield


@pytest.mark.asyncio
@pytest.mark.usefixtures("short_limit")
async def test_a_hanging_repeat_holds_the_check_for_one_limit_only(
    engine: _Engine,
) -> None:
    await engine.close()
    days = {engine.day, "2026-01-02", "2026-01-03", "2026-01-04"}
    for day in days:
        engine.pm._fill_ledger[day] = Decimal("3.9")
        engine.pm._unpersisted_days.add(day)
    writes = [_SlowWrite(ok=False) for _ in days]
    engine.store.slow = list(writes)
    engine.store.writes.clear()

    await asyncio.wait_for(engine.check(3), 5)
    assert engine.pm._unpersisted_days == days
    # One step at a time, no pile of requests; the newest day goes first.
    assert [day for day, _ in engine.store.writes] == [max(days)]

    for write in writes:
        write.land.set()
        write.answer.set()
    await _settle()
    await engine.check()
    assert engine.pm._unpersisted_days == set()
    assert {engine.stored(day) for day in days} == {3.9}


@pytest.mark.asyncio
@pytest.mark.usefixtures("short_limit")
async def test_a_close_does_not_wait_for_a_hanging_repeat(engine: _Engine) -> None:
    engine.store.failures = 1
    await _first_half(engine)
    hanging = _SlowWrite()
    engine.store.slow = [hanging]
    await engine.check()
    await asyncio.wait_for(_second_half(engine), 1)
    assert engine.stored() == pytest.approx(REAL)
    hanging.land.set()
    hanging.answer.set()
    await _settle()


# The ways two open writes can land (l) and answer (a): each lands before its own answer.
ORDERS = [
    order
    for order in itertools.permutations(["l1", "a1", "l2", "a2"])
    if order.index("l1") < order.index("a1") and order.index("l2") < order.index("a2")
]


@pytest.mark.asyncio
@pytest.mark.usefixtures("short_limit")
@pytest.mark.parametrize("engine", [0], indirect=True)
@pytest.mark.parametrize("order", ORDERS, ids="-".join)
@pytest.mark.parametrize("first_ok", [True, False], ids=["ok1", "failed1"])
@pytest.mark.parametrize("second_ok", [True, False], ids=["ok2", "failed2"])
@pytest.mark.parametrize("first", ["booking", "repeat", "sync"])
async def test_two_open_writes_end_right_in_every_order(
    engine: _Engine,
    first: str,
    first_ok: bool,
    second_ok: bool,
    order: tuple[str, ...],
) -> None:
    one, two = _SlowWrite(first_ok), _SlowWrite(second_ok)
    if first == "booking":
        engine.store.slow = [one]
        older = asyncio.create_task(_first_half(engine))
    else:
        engine.store.failures = 1 if first == "repeat" else 0
        await _first_half(engine)
        engine.store.slow = [one]
        older = asyncio.create_task(
            engine.check() if first == "repeat" else _sync(engine)
        )
    await asyncio.wait_for(one.started.wait(), 1)
    if first == "repeat":
        await older  # the limit cut the wait; the write is still open
    engine.store.slow = [two]
    newer = asyncio.create_task(_second_half(engine))
    await asyncio.wait_for(two.started.wait(), 1)

    for step in order:
        write = one if step[1] == "1" else two
        (write.land if step[0] == "l" else write.answer).set()
        await _settle()
    await asyncio.gather(older, newer)

    assert float(engine.pm._fill_ledger[engine.day]) == pytest.approx(REAL)
    assert (
        engine.stored() == pytest.approx(REAL)
        or engine.day in engine.pm._unpersisted_days
    )
    await engine.check()
    assert engine.stored() == pytest.approx(REAL)
    assert engine.day not in engine.pm._unpersisted_days
    assert engine.store.days[engine.day]["daily_loss_base"] == BASE


@pytest.mark.asyncio
async def test_a_value_booked_during_a_confirmed_write_keeps_the_day_listed(
    engine: _Engine,
) -> None:
    write = _SlowWrite()
    engine.store.slow = [write]
    closing = asyncio.create_task(_first_half(engine))
    await asyncio.wait_for(write.started.wait(), 1)
    # The second booking is in the ledger, its own write has not started yet.
    assert await engine.pm._apply_to_ledger(engine.day, Decimal("3.5"))
    write.land.set()
    write.answer.set()
    await closing
    assert engine.day in engine.pm._unpersisted_days
    await engine.check()
    assert engine.stored() == pytest.approx(REAL)


@pytest.mark.asyncio
@pytest.mark.parametrize("engine", [0], indirect=True)
async def test_the_sync_does_not_store_an_older_total(engine: _Engine) -> None:
    engine.store.failures = 2
    await engine.close(exit_price=50.0, commission=0.0)
    await engine.check()  # the repeat fails
    engine.pm.daily_pnl = STORED  # the loss check can leave an older total here
    await _sync(engine)
    assert engine.stored() == pytest.approx(STORED - 50.0)
    engine.pm.max_daily_loss_pct = 0.05
    assert await engine.pm.check_daily_loss_limits() is False
    assert engine.stored() == pytest.approx(STORED - 50.0)
    assert engine.store.days[engine.day]["daily_loss_base"] == BASE


@pytest.mark.asyncio
@pytest.mark.parametrize("engine", [0], indirect=True)
async def test_a_late_opening_zero_does_not_replace_a_newer_total(
    engine: _Engine,
) -> None:
    engine.pm._daily_pnl_date = datetime.now(UTC).date() - timedelta(days=1)
    opening = _SlowWrite()
    engine.store.slow = [opening]
    rolling = asyncio.create_task(engine.pm._roll_daily_pnl_if_new_day())
    await asyncio.wait_for(opening.started.wait(), 1)
    await asyncio.wait_for(_entry_fee(engine), 1)  # a close waits for the new day
    opening.land.set()
    opening.answer.set()
    await rolling
    await engine.check()
    assert engine.stored() == pytest.approx(-0.1)


async def _reduce(
    engine: _Engine,
    position_id: str | None,
    price: float,
    filled: float = 1.0,
    held: float = 1.0,
) -> None:
    engine.pm.positions[("BTCUSDT", "LONG")] = {
        "symbol": "BTCUSDT",
        "position_side": "LONG",
        "quantity": held,
        "avg_price": 100.0,
    }
    order = SimpleNamespace(
        symbol="BTCUSDT",
        position_side="LONG",
        side="sell",
        amount=filled,
        target_price=None,
        position_id=position_id,
        exchange="binance",
        reduce_only=True,
    )
    await engine.pm.update_position(
        cast(Any, order),
        {"fill_price": price, "amount": filled, "order_id": "801", "commission": 0.0},
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("engine", [0], indirect=True)
@pytest.mark.parametrize("seeded", [True, False], ids=["seeded", "unseeded"])
@pytest.mark.parametrize("then", [_sync, _Engine.check], ids=["sync", "check"])
async def test_a_close_without_a_position_row_reaches_the_stored_total(
    engine: _Engine, seeded: bool, then: Step
) -> None:
    engine.pm.max_daily_loss_pct = 0.05
    if seeded:
        await engine.check()
    await _reduce(engine, None, 50.0)
    await then(engine)
    assert engine.stored() == pytest.approx(STORED - 50.0)
    assert await engine.pm.check_daily_loss_limits() is False


@pytest.mark.asyncio
@pytest.mark.parametrize("engine", [0], indirect=True)
@pytest.mark.parametrize("position_id", ["P1", None], ids=["same-row", "no-row"])
async def test_a_close_the_fill_stream_recorded_first_is_booked_once(
    engine: _Engine, position_id: str | None
) -> None:
    await engine.close(exit_price=50.0, commission=0.0)
    await _reduce(engine, position_id, 50.0)
    await engine.check()
    assert engine.stored() == pytest.approx(STORED - 50.0)


@pytest.mark.asyncio
@pytest.mark.parametrize("engine", [0], indirect=True)
@pytest.mark.parametrize("parts", [1, 2])
async def test_a_row_that_records_the_same_fill_later_books_it_once(
    engine: _Engine, parts: int
) -> None:
    await _reduce(engine, None, 50.0)
    await engine.check()
    for part in range(parts):
        await engine.close(
            exit_price=50.0, exit_qty=1.0 / parts, commission=0.0, trade_id=str(part)
        )
        assert engine.stored() == pytest.approx(STORED - 50.0)


@pytest.mark.asyncio
@pytest.mark.parametrize("engine", [0], indirect=True)
async def test_a_row_that_records_the_fill_while_the_day_is_read_books_it_once(
    engine: _Engine,
) -> None:
    reading, read = asyncio.Event(), asyncio.Event()

    async def slow_read(day: str) -> float:
        reading.set()
        await read.wait()
        return STORED

    with patch.object(position_module.position_client, "get_daily_pnl", slow_read):
        reducing = asyncio.create_task(_reduce(engine, None, 50.0))
        await asyncio.wait_for(reading.wait(), 1)
        closing = asyncio.create_task(engine.close(exit_price=50.0, commission=0.0))
        await _settle()
        read.set()
        await asyncio.gather(reducing, closing)
    await engine.check()
    assert engine.stored() == pytest.approx(STORED - 50.0)


@pytest.mark.asyncio
@pytest.mark.parametrize("engine", [0], indirect=True)
async def test_the_same_reduce_result_twice_is_booked_once(engine: _Engine) -> None:
    await _reduce(engine, None, 50.0)
    await _reduce(engine, None, 50.0)
    await engine.check()
    assert engine.stored() == pytest.approx(STORED - 50.0)


@pytest.mark.asyncio
@pytest.mark.parametrize("engine", [0], indirect=True)
async def test_a_rowless_close_waits_for_a_day_that_cannot_be_read(
    engine: _Engine,
) -> None:
    engine.pm.max_daily_loss_pct = 0.05
    with patch.object(
        position_module.position_client,
        "get_daily_pnl",
        AsyncMock(side_effect=RuntimeError("store down")),
    ):
        await _reduce(engine, None, 50.0)
    assert engine.stored() == STORED
    assert await engine.pm.check_daily_loss_limits() is False
    assert engine.stored() == pytest.approx(STORED - 50.0)


@pytest.mark.asyncio
@pytest.mark.parametrize("engine", [0], indirect=True)
@pytest.mark.parametrize("failure", ["refused", "raises"])
async def test_a_rowless_close_is_stored_once_the_store_takes_writes(
    engine: _Engine, failure: str
) -> None:
    engine.pm.max_daily_loss_pct = 0.05
    await engine.check()
    engine.store.failure, engine.store.failures = failure, 3
    await _reduce(engine, None, 50.0)
    await _sync(engine)
    await engine.check(2)
    assert engine.stored() == STORED
    assert await engine.pm.check_daily_loss_limits() is False
    assert engine.stored() == pytest.approx(STORED - 50.0)
    assert engine.store.days[engine.day]["daily_loss_base"] == BASE


async def _book(engine: _Engine, value: str) -> None:
    await engine.pm._apply_to_ledger(engine.day, Decimal(value))
    await engine.pm._persist_merged(engine.day, Decimal("0"))


@pytest.mark.asyncio
async def test_an_older_write_does_not_count_as_alone_after_a_newer_one(
    engine: _Engine,
) -> None:
    one, two = _SlowWrite(), _SlowWrite()
    engine.store.slow = [one, two]
    older = asyncio.create_task(_book(engine, "8"))
    await asyncio.wait_for(one.started.wait(), 1)
    newer = asyncio.create_task(_book(engine, "-2"))
    await asyncio.wait_for(two.started.wait(), 1)
    engine.store.failures = 1
    await _book(engine, "2")  # the total is the one of the older write again; refused

    one.land.set()
    await _settle()
    two.land.set()
    await _settle()
    one.answer.set()
    await older
    assert engine.stored() == 3.0
    assert engine.day in engine.pm._unpersisted_days
    two.answer.set()
    await newer
    await engine.check()
    assert engine.stored() == 5.0


@pytest.mark.asyncio
@pytest.mark.parametrize("engine", [1, 0], indirect=True, ids=["past-day", "today"])
async def test_a_clean_stop_stores_a_refused_total(engine: _Engine) -> None:
    engine.store.failures = 1
    await engine.close()
    await engine.pm.close()
    assert engine.stored() == pytest.approx(3.9)
    assert engine.store.days[engine.day]["daily_loss_base"] == BASE


@pytest.mark.asyncio
@pytest.mark.usefixtures("short_limit")
async def test_a_clean_stop_does_not_wait_for_a_hanging_repeat(engine: _Engine) -> None:
    engine.store.failures = 1
    await engine.close()
    hanging = _SlowWrite()
    engine.store.slow = [hanging]
    await asyncio.wait_for(engine.pm.close(), 1)
    hanging.land.set()
    hanging.answer.set()
    await _settle()


@pytest.mark.asyncio
@pytest.mark.parametrize("engine", [0], indirect=True)
@pytest.mark.parametrize("before", [0, 1, 2], ids=["reply-first", "between", "last"])
async def test_an_order_recorded_in_parts_and_reported_whole_is_booked_once(
    engine: _Engine, before: int
) -> None:
    for step in range(3):
        if step == before:
            await _reduce(engine, None, 50.0)
            await engine.check()
            assert engine.stored() == pytest.approx(STORED - 50.0)
        if step < 2:
            await engine.close(
                exit_price=50.0, exit_qty=0.5, commission=0.0, trade_id=str(step)
            )
        if step >= before:
            await engine.check()
            assert engine.stored() == pytest.approx(STORED - 50.0)


@pytest.mark.asyncio
@pytest.mark.parametrize("engine", [0], indirect=True)
@pytest.mark.parametrize("cut", ["row-write", "day-total-write"])
async def test_a_close_cut_off_and_retried_is_booked_once(
    engine: _Engine, cut: str
) -> None:
    await engine.check()
    engine.pm.max_daily_loss_pct = 0.05

    async def hang(*_: Any, **__: Any) -> None:
        await asyncio.sleep(60)

    method = "update_position" if cut == "row-write" else "update_daily_pnl"
    with patch.object(position_module.position_client, method, hang):
        with pytest.raises(asyncio.TimeoutError):
            await asyncio.wait_for(_reduce(engine, "P1", 50.0), 0.05)
    await _reduce(engine, "P1", 50.0)  # the caller tries again
    await _sync(engine)
    assert engine.stored() == pytest.approx(STORED - 50.0)
    assert await engine.pm.check_daily_loss_limits() is False
    assert engine.stored() == pytest.approx(STORED - 50.0)


@pytest.mark.asyncio
@pytest.mark.parametrize("engine", [0], indirect=True)
async def test_a_reply_during_the_row_write_is_booked_once(engine: _Engine) -> None:
    writing, written = asyncio.Event(), asyncio.Event()

    async def slow_write(*_: Any, **__: Any) -> SimpleNamespace:
        writing.set()
        await written.wait()
        return SimpleNamespace(ok=True, error=None)

    with patch.object(position_module.position_client, "update_position", slow_write):
        closing = asyncio.create_task(engine.close(exit_price=50.0, commission=0.0))
        await asyncio.wait_for(writing.wait(), 1)
        await _reduce(engine, "P1", 50.0)
        assert float(engine.pm._fill_ledger[engine.day]) == STORED - 50.0
        written.set()
        await closing
    assert engine.stored() == pytest.approx(STORED - 50.0)


@pytest.mark.asyncio
@pytest.mark.parametrize("engine", [0], indirect=True)
async def test_a_part_a_row_booked_is_left_out_once_when_memory_already_lacks_it(
    engine: _Engine,
) -> None:
    await engine.close(exit_price=50.0, exit_qty=0.4, commission=0.0, trade_id="1")
    await _reduce(engine, None, 50.0, filled=1.0, held=0.6)
    await engine.check()
    assert engine.stored() == pytest.approx(STORED - 50.0)


@pytest.mark.asyncio
@pytest.mark.parametrize("engine", [0], indirect=True)
async def test_a_fill_larger_than_memory_holds_books_only_what_memory_holds(
    engine: _Engine,
) -> None:
    await _reduce(engine, None, 50.0, filled=1.0, held=0.6)
    await engine.check()
    assert engine.stored() == pytest.approx(STORED - 30.0)


@pytest.mark.asyncio
@pytest.mark.parametrize("engine", [0], indirect=True)
async def test_a_row_larger_than_the_rowless_booking_takes_back_no_more_than_it(
    engine: _Engine,
) -> None:
    await _reduce(engine, None, 50.0, filled=0.5)
    await engine.close(exit_price=50.0, commission=0.0)
    assert engine.stored() == pytest.approx(STORED - 50.0)


@pytest.mark.asyncio
@pytest.mark.parametrize("engine", [0], indirect=True)
async def test_a_row_without_a_known_result_keeps_the_rowless_booking(
    engine: _Engine,
) -> None:
    await _reduce(engine, None, 50.0)
    await engine.unpriced_close()
    await engine.check()
    assert engine.stored() == pytest.approx(STORED - 50.0)
