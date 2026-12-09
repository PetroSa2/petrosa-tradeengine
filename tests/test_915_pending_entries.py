"""tradeengine#915: an entry that owes protective legs survives a restart, a crash and a lost submit."""

import logging
import time
from typing import Any
from unittest.mock import AsyncMock, Mock

import pytest

from contracts.order import OrderType, TradeOrder
from tradeengine import pending_entries as pe
from tradeengine.dispatcher import OCOManager

CID = "te915aaaaaaaaaaaaaaaaaaaaaaaaaaaaaa"
SL_ID = pe.leg_client_id(CID, "sl")
TP_ID = pe.leg_client_id(CID, "tp")


def _order(**over) -> TradeOrder:
    fields: dict[str, Any] = {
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


LONG_POSITION = [{"symbol": "BTCUSDT", "positionSide": "LONG", "positionAmt": "0.002"}]


def _manager(algo=None, status=None, positions=None, place=True):
    """``place``: the (mocked) placement leaves a stop and a target standing, as the real one does."""
    algo_orders = list(algo or [])
    exchange = Mock()
    exchange.get_order_status = AsyncMock(
        return_value=status
        or {"status": "FILLED", "executed_qty": "0.002", "cummulative_quote_qty": "100"}
    )
    exchange.get_open_algo_orders = AsyncMock(
        side_effect=lambda *a, **k: list(algo_orders)
    )
    exchange.get_position_info = AsyncMock(
        return_value=LONG_POSITION if positions is None else positions
    )
    exchange.get_order_by_client_id = AsyncMock(return_value=None)
    exchange.cancel_order = AsyncMock(return_value={})

    async def placement(order, result):
        if place:
            algo_orders.extend(_legs(SL_ID, TP_ID))

    dispatcher = Mock()
    dispatcher._place_risk_management_orders = AsyncMock(side_effect=placement)
    dispatcher.order_to_strategy_position = {}
    manager = OCOManager(
        exchange=exchange, logger=logging.getLogger("t915"), dispatcher=dispatcher
    )
    manager.start_monitoring = AsyncMock()
    manager.algo_orders = algo_orders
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
    manager = _manager(positions=[])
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


PROTECTIVE_PAIR = [
    {"positionSide": "LONG", "type": "STOP_MARKET"},
    {"positionSide": "LONG", "type": "TAKE_PROFIT_MARKET"},
]


@pytest.mark.asyncio
async def test_no_leg_after_placement_stays_open_alerts_and_closes_only_on_exchange_proof(
    pending_entry_store, caplog
):
    pending_entry_store.rows[CID] = _row()
    manager = _manager(
        place=False
    )  # placement returned (for example -2021) with no leg standing
    with caplog.at_level(logging.ERROR, logger="t915"):
        await _tick(manager)
    row = pending_entry_store.rows[CID]
    assert row["status"] == "needs_protection"
    assert row["data"]["reason"] == "legs_missing_after_placement"
    assert "[CRITICAL]" in caplog.text
    assert manager.pending_entries  # still tracked
    # still unprotected on a later tick: stays open
    manager.pending_entries[next(iter(manager.pending_entries))]["last_alert"] = 0.0
    await _tick(manager)
    assert pending_entry_store.rows[CID]["status"] == "needs_protection"
    # the remediator re-arms: the exchange now shows a protective pair
    manager.algo_orders.extend(PROTECTIVE_PAIR)
    await _tick(manager)
    assert pending_entry_store.rows[CID]["status"] == "done"
    assert pending_entry_store.rows[CID]["data"]["legs"] == "confirmed_on_exchange"
    assert manager.pending_entries == {}


@pytest.mark.asyncio
async def test_needs_protection_is_dropped_only_when_the_position_is_flat(
    pending_entry_store,
):
    pending_entry_store.rows[CID] = _row(status="needs_protection")
    manager = _manager(positions=[])
    await _tick(manager)
    assert pending_entry_store.rows[CID]["status"] == "dropped"
    assert pending_entry_store.rows[CID]["data"]["reason"] == "position_flat"


@pytest.mark.asyncio
async def test_needs_protection_survives_a_failed_position_read(pending_entry_store):
    pending_entry_store.rows[CID] = _row(status="needs_protection")
    manager = _manager()
    manager.exchange.get_position_info = AsyncMock(side_effect=OSError("down"))
    await _tick(manager)
    assert pending_entry_store.rows[CID]["status"] == "needs_protection"


@pytest.mark.asyncio
async def test_repeated_placement_failures_end_in_needs_protection_not_done(
    pending_entry_store,
):
    pending_entry_store.rows[CID] = _row()
    manager = _manager()
    manager.dispatcher._place_risk_management_orders = AsyncMock(
        side_effect=RuntimeError("-2021")
    )
    for _ in range(pe.MAX_LEG_ATTEMPTS):
        await _tick(manager)
    row = pending_entry_store.rows[CID]
    assert row["status"] == "needs_protection"
    assert row["data"]["reason"] == "placement_failed"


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
async def test_no_legs_without_a_confirmed_claim_then_the_claim_is_retried(
    pending_entry_store, monkeypatch
):
    pending_entry_store.rows[CID] = _row()
    manager = _manager()
    await pe.PendingEntryProcessor(manager).refresh(force=True)
    real = pending_entry_store.transition

    async def broken(*args, **kwargs):
        raise ConnectionError("data-manager down")

    monkeypatch.setattr(pending_entry_store, "transition", broken)
    await _tick(manager)
    manager.dispatcher._place_risk_management_orders.assert_not_awaited()
    assert len(manager.pending_entries) == 1  # kept, claim retried next tick
    monkeypatch.setattr(pending_entry_store, "transition", real)
    await _tick(manager)
    manager.dispatcher._place_risk_management_orders.assert_awaited_once()
    assert pending_entry_store.rows[CID]["status"] == "done"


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


async def _run_entry(
    order, execute_order, place_legs=None, close_result=None, positions=()
):
    dispatcher = Dispatcher(exchange=AsyncMock())
    dispatcher.logger = MagicMock()
    dispatcher._place_risk_management_orders = place_legs or AsyncMock()
    dispatcher.close_position_with_cleanup = AsyncMock(
        return_value=close_result
        or {
            "status": "success",
            "position_closed": True,
            "close_result": {"status": "FILLED", "executed_qty": "1.5"},
        }
    )
    if isinstance(positions, Exception):
        dispatcher.exchange.get_position_info = AsyncMock(side_effect=positions)
    else:
        dispatcher.exchange.get_position_info = AsyncMock(return_value=list(positions))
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
@pytest.mark.parametrize(
    ("close", "reason"),
    [
        ({"status": "NEW"}, "rollback_close_new"),
        (
            {"status": "PARTIALLY_FILLED", "executed_qty": "0.5"},
            "rollback_close_partially_filled",
        ),
        (None, "rollback_close_unknown"),
        ({"status": "FILLED", "executed_qty": "0.5"}, "rollback_close_short"),
        # FILLED-shaped, but no executed quantity: the requested amount is not proof of execution
        ({"status": "FILLED", "amount": 1.5}, "rollback_close_short"),
        (
            {"status": "FILLED", "amount": 1.5, "executed_qty": None},
            "rollback_close_short",
        ),
        (
            {"status": "FILLED", "amount": 1.5, "executed_qty": "0"},
            "rollback_close_short",
        ),
    ],
)
async def test_an_accepted_partial_or_short_close_never_drops_the_entry(
    pending_entry_store, close, reason
):
    order = _live_order()
    send = AsyncMock(return_value={"status": "filled", "order_id": "42", "amount": 1.5})
    await _run_entry(
        order,
        send,
        place_legs=AsyncMock(side_effect=RuntimeError("oco")),
        close_result={
            "status": "success",
            "position_closed": True,
            "close_result": close,
        },
    )
    row = pending_entry_store.rows[order.client_order_id]
    assert row["status"] == "needs_protection"
    assert row["data"]["reason"] == reason


@pytest.mark.asyncio
async def test_full_rollback_is_dropped_while_other_strategies_hold_the_side(
    pending_entry_store, caplog
):
    order = _live_order()
    send = AsyncMock(return_value={"status": "filled", "order_id": "42", "amount": 1.5})
    other_strategies = [
        {"symbol": "BTCUSDT", "positionSide": "LONG", "positionAmt": "3.0"}
    ]
    with caplog.at_level(logging.ERROR):
        await _run_entry(
            order,
            send,
            place_legs=AsyncMock(side_effect=RuntimeError("oco")),
            close_result={
                "status": "success",
                "position_closed": True,
                "close_result": {"status": "FILLED", "executed_qty": "1.5"},
            },
            positions=other_strategies,
        )
    assert pending_entry_store.rows[order.client_order_id]["status"] == "dropped"
    assert "[CRITICAL]" not in caplog.text


@pytest.mark.asyncio
async def test_failed_rollback_keeps_the_row_open_and_recovery_can_still_protect(
    pending_entry_store,
):
    order = _live_order()
    send = AsyncMock(return_value={"status": "filled", "order_id": "42", "amount": 1.5})
    result = await _run_entry(
        order,
        send,
        place_legs=AsyncMock(side_effect=RuntimeError("oco")),
        close_result={"status": "failed", "position_closed": False},
    )
    assert result["status"] == "rollback_failed"
    row = pending_entry_store.rows[order.client_order_id]
    assert row["status"] == "needs_protection"
    assert row["data"]["reason"] == "rollback_failed"
    # after a restart the open row is adopted; the position still stands with no legs: it stays open
    manager = _manager(place=False)
    await pe.PendingEntryProcessor(manager).refresh(force=True)
    await _tick(manager)
    assert (
        pending_entry_store.rows[order.client_order_id]["status"] == "needs_protection"
    )
    assert manager.pending_entries
    # the position is later confirmed flat: closed
    manager.exchange.get_position_info = AsyncMock(return_value=[])
    await _tick(manager)
    assert pending_entry_store.rows[order.client_order_id]["status"] == "dropped"


@pytest.mark.asyncio
async def test_lost_submit_leaves_the_record_submitting(pending_entry_store):
    order = _live_order()
    send = AsyncMock(side_effect=TimeoutError("lost"))
    await _run_entry(
        order, send
    )  # the dispatcher turns the failure into an error result
    assert pending_entry_store.rows[order.client_order_id]["status"] == "submitting"


# -- review round: fills, recovery of unknown orders, release race, ids, client ---------------------------------
MARKET_FILLED = {
    "status": "FILLED",
    "executed_qty": "0.002",
    "quantity": "0.002",
    "price": "0",  # a MARKET order has no limit price
    "avg_price": "50010.5",
    "cummulative_quote_qty": "100.021",
}


@pytest.mark.asyncio
async def test_recovered_filled_market_entry_gets_legs_at_the_average_price(
    pending_entry_store,
):
    pending_entry_store.rows[CID] = _row()
    manager = _manager(status=MARKET_FILLED)
    await _tick(manager)
    _, result = manager.dispatcher._place_risk_management_orders.await_args.args
    assert result["fill_price"] == pytest.approx(50010.5)
    assert pending_entry_store.rows[CID]["status"] == "done"


def test_fill_of_uses_cum_quote_when_avg_price_is_missing_and_never_the_zero_price():
    executed, avg = pe.fill_of(
        {"executed_qty": "2", "price": "0", "cummulative_quote_qty": "100"}
    )
    assert (executed, avg) == (2.0, 50.0)
    assert pe.fill_of({"executed_qty": "2", "price": "0"}) == (2.0, 0.0)


@pytest.mark.asyncio
async def test_filled_entry_without_price_data_is_still_given_legs(pending_entry_store):
    pending_entry_store.rows[CID] = _row()
    manager = _manager(
        status={
            "status": "FILLED",
            "executed_qty": "0",
            "quantity": "0.002",
            "price": "0",
        }
    )
    await _tick(manager)
    _, result = manager.dispatcher._place_risk_management_orders.await_args.args
    assert result["amount"] == pytest.approx(0.002)
    assert pending_entry_store.rows[CID]["status"] == "done"


@pytest.mark.asyncio
async def test_filled_entry_with_no_quantity_is_held_never_dropped(pending_entry_store):
    pending_entry_store.rows[CID] = _row()
    manager = _manager(status={"status": "FILLED", "executed_qty": "0"}, place=False)
    await _tick(manager)
    assert pending_entry_store.rows[CID]["status"] == "needs_protection"
    assert pending_entry_store.rows[CID]["data"]["reason"] == "fill_quantity_unknown"


@pytest.mark.asyncio
async def test_unknown_order_with_an_open_position_is_held_not_dropped(
    pending_entry_store,
):
    pending_entry_store.rows[CID] = _row(
        status="submitting", entry_order_id="", registered_at=time.time() - 3600
    )
    manager = _manager(place=False)  # position 0.002 LONG stands, no legs
    await _tick(manager)
    row = pending_entry_store.rows[CID]
    assert row["status"] == "needs_protection"
    assert row["data"]["reason"] == "unknown_order_with_open_position"


@pytest.mark.asyncio
async def test_unknown_order_with_an_unreadable_position_is_kept(pending_entry_store):
    pending_entry_store.rows[CID] = _row(
        status="submitting", entry_order_id="", registered_at=time.time() - 3600
    )
    manager = _manager()
    manager.exchange.get_position_info = AsyncMock(side_effect=OSError("down"))
    await _tick(manager)
    assert pending_entry_store.rows[CID]["status"] == "submitting"


@pytest.mark.asyncio
async def test_expired_owner_cannot_release_a_newer_lease(pending_entry_store):
    pending_entry_store.rows[CID] = _row()
    manager = _manager()
    processor = pe.PendingEntryProcessor(manager)
    info = {
        "client_order_id": CID,
        "claimed": True,
        "version": 2,
        "attempts": 1,
    }
    manager.pending_entries["77"] = info
    # a newer owner re-claimed the row: version 5, still placing
    pending_entry_store.rows[CID].update(status="placing", version=5)
    await processor._release(CID, info)
    assert pending_entry_store.rows[CID]["status"] == "placing"
    assert pending_entry_store.rows[CID]["version"] == 5
    assert manager.pending_entries == {}  # this process stops handling it


def test_leg_ids_are_collision_safe_and_valid():
    base = "x" * 40
    a, b = base + "1", base + "2"  # equal for their first 32 characters
    assert pe.leg_client_id(a, "sl") != pe.leg_client_id(b, "sl")
    for leg in ("sl", "tp", "fsl", "ftp"):
        assert len(pe.leg_client_id(a, leg)) <= 36
    assert pe.leg_client_id(a, "fsl") in pe.leg_client_ids(a, "sl")


@pytest.mark.asyncio
async def test_fallback_legs_are_found_by_recovery(pending_entry_store):
    row = _row(
        status="placing",
        version=3,
        claimed_by="dead",
        claim_expires_at=time.time() - 5,
        qty=0.002,
        avg_price=50000.0,
    )
    pending_entry_store.rows[CID] = row
    manager = _manager(
        algo=_legs(pe.leg_client_id(CID, "fsl"), pe.leg_client_id(CID, "ftp"))
    )
    await _tick(manager)
    manager.dispatcher._place_risk_management_orders.assert_not_awaited()
    assert pending_entry_store.rows[CID]["status"] == "done"


@pytest.mark.asyncio
async def test_every_placement_path_uses_the_hashed_leg_ids():
    dispatcher = Dispatcher(exchange=AsyncMock())
    dispatcher.logger = MagicMock()
    sent = []

    async def execute(order):
        sent.append(order.client_order_id)
        return {"order_id": f"id{len(sent)}", "status": "NEW"}

    dispatcher.exchange.execute = execute
    dispatcher.exchange._get_current_price = AsyncMock(return_value=50000.0)
    order = _order(client_order_id=CID)
    result = {
        "order_id": "9",
        "status": "filled",
        "amount": 0.002,
        "fill_price": 50000.0,
    }
    with (
        patch.object(dispatcher.order_manager, "track_order", AsyncMock()),
        patch.object(
            dispatcher.position_manager, "update_position_risk_orders", AsyncMock()
        ),
    ):
        await dispatcher._place_stop_loss_order(order, result)
        await dispatcher._place_take_profit_order(order, result)
        await dispatcher._place_individual_risk_orders(order, result)
    assert sent[:2] == [pe.leg_client_id(CID, "sl"), pe.leg_client_id(CID, "tp")]
    assert sent[2:] == [pe.leg_client_id(CID, "fsl"), pe.leg_client_id(CID, "ftp")]


# -- the data-manager client -------------------------------------------------------------------------------------
from shared.pending_entry_client import (  # noqa: E402
    PendingEntryClient,
    PendingEntryConflict,
)
from tradeengine.services.data_manager_client import APIError  # noqa: E402


class _Recorder:
    def __init__(self, replies):
        self.replies = list(replies)
        self.calls = []

    async def __call__(self, method, path, **kwargs):
        self.calls.append((method, path, kwargs))
        reply = self.replies.pop(0)
        if isinstance(reply, Exception):
            raise reply
        return reply


def _client(replies):
    client = PendingEntryClient.__new__(PendingEntryClient)
    client._request = _Recorder(replies)
    return client


@pytest.mark.asyncio
async def test_client_sends_the_version_on_every_patch():
    client = _client(
        [
            {"entry": {"status": "pending", "version": 4}},
            {"entry": {"status": "placing", "version": 5}},
        ]
    )
    await client.transition(CID, "pending", "placing", {"a": 1})
    method, _, kwargs = client._request.calls[1]
    assert method == "PATCH"
    assert kwargs["json"]["expected_version"] == 4


@pytest.mark.asyncio
async def test_client_never_ignores_a_422_and_maps_only_409_to_conflict():
    client = _client(
        [APIError("unprocessable", status_code=422, body="expected_version")]
    )
    with pytest.raises(APIError) as unprocessable:
        await client.transition(CID, "pending", "placing", expected_version=3)
    assert unprocessable.value.status_code == 422
    client = _client([APIError("conflict", status_code=409, body="")])
    with pytest.raises(PendingEntryConflict):
        await client.transition(CID, "pending", "placing", expected_version=3)


@pytest.mark.asyncio
async def test_a_422_on_the_submit_record_is_logged_as_an_error_not_swallowed(
    pending_entry_store, caplog
):
    order = _order(client_order_id=CID)

    async def unprocessable(*args, **kwargs):
        raise APIError("unprocessable", status_code=422, body="")

    pending_entry_store.transition = unprocessable
    with caplog.at_level(logging.ERROR):
        await pe.mark_entry_submitted(order, {"order_id": 5, "status": "NEW"})
    assert "could not record the submit" in caplog.text


# -- review round 3 -----------------------------------------------------------------------------------------------
@pytest.mark.asyncio
async def test_the_fake_store_refuses_what_data_manager_refuses(pending_entry_store):
    pending_entry_store.rows[CID] = _row(status="done")
    with pytest.raises(APIError) as refused:
        await pending_entry_store.transition(CID, "done", "pending")
    assert refused.value.status_code == 422


@pytest.mark.asyncio
async def test_list_open_follows_next_after_to_the_end():
    page1 = {
        "entries": [{"client_order_id": "a"}],
        "truncated": True,
        "next_after": "a",
    }
    page2 = {
        "entries": [{"client_order_id": "b"}],
        "truncated": False,
        "next_after": None,
    }
    client = _client([page1, page2])
    listed = await client.list_open()
    assert [e["client_order_id"] for e in listed] == ["a", "b"]
    assert client._request.calls[1][2]["params"]["after"] == "a"


@pytest.mark.asyncio
async def test_list_open_refuses_a_partial_result():
    client = _client(
        [{"entries": [{"client_order_id": "a"}], "truncated": True, "next_after": None}]
    )
    with pytest.raises(RuntimeError):
        await client.list_open()


@pytest.mark.asyncio
async def test_metadata_keys_with_dots_or_dollars_never_refuse_the_entry(
    pending_entry_store,
):
    order = _order(
        strategy_metadata={"model.v2": 1, "$tag": {"a.b": [{"c.d": 2}]}, "ok": 3}
    )
    assert await pe.persist_entry_intent(_manager(), order) is True
    stored = pending_entry_store.rows[order.client_order_id]["data"]["order"]

    def keys(value):
        if isinstance(value, dict):
            for k, v in value.items():
                yield k
                yield from keys(v)
        elif isinstance(value, list):
            for v in value:
                yield from keys(v)

    assert not [k for k in keys(stored) if "." in k or "$" in k]
    assert stored["strategy_metadata"]["ok"] == 3
    assert stored["stop_loss"] == 48000.0


# -- review round: strict quantity, ACK read-back -----------------------------------------------------------------
@pytest.mark.parametrize(
    "value",
    [
        float("nan"),
        float("inf"),
        float("-inf"),
        "abc",
        "",
        "nan",
        "Infinity",
        None,
        True,
        0,
        "0",
        -1,
    ],
)
def test_strict_quantity_rejects_everything_but_a_finite_positive_number(value):
    assert pe.strict_quantity(value) is None


def test_strict_quantity_accepts_numbers_and_numeric_strings():
    assert pe.strict_quantity("1.5") == pe.strict_quantity(1.5)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "executed", [float("nan"), float("inf"), "abc", None, "1.4999999", 1.4999999]
)
async def test_unusable_or_short_executed_quantity_keeps_the_entry(
    pending_entry_store, executed
):
    order = _order(client_order_id=CID)
    pending_entry_store.rows[CID] = _row()
    await pe.settle_after_rollback(
        order,
        AsyncMock(),
        {"status": "FILLED", "executed_qty": executed, "amount": 1.5},
        1.5,
    )
    assert pending_entry_store.rows[CID]["status"] == "needs_protection"


