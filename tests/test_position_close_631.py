from datetime import datetime
from unittest.mock import AsyncMock, patch

import pytest

from shared.constants import UTC
from tradeengine.position_manager import PositionManager


def _manager(quantity: float = 2.0, side: str = "LONG") -> PositionManager:
    manager = PositionManager()
    manager.position_records = {
        "P": {
            "position_id": "P",
            "symbol": "BTCUSDT",
            "position_side": side,
            "entry_price": 100.0,
            "entry_quantity": quantity,
            "quantity": quantity,
            "entry_time": datetime(2026, 1, 1, tzinfo=UTC),
            "commission_total": 0.0,
            "exchange": "binance",
            "strategy_id": "test",
            "client_order_id": "cio-position",
            "entry_order_id": "entry-1",
            "status": "open",
        }
    }
    # A loaded baseline: the ledger is seeded before any fill is booked.
    manager._seed_ledger(datetime.now(UTC).date().isoformat(), 0)
    return manager


@pytest.mark.asyncio
async def test_full_close_records_real_pnl_and_columns():
    manager = _manager()
    with (
        patch(
            "shared.mysql_client.position_client.update_position",
            new_callable=AsyncMock,
        ) as update,
        patch(
            "tradeengine.position_manager.trading_store.update_daily_pnl",
            new_callable=AsyncMock,
        ),
    ):
        await manager.record_position_close(
            "P", 110.0, 2.0, "exit-1", datetime.now(UTC), "take_profit"
        )

    body = update.await_args.args[1]
    assert body["status"] == "closed"
    assert body["exit_price"] == 110.0
    assert body["pnl"] == pytest.approx(20.0)
    assert body["pnl_after_fees"] == pytest.approx(20.0)
    assert "closed_at" not in body
    assert "final_realized_pnl" not in body
    assert manager.daily_pnl == pytest.approx(20.0)


@pytest.mark.asyncio
async def test_short_loss_and_partial_close():
    manager = _manager(side="SHORT")
    with (
        patch(
            "shared.mysql_client.position_client.update_position",
            new_callable=AsyncMock,
        ) as update,
        patch(
            "tradeengine.position_manager.trading_store.update_daily_pnl",
            new_callable=AsyncMock,
        ),
    ):
        await manager.record_position_close(
            "P", 110.0, 1.0, "exit-2", datetime.now(UTC), "stop_loss"
        )

    body = update.await_args.args[1]
    assert body["status"] == "open"
    assert body["quantity"] == pytest.approx(1.0)
    assert body["pnl"] == pytest.approx(-10.0)
    assert manager.daily_pnl == pytest.approx(-10.0)


@pytest.mark.asyncio
async def test_duplicate_exit_order_is_a_no_op():
    manager = _manager()
    with (
        patch(
            "shared.mysql_client.position_client.update_position",
            new_callable=AsyncMock,
        ) as update,
        patch(
            "tradeengine.position_manager.trading_store.update_daily_pnl",
            new_callable=AsyncMock,
        ),
    ):
        await manager.record_position_close(
            "P", 110.0, 2.0, "exit-3", datetime.now(UTC), "take_profit"
        )
        await manager.record_position_close(
            "P", 110.0, 2.0, "exit-3", datetime.now(UTC), "take_profit"
        )

    assert update.await_count == 1
    assert manager.daily_pnl == pytest.approx(20.0)


@pytest.mark.asyncio
async def test_distinct_trade_ids_allow_partial_fills_and_preserve_fee_status():
    manager = _manager()
    with patch(
        "shared.mysql_client.position_client.update_position",
        new_callable=AsyncMock,
    ) as update:
        await manager.record_position_close(
            "P",
            110.0,
            1.0,
            "exit-4",
            datetime.now(UTC),
            "take_profit",
            commission=-0.5,
            trade_id="trade-1",
            fee_asset="USDT",
        )
        await manager.record_position_close(
            "P",
            111.0,
            1.0,
            "exit-4",
            datetime.now(UTC),
            "take_profit",
            commission=None,
            trade_id="trade-2",
            fee_asset="USDT",
        )

    assert update.await_count == 2
    body = update.await_args.args[1]
    assert body["fee_status"] == "unknown"
    assert body["pnl_unknown"] is False
    assert body["closed_by_strategy_id"] == "test"
    assert manager.daily_pnl == pytest.approx(20.5)


@pytest.mark.asyncio
async def test_missing_exit_price_is_flagged_not_zero_pnl():
    manager = _manager()
    with patch(
        "shared.mysql_client.position_client.update_position",
        new_callable=AsyncMock,
    ) as update:
        await manager.record_position_close(
            "P",
            None,
            2.0,
            "exit-5",
            datetime.now(UTC),
            "manual",
            commission=0.0,
            trade_id="trade-5",
        )

    body = update.await_args.args[1]
    assert body["pnl"] is None
    assert body["pnl_unknown"] is True
    assert body["close_reason"] == "manual"


