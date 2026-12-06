"""#867: per-position budget, non-blocking scheduling and sync metrics."""

import asyncio
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from shared.retry import PersistResult
from tradeengine import position_manager as pm_module
from tradeengine.position_manager import PositionManager


def _manager(n=3, budget=0.05):
    pm = PositionManager(exchange=MagicMock())
    pm.settings.te_position_sync_budget_s = budget
    pm.position_records = {
        f"p{i}": {"position_id": f"p{i}", "quantity": 1.0} for i in range(n)
    }
    return pm


def _store(slow_id, updated):
    async def get_position(position_id):
        if position_id == slow_id:
            await asyncio.sleep(1)
        return {"status": "open"}

    async def update_position(position_id, fields):
        updated.append(position_id)
        return PersistResult(ok=True, operation="update_position")

    return get_position, update_position


def _patches(get_position, update_position):
    return (
        patch.object(pm_module.position_client, "_legacy_override", return_value=None),
        patch.object(pm_module.position_client, "get_position", get_position),
        patch.object(pm_module.position_client, "update_position", update_position),
        patch.object(
            pm_module.position_client,
            "update_daily_pnl",
            AsyncMock(return_value=PersistResult(ok=True, operation="x")),
        ),
    )


@pytest.mark.asyncio
async def test_slow_position_does_not_starve_others():
    pm = _manager()
    updated: list[str] = []
    p = _patches(*_store("p0", updated))
    with (
        p[0],
        p[1],
        p[2],
        p[3],
        patch.object(pm_module.otel_position_sync_total, "add") as total,
        patch.object(pm_module.otel_position_sync_duration_seconds, "record") as dur,
        patch.object(pm_module.otel_position_sync_records, "record") as recs,
    ):
        await pm._sync_positions_to_store()
    assert sorted(updated) == ["p1", "p2"]
    assert total.call_args.args[1]["outcome"] == "timeout"
    assert dur.call_args.args[0] >= 0.05
    assert recs.call_args.args[0] == 3


@pytest.mark.asyncio
async def test_success_outcome_counted():
    pm = _manager(budget=1.0)
    updated: list[str] = []
    p = _patches(*_store(None, updated))
    with (
        p[0],
        p[1],
        p[2],
        p[3],
        patch.object(pm_module.otel_position_sync_total, "add") as total,
    ):
        await pm._sync_positions_to_store()
    assert sorted(updated) == ["p0", "p1", "p2"]
    assert total.call_args.args[1]["outcome"] == "success"


@pytest.mark.asyncio
async def test_error_outcome_counted():
    pm = _manager(n=1, budget=1.0)

    async def boom(position_id):
        raise RuntimeError("down")

    p = _patches(boom, AsyncMock())
    with (
        p[0],
        p[1],
        p[2],
        p[3],
        patch.object(pm_module.otel_position_sync_total, "add") as total,
    ):
        await pm._sync_positions_to_store()
    assert total.call_args.args[1]["outcome"] == "error"


@pytest.mark.asyncio
async def test_schedule_does_not_block_and_coalesces():
    pm = _manager()
    gate = asyncio.Event()
    calls = 0

    async def slow_sync():
        nonlocal calls
        calls += 1
        await gate.wait()

    pm._sync_positions_to_store = slow_sync
    loop = asyncio.get_running_loop()
    t0 = loop.time()
    pm._schedule_store_sync()
    await asyncio.sleep(0)  # first sync starts and blocks on the gate
    pm._schedule_store_sync()
    pm._schedule_store_sync()
    assert loop.time() - t0 < 0.05  # returns without awaiting the slow sync
    assert calls == 1
    gate.set()
    await pm._store_sync_task
    assert calls == 2  # one follow-up pass for the coalesced requests


def test_sync_instruments_registered():
    from opentelemetry.metrics import Counter, Histogram

    from tradeengine import metrics

    assert isinstance(metrics.otel_position_sync_total, Counter)
    assert isinstance(metrics.otel_position_sync_duration_seconds, Histogram)
    assert isinstance(metrics.otel_position_sync_records, Histogram)


@pytest.mark.asyncio
async def test_failed_persist_counted_as_error_and_logged(caplog):
    pm = _manager(n=1, budget=1.0)

    async def get_position(position_id):
        return {"status": "open"}

    update = AsyncMock(
        return_value=PersistResult(ok=False, error="mongo down", operation="u")
    )
    p = _patches(get_position, update)
    with (
        p[0],
        p[1],
        p[2],
        p[3],
        patch.object(pm_module.otel_position_sync_total, "add") as total,
        caplog.at_level("WARNING"),
    ):
        await pm._sync_positions_to_store()
    assert total.call_args.args[1]["outcome"] == "error"
    assert "p0" in caplog.text
    assert "mongo down" in caplog.text


