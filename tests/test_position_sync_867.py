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


class _Clock:
    """Deterministic clock for the refresh schedule."""

    def __init__(self, pm):
        self.t = 1000.0
        pm._now = lambda: self.t


def _store(slow_id, updated):
    # The sync no longer reads before it writes: any GET fails the test.
    get_position = AsyncMock(side_effect=AssertionError("GET must not be called"))

    async def update_position(position_id, fields):
        if position_id == slow_id:
            await asyncio.sleep(1)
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

    async def boom(position_id, fields):
        raise RuntimeError("down")

    p = _patches(AsyncMock(), boom)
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

    update = AsyncMock(
        return_value=PersistResult(ok=False, error="mongo down", operation="u")
    )
    p = _patches(AsyncMock(), update)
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

    async def update_position(position_id, fields):
        nonlocal running, peak
        running += 1
        peak = max(peak, running)
        await asyncio.sleep(0.01)
        running -= 1
        return PersistResult(ok=True, operation="update_position")

    p = _patches(AsyncMock(), update_position)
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
    clock = _Clock(pm)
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
        clock.t += 301.0
        await pm._sync_positions_to_store()
        assert sorted(updated) == ["p0", "p1", "p2"]


@pytest.mark.asyncio
async def test_timed_out_record_is_retried_next_pass():
    pm = _manager(n=2, budget=0.05)
    updated = []
    attempts = []
    second_pass = False

    async def update_position(position_id, fields):
        attempts.append(position_id)
        if position_id == "p0" and not second_pass:
            await asyncio.sleep(1)
        updated.append(position_id)
        return PersistResult(ok=True, operation="update_position")

    p = _patches(AsyncMock(), update_position)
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


def _plain_manager(n):
    pm = PositionManager(exchange=MagicMock())
    pm.settings.te_position_sync_budget_s = 1.0
    pm.position_records = {
        f"p{i}": {"position_id": f"p{i}", "quantity": 1.0, "entry_price": 1.0}
        for i in range(n)
    }
    return pm


async def _run_pass(pm, updated, get_position=None, update_position=None):
    default_get, default_update = _store(None, updated)
    p = _patches(get_position or default_get, update_position or default_update)
    before = len(updated)
    with p[0], p[1], p[2], p[3]:
        await pm._sync_positions_to_store()
    return updated[before:]


@pytest.mark.asyncio
async def test_refresh_is_spread_not_a_herd():
    pm = _plain_manager(48)
    clock = _Clock(pm)
    updated = []
    assert len(await _run_pass(pm, updated)) == 48
    clock.t += 301.0
    per_pass = []
    for _ in range(10):
        per_pass.append(len(await _run_pass(pm, updated)))
        clock.t += 1.0
    cap = pm.settings.te_position_sync_refresh_max_per_pass
    assert max(per_pass) <= cap
    assert sum(per_pass) == 48
    assert per_pass[0] > 0


@pytest.mark.asyncio
async def test_refresh_offsets_differ_per_record():
    pm = _plain_manager(48)
    clock = _Clock(pm)
    await _run_pass(pm, [])
    due = {v[1] for v in pm._synced_fingerprints.values()}
    refresh = pm.settings.te_position_sync_refresh_s
    assert len(due) > 20
    assert all(clock.t + 0.5 * refresh <= d <= clock.t + refresh for d in due)


@pytest.mark.asyncio
async def test_changed_unrealized_pnl_is_resent():
    pm = _plain_manager(1)
    updated = []
    await _run_pass(pm, updated)
    pm.position_records["p0"]["unrealized_pnl"] = 5.0
    assert await _run_pass(pm, updated) == ["p0"]


@pytest.mark.asyncio
async def test_changed_last_update_and_entry_time_fallback_are_resent():
    pm = _plain_manager(1)
    updated = []
    pm.position_records["p0"]["entry_time"] = "t1"
    await _run_pass(pm, updated)
    pm.position_records["p0"]["entry_time"] = "t2"
    assert await _run_pass(pm, updated) == ["p0"]
    pm.position_records["p0"]["last_update"] = "u1"
    assert await _run_pass(pm, updated) == ["p0"]
    pm.position_records["p0"]["last_update"] = "u2"
    assert await _run_pass(pm, updated) == ["p0"]
    assert await _run_pass(pm, updated) == []


@pytest.mark.asyncio
async def test_failed_patch_is_not_cached_and_is_retried():
    pm = _plain_manager(1)
    attempts = []
    ok = False

    async def update_position(position_id, fields):
        attempts.append(position_id)
        return PersistResult(ok=ok, operation="update_position", error="boom")

    get_position, _ = _store(None, [])
    await _run_pass(pm, [], get_position, update_position)
    assert attempts == ["p0"]
    assert pm._synced_fingerprints == {}
    ok = True
    await _run_pass(pm, [], get_position, update_position)
    assert attempts == ["p0", "p0"]
    await _run_pass(pm, [], get_position, update_position)
    assert attempts == ["p0", "p0"]


@pytest.mark.asyncio
async def test_record_changed_during_call_is_resent_next_pass():
    pm = _plain_manager(1)
    updated = []

    async def update_position(position_id, fields):
        pm.position_records["p0"]["quantity"] = 9.0
        updated.append(position_id)
        return PersistResult(ok=True, operation="update_position")

    await _run_pass(pm, updated, None, update_position)
    assert updated == ["p0"]
    assert await _run_pass(pm, updated) == ["p0"]
    assert await _run_pass(pm, updated) == []


@pytest.mark.asyncio
async def test_closed_ids_are_pruned_from_cache():
    pm = _plain_manager(3)
    updated = []
    await _run_pass(pm, updated)
    assert set(pm._synced_fingerprints) == {"p0", "p1", "p2"}
    del pm.position_records["p1"]
    await _run_pass(pm, updated)
    assert set(pm._synced_fingerprints) == {"p0", "p2"}


