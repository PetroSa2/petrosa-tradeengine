"""tradeengine#915: an entry that owes protective legs survives a restart, a crash and a lost submit."""

import logging
import time
from unittest.mock import AsyncMock, Mock

import pytest

from contracts.order import OrderType, TradeOrder
from tradeengine import pending_entries as pe
from tradeengine.dispatcher import OCOManager

CID = "te915aaaaaaaaaaaaaaaaaaaaaaaaaaaaaa"
SL_ID = pe.leg_client_id(CID, "sl")
TP_ID = pe.leg_client_id(CID, "tp")


def _order(**over) -> TradeOrder:
    fields = {
        "symbol": "BTCUSDT",
        "type": OrderType.MARKET,
        "side": "buy",
        "amount": 0.002,
        "target_price": 50000.0,
        "stop_loss": 48000.0,
        "take_profit": 52000.0,
        "order_id": "entry-1",
        "position_id": "pos-1",
        "position_side": "LONG",
        "exchange": "binance",
        "simulate": False,
    }
    fields.update(over)
    return TradeOrder(**fields)


def _row(status="pending", version=1, **data) -> dict:
    base = {
        "order": _order(client_order_id=CID).model_dump(mode="json"),
        "symbol": "BTCUSDT",
        "registered_at": time.time() - 600,
        "entry_order_id": "77",
    }
    base.update(data)
    return {"client_order_id": CID, "status": status, "version": version, "data": base}


def _manager(algo=None, status=None):
    exchange = Mock()
    exchange.get_order_status = AsyncMock(
        return_value=status
        or {"status": "FILLED", "executed_qty": "0.002", "cummulative_quote_qty": "100"}
    )
    exchange.get_open_algo_orders = AsyncMock(
        return_value=algo if algo is not None else []
    )
    exchange.get_order_by_client_id = AsyncMock(return_value=None)
    exchange.cancel_order = AsyncMock(return_value={})
    dispatcher = Mock()
    dispatcher._place_risk_management_orders = AsyncMock(return_value=None)
    dispatcher.order_to_strategy_position = {}
    manager = OCOManager(
        exchange=exchange, logger=logging.getLogger("t915"), dispatcher=dispatcher
    )
    manager.start_monitoring = AsyncMock()
    return manager


def _legs(*ids):
    return [{"clientAlgoId": i} for i in ids]


async def _tick(manager):
    await manager._check_pending_entries()


@pytest.mark.asyncio
async def test_restart_then_fill_places_stored_stop_and_target(pending_entry_store):
    pending_entry_store.rows[CID] = _row()
    manager = _manager(algo=[])  # a fresh process: nothing in memory
    await _tick(manager)
    placed = manager.dispatcher._place_risk_management_orders
    placed.assert_awaited_once()
    order, result = placed.await_args.args
    assert (order.stop_loss, order.take_profit) == (48000.0, 52000.0)
    assert result["amount"] == pytest.approx(0.002)
    assert result["fill_price"] == pytest.approx(50000.0)
    assert pending_entry_store.rows[CID]["status"] == "done"
    assert manager.pending_entries == {}


@pytest.mark.asyncio
async def test_crash_after_legs_places_no_second_set(pending_entry_store):
    row = _row(
        status="placing",
        version=3,
        claimed_by="dead-pod",
        claim_expires_at=time.time() - 5,
        qty=0.002,
        avg_price=50000.0,
    )
    pending_entry_store.rows[CID] = row
    manager = _manager(algo=_legs(SL_ID, TP_ID))
    await _tick(manager)
    manager.dispatcher._place_risk_management_orders.assert_not_awaited()
    assert pending_entry_store.rows[CID]["status"] == "done"


@pytest.mark.asyncio
async def test_live_lease_of_another_dispatcher_is_left_alone(pending_entry_store):
    pending_entry_store.rows[CID] = _row(
        status="placing", claimed_by="other", claim_expires_at=time.time() + 100
    )
    manager = _manager()
    await _tick(manager)
    manager.dispatcher._place_risk_management_orders.assert_not_awaited()
    assert pending_entry_store.rows[CID]["status"] == "placing"
    assert manager.pending_entries == {}