@pytest.mark.asyncio
async def test_exact_full_fill_is_dropped(pending_entry_store):
    order = _order(client_order_id=CID)
    pending_entry_store.rows[CID] = _row()
    exchange = Mock()
    exchange.get_position_info = AsyncMock(return_value=[])
    await pe.settle_after_rollback(
        order, exchange, {"status": "FILLED", "executed_qty": "1.5"}, 1.5
    )
    assert pending_entry_store.rows[CID]["status"] == "dropped"


@pytest.mark.asyncio
async def test_ack_shaped_close_is_read_back_before_deciding(pending_entry_store):
    order = _order(client_order_id=CID)
    pending_entry_store.rows[CID] = _row()
    exchange = Mock()
    exchange.get_order_status = AsyncMock(
        return_value={"status": "FILLED", "executed_qty": "1.5"}
    )
    exchange.get_position_info = AsyncMock(return_value=[])
    ack = {"status": "NEW", "order_id": "901", "amount": 1.5}
    await pe.settle_after_rollback(order, exchange, ack, 1.5)
    exchange.get_order_status.assert_awaited_once_with("BTCUSDT", 901)
    assert pending_entry_store.rows[CID]["status"] == "dropped"


@pytest.mark.asyncio
async def test_ack_close_that_cannot_be_read_back_keeps_the_entry(pending_entry_store):
    order = _order(client_order_id=CID)
    pending_entry_store.rows[CID] = _row()
    exchange = Mock()
    exchange.get_order_status = AsyncMock(side_effect=OSError("down"))
    await pe.settle_after_rollback(
        order, exchange, {"status": "NEW", "order_id": "901"}, 1.5
    )
    assert pending_entry_store.rows[CID]["status"] == "needs_protection"


@pytest.mark.asyncio
async def test_a_closing_market_order_asks_for_the_fill_data():
    from tradeengine.exchange.binance import BinanceFuturesExchange

    exchange = BinanceFuturesExchange.__new__(BinanceFuturesExchange)
    exchange.client = Mock()
    exchange._format_quantity = lambda symbol, amount: str(amount)
    sent = {}

    async def fake_retry(func, **params):
        sent.update(params)
        return {}

    exchange._execute_with_retry = fake_retry
    await exchange._execute_market_order(_order(reduce_only=True, position_side="LONG"))
    assert sent["newOrderRespType"] == "RESULT"
    sent.clear()
    await exchange._execute_market_order(_order())
    assert "newOrderRespType" not in sent