@pytest.mark.asyncio
async def test_records_metric_reports_all_open_records():
    pm = _plain_manager(4)
    updated = []
    await _run_pass(pm, updated)
    with patch.object(pm_module.otel_position_sync_records, "record") as recs:
        assert await _run_pass(pm, updated) == []
    assert recs.call_args.args[0] == 4


def test_duration_histogram_has_second_scale_buckets(monkeypatch):
    """A 1.5 s sync lands in the (1, 2] bucket, not the default 0-5 s one."""
    from opentelemetry.sdk.metrics import MeterProvider
    from opentelemetry.sdk.metrics.export import InMemoryMetricReader

    from tradeengine import metrics

    monkeypatch.setenv("OTEL_SDK_DISABLED", "false")  # conftest disables the SDK
    reader = InMemoryMetricReader()
    provider = MeterProvider(metric_readers=[reader])
    meter = provider.get_meter("t")
    # The module instrument is a proxy bound to the real meter once one is set.
    proxy = metrics.otel_position_sync_duration_seconds
    real = meter.create_histogram(
        proxy._name,
        unit=proxy._unit,
        explicit_bucket_boundaries_advisory=proxy._explicit_bucket_boundaries_advisory,
    )
    real.record(1.5)
    point = (
        reader.get_metrics_data()
        .resource_metrics[0]
        .scope_metrics[0]
        .metrics[0]
        .data.data_points[0]
    )
    assert list(point.explicit_bounds) == metrics.BUCKETS_S
    assert point.bucket_counts[metrics.BUCKETS_S.index(2)] == 1  # the (1, 2] bucket
    assert sum(point.bucket_counts) == 1


@pytest.mark.asyncio
async def test_record_outcomes_counted_once_per_record():
    pm = _manager(n=3, budget=0.05)
    updated: list[str] = []
    p = _patches(*_store("p0", updated))
    with (
        p[0],
        p[1],
        p[2],
        p[3],
        patch.object(
            pm_module.otel_position_sync_record_outcomes_total, "add"
        ) as outcomes,
    ):
        await pm._sync_positions_to_store()
    seen = sorted(c.args[1]["outcome"] for c in outcomes.call_args_list)
    assert seen == ["synced", "synced", "timed_out"]
    assert all(c.args[0] == 1 for c in outcomes.call_args_list)


@pytest.mark.asyncio
async def test_record_outcome_error_counted():
    pm = _manager(n=1, budget=1.0)

    async def boom(position_id, fields):
        raise RuntimeError("down")

    p = _patches(AsyncMock(), boom)
    with (
        p[0],
        p[1],
        p[2],
        p[3],
        patch.object(
            pm_module.otel_position_sync_record_outcomes_total, "add"
        ) as outcomes,
    ):
        await pm._sync_positions_to_store()
    assert [c.args[1]["outcome"] for c in outcomes.call_args_list] == ["error"]


def _failing_update(status_code, queued=False):
    return AsyncMock(
        return_value=PersistResult(
            ok=False,
            operation="update_position",
            error="x",
            status_code=status_code,
            extra={"queued": True} if queued else {},
        )
    )


@pytest.mark.asyncio
async def test_sync_never_calls_get():
    pm = _plain_manager(2)
    get_position = AsyncMock()
    p = _patches(get_position, _store(None, [])[1])
    with p[0], p[1], p[2], p[3]:
        await pm._sync_positions_to_store()
    get_position.assert_not_called()


@pytest.mark.asyncio
async def test_404_pops_the_record():
    pm = _plain_manager(1)
    p = _patches(AsyncMock(), _failing_update(404))
    with (
        p[0],
        p[1],
        p[2],
        p[3],
        patch.object(pm_module.persist_retry_queue, "has_queued", return_value=False),
    ):
        assert await pm._sync_one_record_calls(pm.position_records["p0"]) == "success"
    assert "p0" not in pm.position_records


@pytest.mark.asyncio
async def test_404_with_queued_create_keeps_record_and_is_retried():
    pm = _plain_manager(1)
    p = _patches(AsyncMock(), _failing_update(404))
    with (
        p[0],
        p[1],
        p[2],
        p[3],
        patch.object(pm_module.persist_retry_queue, "has_queued", return_value=True),
    ):
        await pm._sync_positions_to_store()
    assert "p0" in pm.position_records
    assert pm._synced_fingerprints == {}


@pytest.mark.asyncio
async def test_409_returns_error_and_keeps_record():
    pm = _plain_manager(1)
    p = _patches(AsyncMock(), _failing_update(409))
    with p[0], p[1], p[2], p[3]:
        assert await pm._sync_one_record_calls(pm.position_records["p0"]) == "error"
    assert "p0" in pm.position_records


@pytest.mark.asyncio
async def test_diverted_queued_write_counts_as_success():
    pm = _plain_manager(1)
    p = _patches(AsyncMock(), _failing_update(None, queued=True))
    with p[0], p[1], p[2], p[3]:
        assert await pm._sync_one_record_calls(pm.position_records["p0"]) == "success"


@pytest.mark.asyncio
async def test_partially_closed_record_is_patched():
    pm = _plain_manager(1)
    pm.position_records["p0"]["status"] = "partially_closed"
    updated = []
    assert await _run_pass(pm, updated) == ["p0"]


def test_default_sync_budget_covers_measured_patch_tail_971():
    """data-manager PATCH took up to 3 s (#971); the default budget must cover it."""
    from shared.config import Settings

    assert Settings().te_position_sync_budget_s >= 3.0