@pytest.mark.asyncio
async def test_stale_lease_has_one_winner(pending_entry_store):
    pending_entry_store.rows[CID] = _row(
        status="placing",
        version=2,
        claimed_by="dead",
        claim_expires_at=time.time() - 1,
        qty=0.002,
        avg_price=50000.0,
    )
    a, b = _manager(), _manager()
    await pe.PendingEntryProcessor(a).refresh(force=True)
    await pe.PendingEntryProcessor(b).refresh(force=True)
    assert len(a.pending_entries) + len(b.pending_entries) == 1


@pytest.mark.asyncio
async def test_claim_race_second_dispatcher_does_not_place(pending_entry_store):
    pending_entry_store.rows[CID] = _row()
    a, b = _manager(), _manager()
    await pe.PendingEntryProcessor(a).refresh(force=True)
    await pe.PendingEntryProcessor(b).refresh(force=True)
    await _tick(a)
    await _tick(b)  # b still holds its in-memory copy, but the record is done
    placed = a.dispatcher._place_risk_management_orders.await_count
    placed += b.dispatcher._place_risk_management_orders.await_count
    assert placed == 1


@pytest.mark.asyncio
async def test_lost_submit_accepted_order_gets_legs(pending_entry_store):
    pending_entry_store.rows[CID] = _row(status="submitting", entry_order_id="")
    manager = _manager()
    manager.exchange.get_order_by_client_id = AsyncMock(
        return_value={
            "order_id": 91,
            "status": "FILLED",
            "executed_qty": "0.002",
            "cummulative_quote_qty": "100",
        }
    )
    await _tick(manager)
    manager.dispatcher._place_risk_management_orders.assert_awaited_once()
    assert pending_entry_store.rows[CID]["data"]["entry_order_id"] == "91"
    assert pending_entry_store.rows[CID]["status"] == "done"


@pytest.mark.asyncio
async def test_lost_submit_unknown_order_is_kept_until_grace_then_dropped(
    pending_entry_store,
):
    pending_entry_store.rows[CID] = _row(
        status="submitting", entry_order_id="", registered_at=time.time()
    )
    manager = _manager()
    await _tick(manager)
    assert pending_entry_store.rows[CID]["status"] == "submitting"
    pending_entry_store.rows[CID]["data"]["registered_at"] = time.time() - 3600
    manager.pending_entries.clear()
    manager.pending_refreshed_at = 0.0
    await _tick(manager)
    assert pending_entry_store.rows[CID]["status"] == "dropped"


@pytest.mark.asyncio
async def test_lookup_outage_never_drops_a_submitting_entry(pending_entry_store):
    pending_entry_store.rows[CID] = _row(
        status="submitting", entry_order_id="", registered_at=time.time() - 3600
    )
    manager = _manager()
    manager.exchange.get_order_by_client_id = AsyncMock(side_effect=OSError("down"))
    await _tick(manager)
    assert pending_entry_store.rows[CID]["status"] == "submitting"


@pytest.mark.asyncio
async def test_partial_fill_then_cancel_gets_legs_for_the_executed_quantity(
    pending_entry_store,
):
    pending_entry_store.rows[CID] = _row()
    manager = _manager(
        status={
            "status": "CANCELED",
            "executed_qty": "0.0005",
            "cummulative_quote_qty": "25",
        }
    )
    await _tick(manager)
    _, result = manager.dispatcher._place_risk_management_orders.await_args.args
    assert result["amount"] == pytest.approx(0.0005)
    assert pending_entry_store.rows[CID]["status"] == "done"


@pytest.mark.asyncio
async def test_cancelled_without_execution_is_dropped(pending_entry_store):
    pending_entry_store.rows[CID] = _row()
    manager = _manager(status={"status": "EXPIRED", "executed_qty": "0"})
    await _tick(manager)
    manager.dispatcher._place_risk_management_orders.assert_not_awaited()
    assert pending_entry_store.rows[CID]["status"] == "dropped"
    assert manager.pending_entries == {}