@pytest.mark.asyncio
async def test_concurrency_bound_is_enforced():
    pm = _manager(n=6, budget=1.0)
    pm.settings.te_position_sync_concurrency = 2
    running = peak = 0

    async def get_position(position_id):
        nonlocal running, peak
        running += 1
        peak = max(peak, running)
        await asyncio.sleep(0.01)
        running -= 1
        return {"status": "open"}

    p = _patches(get_position, AsyncMock())
    with p[0], p[1], p[2], p[3]:
        await pm._sync_positions_to_store()
    assert peak == 2


@pytest.mark.asyncio
async def test_update_position_returns_before_slow_sync_finishes():
    """#867 criterion 2 at the caller: update_position must schedule the sync."""
    from contracts.order import OrderSide, OrderType, TradeOrder

    pm = _manager()
    gate = asyncio.Event()
    started = asyncio.Event()
    finished = []

    async def slow_sync():
        started.set()
        await gate.wait()
        finished.append(True)

    pm._sync_positions_to_store = slow_sync
    order = TradeOrder(
        order_id="o1",
        symbol="BTCUSDT",
        side=OrderSide.BUY,
        type=OrderType.MARKET,
        amount=0.01,
        target_price=50000.0,
        position_id="pos1",
        position_side="LONG",
        exchange="binance",
    )
    result = {"status": "filled", "amount": 0.01, "fill_price": 50000.0}
    # An inline await would hang on the gate and hit this timeout.
    await asyncio.wait_for(pm.update_position(order, result), timeout=1.0)
    assert finished == []  # sync still running in the background
    assert pm._store_sync_task is not None and not pm._store_sync_task.done()
    await asyncio.wait_for(started.wait(), timeout=1.0)
    gate.set()
    await asyncio.wait_for(pm._store_sync_task, timeout=1.0)
    assert finished == [True]  # sync ran to completion
    assert pm._store_sync_task.done()


@pytest.mark.asyncio
async def test_unchanged_records_are_not_resent_until_refresh_age():
    pm = _manager(n=3, budget=1.0)
    pm.settings.te_position_sync_refresh_s = 300.0
    updated = []
    get_position, update_position = _store(None, updated)
    p = _patches(get_position, update_position)
    with p[0], p[1], p[2], p[3]:
        await pm._sync_positions_to_store()
        assert sorted(updated) == ["p0", "p1", "p2"]
        updated.clear()
        await pm._sync_positions_to_store()
        assert updated == []
        pm.position_records["p1"]["quantity"] = 2.0
        await pm._sync_positions_to_store()
        assert updated == ["p1"]
        updated.clear()
        pm.settings.te_position_sync_refresh_s = 0.0
        await pm._sync_positions_to_store()
        assert sorted(updated) == ["p0", "p1", "p2"]


@pytest.mark.asyncio
async def test_timed_out_record_is_retried_next_pass():
    pm = _manager(n=2, budget=0.05)
    updated = []
    attempts = []
    get_position, update_position = _store("p0", updated)

    second_pass = False

    async def counting_get(position_id):
        attempts.append(position_id)
        if position_id == "p0" and second_pass:
            return {"status": "open"}
        return await get_position(position_id)

    p = _patches(counting_get, update_position)
    with p[0], p[1], p[2], p[3]:
        await pm._sync_positions_to_store()
        assert updated == ["p1"]
        assert "p0" not in pm._synced_fingerprints
        attempts.clear()
        second_pass = True
        await pm._sync_positions_to_store()
        assert attempts == ["p0"]
        assert updated == ["p1", "p0"]
        attempts.clear()
        await pm._sync_positions_to_store()
        assert attempts == []


@pytest.mark.asyncio
async def test_entry_price_only_change_is_resent():
    pm = PositionManager(exchange=MagicMock())
    pm.position_records = {
        "p0": {"position_id": "p0", "quantity": 1.0, "entry_price": 10.0}
    }
    updated = []
    get_position, update_position = _store(None, updated)
    p = _patches(get_position, update_position)
    with p[0], p[1], p[2], p[3]:
        await pm._sync_positions_to_store()
        pm.position_records["p0"]["entry_price"] = 11.0
        await pm._sync_positions_to_store()
    assert updated == ["p0", "p0"]


@pytest.mark.asyncio
async def test_close_clears_synced_fingerprints():
    pm = _manager(n=2, budget=1.0)
    updated = []
    get_position, update_position = _store(None, updated)
    p = _patches(get_position, update_position)
    with (
        p[0],
        p[1],
        p[2],
        p[3],
        patch.object(pm_module.position_client, "disconnect", AsyncMock()),
    ):
        await pm.close()
    assert pm._synced_fingerprints == {}
    assert sorted(updated) == ["p0", "p1"]