@pytest.mark.asyncio
async def test_unknown_close_publishes_position_closed_without_pnl():
    manager = _manager()
    with (
        patch(
            "shared.mysql_client.position_client.update_position",
            new_callable=AsyncMock,
        ),
        patch(
            "tradeengine.position_manager.execution_event_publisher.publish",
            new_callable=AsyncMock,
        ) as publish,
    ):
        await manager.record_position_close(
            "P",
            None,
            1.0,
            "reconcile-1",
            datetime.now(UTC),
            "reconciled_to_exchange",
            pnl_unknown=True,
        )

    event = publish.await_args.kwargs
    assert event["event_type"] == "position_closed"
    assert event["client_order_id"] == "cio-position"
    assert event["extra"]["pnl_basis"] == "unknown"
    assert event["extra"]["pnl"] is None


@pytest.mark.asyncio
@pytest.mark.parametrize(("status_code", "queued"), [(404, 0), (500, 1), (None, 1)])
async def test_close_patch_404_is_terminal_others_retry(status_code, queued):
    from shared.retry import PersistResult

    manager = _manager()
    failure = PersistResult(ok=False, error="x", status_code=status_code)
    with (
        patch(
            "shared.mysql_client.position_client.update_position",
            new_callable=AsyncMock,
            return_value=failure,
        ),
        patch(
            "tradeengine.position_manager.trading_store.update_daily_pnl",
            new_callable=AsyncMock,
        ),
        patch.object(manager, "_queue_close_retry") as queue,
    ):
        await manager.record_position_close(
            "P", 110.0, 2.0, "exit-404", datetime.now(UTC), "take_profit"
        )

    assert queue.call_count == queued


@pytest.mark.asyncio
async def test_risk_order_patch_404_logs_warning(caplog):
    from shared.retry import PersistResult

    manager = _manager()
    with patch(
        "shared.mysql_client.position_client.update_position_risk_orders",
        new_callable=AsyncMock,
        return_value=PersistResult(ok=False, status_code=404),
    ):
        await manager.update_position_risk_orders("P", stop_loss_order_id="sl")

    assert any(
        r.levelname == "WARNING" and "404" in r.getMessage() for r in caplog.records
    )


@pytest.mark.asyncio
async def test_close_404_still_queues_when_create_is_pending():
    from shared.retry import PersistResult
    from tradeengine.services.persist_retry_queue import (
        PendingWrite,
        PersistRetryQueue,
    )

    manager = _manager()
    queue = PersistRetryQueue()
    landed: list[dict] = []

    async def upsert(**data):
        landed.append(("upsert", data))
        return PersistResult(ok=True)

    async def update(**data):
        landed.append(("update", data))
        return PersistResult(ok=True)

    queue.register("upsert_position", upsert)
    queue.register("update_position", update)
    queue.enqueue(
        PendingWrite(
            operation="upsert_position",
            data={"position_id": "P"},
            symbol="BTCUSDT",
            position_id="P",
        )
    )
    failure = PersistResult(ok=False, error="x", status_code=404)
    with (
        patch("tradeengine.position_manager.persist_retry_queue", queue),
        patch(
            "shared.mysql_client.position_client.update_position",
            new_callable=AsyncMock,
            return_value=failure,
        ),
        patch(
            "tradeengine.position_manager.trading_store.update_daily_pnl",
            new_callable=AsyncMock,
        ),
    ):
        await manager.record_position_close(
            "P", 110.0, 2.0, "exit-p", datetime.now(UTC), "take_profit"
        )

    assert queue.has_pending("P")
    assert not queue.has_pending("other")
    first = queue._queue.get_nowait()
    second = queue._queue.get_nowait()
    assert (first.operation, second.operation) == ("upsert_position", "update_position")


@pytest.mark.asyncio
async def test_risk_order_404_queues_behind_pending_create():
    from shared.retry import PersistResult
    from tradeengine.services.persist_retry_queue import (
        PendingWrite,
        PersistRetryQueue,
    )

    manager = _manager()
    queue = PersistRetryQueue()
    queue.enqueue(
        PendingWrite(
            operation="upsert_position",
            data={"position_id": "P"},
            symbol="BTCUSDT",
            position_id="P",
        )
    )
    with (
        patch("tradeengine.position_manager.persist_retry_queue", queue),
        patch(
            "shared.mysql_client.position_client.update_position_risk_orders",
            new_callable=AsyncMock,
            return_value=PersistResult(ok=False, status_code=404),
        ),
    ):
        await manager.update_position_risk_orders(
            "P", stop_loss_order_id="sl", take_profit_order_id="tp"
        )
        # nothing pending: dropped, not queued
        await manager.update_position_risk_orders("Q", stop_loss_order_id="x")

    first = queue._queue.get_nowait()
    second = queue._queue.get_nowait()
    assert queue._queue.empty()
    assert (first.operation, second.operation) == ("upsert_position", "update_position")
    assert second.data["stop_loss_order_id"] == "sl"
    assert second.data["take_profit_order_id"] == "tp"
    assert second.data["_retry_position_id"] == "P"