@pytest.mark.asyncio
async def test_timeout_cancels_then_waits_for_the_exchange_status(
    pending_entry_store, monkeypatch
):
    monkeypatch.setattr(pe, "ENTRY_TIMEOUT_SECONDS", 1.0)
    pending_entry_store.rows[CID] = _row()
    manager = _manager(status={"status": "NEW", "executed_qty": "0"})
    await _tick(manager)
    manager.exchange.cancel_order.assert_awaited_once_with("BTCUSDT", 77)
    assert pending_entry_store.rows[CID]["status"] == "pending"


@pytest.mark.asyncio
async def test_naked_after_minus_2021_is_handed_to_the_remediator(pending_entry_store):
    pending_entry_store.rows[CID] = _row()
    manager = _manager(algo=[])  # placement ran but no leg stands
    await _tick(manager)
    manager.dispatcher._place_risk_management_orders.assert_awaited_once()
    row = pending_entry_store.rows[CID]
    assert row["status"] == "done"
    assert row["data"]["legs"] == "handed_to_remediator"


@pytest.mark.asyncio
async def test_failed_placement_is_released_and_retried(pending_entry_store):
    pending_entry_store.rows[CID] = _row()
    manager = _manager()
    manager.dispatcher._place_risk_management_orders = AsyncMock(
        side_effect=RuntimeError("boom")
    )
    await _tick(manager)
    assert pending_entry_store.rows[CID]["status"] == "pending"
    assert CID in {i["client_order_id"] for i in manager.pending_entries.values()}


@pytest.mark.asyncio
async def test_store_down_while_claiming_still_places_legs(pending_entry_store):
    pending_entry_store.rows[CID] = _row()
    manager = _manager()
    await pe.PendingEntryProcessor(manager).refresh(force=True)
    pending_entry_store.down = True
    await _tick(manager)
    manager.dispatcher._place_risk_management_orders.assert_awaited_once()
    assert len(manager.pending_entries) == 1  # not forgotten until "done" is stored


@pytest.mark.asyncio
async def test_data_manager_down_means_do_not_submit(pending_entry_store):
    pending_entry_store.down = True
    order = _order()
    manager = _manager()
    assert await pe.persist_entry_intent(manager, order) is False
    assert order.client_order_id  # an id was assigned before the write


@pytest.mark.asyncio
async def test_intent_is_written_before_submit_with_stop_and_target(
    pending_entry_store,
):
    order = _order()
    manager = _manager()
    assert await pe.persist_entry_intent(manager, order) is True
    row = pending_entry_store.rows[order.client_order_id]
    assert row["status"] == "submitting"
    assert row["data"]["order"]["stop_loss"] == 48000.0
    await pe.mark_entry_submitted(order, {"order_id": 5, "status": "NEW"})
    assert row["status"] == "pending"
    assert row["data"]["entry_order_id"] == "5"
    await pe.mark_legs_done(order)
    assert row["status"] == "done"


@pytest.mark.asyncio
async def test_inline_entry_is_not_adopted_while_it_is_handled_here(
    pending_entry_store,
):
    order = _order()
    manager = _manager()
    await pe.persist_entry_intent(manager, order)
    await pe.mark_entry_submitted(order, {"order_id": 5, "status": "NEW"})
    await pe.PendingEntryProcessor(manager).refresh(force=True)
    assert manager.pending_entries == {}


@pytest.mark.asyncio
async def test_exit_orders_and_unprotected_entries_need_no_record(pending_entry_store):
    manager = _manager()
    assert await pe.persist_entry_intent(manager, _order(reduce_only=True)) is True
    assert (
        await pe.persist_entry_intent(manager, _order(stop_loss=None, take_profit=None))
        is True
    )
    assert pending_entry_store.rows == {}


@pytest.mark.asyncio
async def test_oco_legs_carry_stable_client_ids(pending_entry_store):
    manager = _manager()
    executed = []

    async def execute(order):
        executed.append(order.client_order_id)
        return {"order_id": f"id{len(executed)}", "status": "NEW"}

    manager.exchange.execute = execute
    await manager.place_oco_orders(
        position_id="pos-1",
        symbol="BTCUSDT",
        position_side="LONG",
        quantity=0.002,
        stop_loss_price=48000.0,
        take_profit_price=52000.0,
        entry_price=50000.0,
        entry_client_order_id=CID,
    )
    assert executed == [SL_ID, TP_ID]
    assert len(SL_ID) <= 36


def test_algo_leg_params_carry_the_client_algo_id():
    from tradeengine.exchange.binance import BinanceFuturesExchange

    params: dict = {}
    BinanceFuturesExchange._stamp_client_algo_id(params, _order(client_order_id=SL_ID))
    assert params == {"clientAlgoId": SL_ID}
    params = {}
    BinanceFuturesExchange._stamp_client_algo_id(params, _order())
    assert params == {}


# -- the dispatcher path: intent first, then submit -----------------------------------------------------------
from unittest.mock import MagicMock, patch  # noqa: E402

from tradeengine.dispatcher import Dispatcher  # noqa: E402


async def _run_entry(order, execute_order, place_legs=None):
    dispatcher = Dispatcher(exchange=AsyncMock())
    dispatcher.logger = MagicMock()
    dispatcher._place_risk_management_orders = place_legs or AsyncMock()
    dispatcher.close_position_with_cleanup = AsyncMock(
        return_value={"status": "success", "position_closed": True}
    )
    with (
        patch.object(
            dispatcher.position_manager,
            "check_position_limits",
            AsyncMock(return_value=True),
        ),
        patch.object(
            dispatcher.position_manager,
            "check_daily_loss_limits",
            AsyncMock(return_value=True),
        ),
        patch.object(dispatcher, "execute_order", execute_order),
        patch.object(dispatcher.position_manager, "update_position", AsyncMock()),
        patch.object(
            dispatcher.position_manager, "create_position_record", AsyncMock()
        ),
        patch.object(dispatcher, "order_to_signal", {order.order_id: Mock()}),
        patch(
            "tradeengine.dispatcher.strategy_position_manager",
            MagicMock(get_all_open_strategy_positions=MagicMock(return_value=[])),
        ),
    ):
        return await dispatcher._execute_order_with_consensus(order)


def _live_order() -> TradeOrder:
    return _order(target_price=100.0, amount=1.5)


@pytest.mark.asyncio
async def test_entry_is_not_sent_when_the_intent_cannot_be_stored(pending_entry_store):
    pending_entry_store.down = True
    send = AsyncMock(return_value={"status": "filled", "order_id": "1"})
    result = await _run_entry(_live_order(), send)
    assert result["reason"] == "pending_entry_store_unavailable"
    send.assert_not_awaited()


@pytest.mark.asyncio
async def test_entry_is_stored_before_it_is_sent_and_closed_after_the_legs(
    pending_entry_store,
):
    order = _live_order()
    seen = {}

    async def send(sent):
        seen["row"] = dict(pending_entry_store.rows[sent.client_order_id])
        return {"status": "filled", "order_id": "42", "amount": 1.5}

    await _run_entry(order, send)
    assert seen["row"]["status"] == "submitting"
    assert seen["row"]["data"]["order"]["take_profit"] == 52000.0
    final = pending_entry_store.rows[order.client_order_id]
    assert final["status"] == "done"
    assert final["data"]["entry_order_id"] == "42"


@pytest.mark.asyncio
async def test_failed_legs_roll_back_and_drop_the_record(pending_entry_store):
    order = _live_order()
    send = AsyncMock(return_value={"status": "filled", "order_id": "42", "amount": 1.5})
    await _run_entry(order, send, place_legs=AsyncMock(side_effect=RuntimeError("oco")))
    assert pending_entry_store.rows[order.client_order_id]["status"] == "dropped"


@pytest.mark.asyncio
async def test_lost_submit_leaves_the_record_submitting(pending_entry_store):
    order = _live_order()
    send = AsyncMock(side_effect=TimeoutError("lost"))
    await _run_entry(
        order, send
    )  # the dispatcher turns the failure into an error result
    assert pending_entry_store.rows[order.client_order_id]["status"] == "submitting"
