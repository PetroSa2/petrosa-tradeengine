"""An exit's fee is booked by its exact order id, and a fee paid in two assets keeps both parts (#977)."""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from tests.test_exit_fill_pnl_891 import _row_and_fill_leg, dispatcher  # noqa: F401
from tests.test_exit_unknown_pnl_and_oco_fee_975 import (
    FIRST_LEG,
    LAST_LEG,
    _close_oco,
)
from tests.test_multi_trade_exit_totals_973 import (
    FIRST,
    LAST,
    NEW,
    SECOND,
    _stream,
    _track_as_pair,
)
from tests.test_oco_algo_cancel_650 import (  # noqa: F401  (fixtures)
    SYMBOL,
    _explicit_mode,
    _no_backoff,
    clean_strategy_positions,
    client,
    oco,
)
from tests.test_oco_exit_order_id_838 import _strategy_row
from tests.test_position_close_631 import _manager
from tradeengine.dispatcher import OCOManager
from tradeengine.strategy_position_manager import strategy_position_manager


async def _close_with_unreadable_order(
    manager: OCOManager,
    exchange: Any,
    rows: dict[str, Any],
    actual_order_id: int,
    legs: tuple[dict[str, Any], ...] = (FIRST_LEG, LAST_LEG),
) -> tuple[dict[str, Any], dict[str, Any], dict[str, Any]]:
    """The algo read names the order that filled; the read of that order fails."""
    sl_id, tp_id = _row_and_fill_leg(exchange)
    assert await manager.reconcile_from_exchange() == 1
    rows["spid-dot"] = _strategy_row(tp_id, sl_id)
    for trade in legs:
        manager.note_exit_trade(trade)
    manager.dispatcher.position_manager = MagicMock(record_position_close=AsyncMock())
    real = exchange._request_futures_api

    def request(method: str, path: str, *args: Any, **kwargs: Any) -> Any:
        if (method, path) == ("get", "algoOrder"):
            return {"algoId": sl_id, "actualOrderId": actual_order_id}
        return real(method, path, *args, **kwargs)

    close = AsyncMock(return_value={"decision_id": "d1", "side": "LONG"})
    with (
        patch.object(strategy_position_manager, "close_strategy_position", close),
        patch.object(exchange, "_request_futures_api", request),
        patch.object(
            exchange, "futures_get_order", side_effect=TimeoutError(), create=True
        ),
        patch("tradeengine.dispatcher.execution_event_publisher") as pub,
    ):
        pub.publish = AsyncMock(return_value=True)
        exchange.fill_leg(sl_id, 0.0)
        await manager._monitor_iteration()
    record = manager.dispatcher.position_manager.record_position_close
    return (
        pub.publish.await_args.kwargs["extra"],
        close.await_args.kwargs,
        record.await_args.kwargs,
    )


@pytest.mark.asyncio
async def test_unreadable_order_books_the_fee_of_its_exact_id(
    oco: OCOManager,  # noqa: F811
    client: Any,  # noqa: F811
    clean_strategy_positions: dict[str, Any],  # noqa: F811
) -> None:
    event, strategy, row = await _close_with_unreadable_order(
        oco, client, clean_strategy_positions, 9001
    )
    assert strategy["exit_fee"] == row["commission"] == pytest.approx(0.10)
    assert strategy["exit_fee_asset"] == row["fee_asset"] == "USDT"
    assert strategy["exit_order_id"] == row["exit_order_id"] == "9001"
    # The rows still have no exit price, so their profit stays unknown.
    assert (strategy["pnl_unknown"], row["pnl_unknown"]) == (True, True)
    assert event["fee"] == pytest.approx(0.10)


@pytest.mark.asyncio
async def test_unreadable_order_never_books_the_fee_of_another_order(
    oco: OCOManager,  # noqa: F811
    client: Any,  # noqa: F811
    clean_strategy_positions: dict[str, Any],  # noqa: F811
) -> None:
    _, strategy, row = await _close_with_unreadable_order(
        oco, client, clean_strategy_positions, 5555
    )
    assert (strategy["exit_fee"], row["commission"]) == (None, None)
    assert strategy["exit_order_id"] == "5555"


def _paid_in(first: str, last: str) -> list[dict[str, Any]]:
    return [
        {**FIRST_LEG, "n": "0.0001" if first == "BNB" else "0.04", "N": first},
        {**LAST_LEG, "n": "0.0001" if last == "BNB" else "0.04", "N": last},
    ]


@pytest.mark.asyncio
@pytest.mark.parametrize("assets", [("BNB", "USDT"), ("USDT", "BNB")])
async def test_oco_exit_paid_in_two_assets_keeps_both(
    oco: OCOManager,  # noqa: F811
    client: Any,  # noqa: F811
    clean_strategy_positions: dict[str, Any],  # noqa: F811
    assets: tuple[str, str],
) -> None:
    event, strategy, row = await _close_oco(
        oco, client, clean_strategy_positions, _paid_in(*assets), fetched=True
    )
    parts = pytest.approx({"BNB": 0.0001, "USDT": 0.04})
    assert event["fee_by_asset"] == row["commission_by_asset"] == parts
    assert event["fee_status"] == "needs_conversion"  # ``fee`` is not the whole fee
    for fee, asset in (
        (event["fee"], event["fee_asset"]),
        (strategy["exit_fee"], strategy["exit_fee_asset"]),
        (row["commission"], row["fee_asset"]),
    ):
        assert (fee, asset) == (pytest.approx(0.04), "USDT")


@pytest.mark.asyncio
async def test_streamed_exit_paid_in_two_assets_keeps_both(dispatcher: Any) -> None:  # noqa: F811
    bnb = {**FIRST, "o": {**FIRST["o"], "n": "0.0001", "N": "BNB"}}
    parts = pytest.approx({"BNB": 0.0001, "USDT": 0.06})

    publish = await _stream(dispatcher, NEW, bnb, SECOND, LAST)
    event = publish.await_args.kwargs["extra"]
    assert event["fee_by_asset"] == parts
    assert (event["fee"], event["fee_asset"]) == (pytest.approx(0.06), "USDT")
    assert event["fee_status"] == "needs_conversion"

    _track_as_pair(dispatcher)
    await _stream(dispatcher, LAST)
    row = dispatcher.position_manager.record_position_close.await_args.kwargs
    assert row["commission_by_asset"] == parts
    assert (row["commission"], row["fee_asset"]) == (pytest.approx(0.06), "USDT")


@pytest.mark.asyncio
async def test_exit_paid_in_one_asset_has_no_breakdown(dispatcher: Any) -> None:  # noqa: F811
    zero_bnb = {**FIRST, "o": {**FIRST["o"], "n": "0", "N": "BNB"}}
    publish = await _stream(dispatcher, NEW, zero_bnb, SECOND, LAST)
    event = publish.await_args.kwargs["extra"]
    assert "fee_by_asset" not in event
    assert (event["fee"], event["fee_asset"]) == (pytest.approx(0.06), "USDT")


@pytest.mark.asyncio
async def test_position_row_nets_the_usdt_part_and_adds_up_the_parts() -> None:
    manager = _manager()
    now = datetime.now(UTC)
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
            "P", 110.0, 0.5, "e1", now, "stop_loss", commission=0.5, fee_asset="USDT"
        )
        assert "exit_commission_by_asset" not in update.await_args.args[1]
        await manager.record_position_close(
            "P", 110.0, 1.0, "e2", now, "stop_loss", commission=1.0, fee_asset="USDT",
            commission_by_asset={"BNB": 0.002, "USDT": 1.0},
        )  # fmt: skip
        await manager.record_position_close(
            "P", 110.0, 0.5, "e3", now, "stop_loss", commission=0.5, fee_asset="USDT"
        )
    body = update.await_args.args[1]
    assert body["exit_commission_by_asset"] == pytest.approx(
        {"USDT": 2.0, "BNB": 0.002}
    )
    assert body["final_commission"] == pytest.approx(2.0)
    assert body["pnl_after_fees"] == pytest.approx(18.0)


@pytest.mark.asyncio
async def test_last_trade_that_arrives_during_the_close_still_books_the_row(
    oco: OCOManager,  # noqa: F811
    client: Any,  # noqa: F811
    clean_strategy_positions: dict[str, Any],  # noqa: F811
) -> None:
    sl_id, tp_id = _row_and_fill_leg(client)
    assert await oco.reconcile_from_exchange() == 1
    clean_strategy_positions["spid-dot"] = _strategy_row(tp_id, sl_id)
    first, last = _paid_in("BNB", "USDT")
    oco.note_exit_trade(first)
    record = AsyncMock()
    oco.dispatcher.position_manager = MagicMock(record_position_close=record)

    async def close(**kwargs: Any) -> dict[str, Any]:
        assert kwargs["exit_fee"] is None  # one trade is still missing here
        oco.note_exit_trade(last)
        return {"decision_id": "d1", "side": "LONG"}

    order = {"orderId": 9001, "avgPrice": "3.6", "executedQty": "82.8"}
    with (
        patch.object(strategy_position_manager, "close_strategy_position", close),
        patch.object(oco, "_fetch_oco_exit_details", return_value=order),
        patch("tradeengine.dispatcher.execution_event_publisher") as pub,
    ):
        pub.publish = AsyncMock(return_value=True)
        client.fill_leg(sl_id, 0.0)
        await oco._monitor_iteration()

    assert record.await_args is not None
    row = record.await_args.kwargs
    assert (row["commission"], row["fee_asset"]) == (pytest.approx(0.04), "USDT")
    assert row["commission_by_asset"] == pytest.approx({"BNB": 0.0001, "USDT": 0.04})


@pytest.mark.asyncio
async def test_a_stop_close_whose_last_trade_arrives_during_it_is_not_marked(
    oco: OCOManager,  # noqa: F811
    client: Any,  # noqa: F811
    clean_strategy_positions: dict[str, Any],  # noqa: F811
) -> None:
    """The positions row books that fee, so the strategy row must not say that nobody knows it."""
    sl_id, tp_id = _row_and_fill_leg(client)
    assert await oco.reconcile_from_exchange() == 1
    strategy_row = clean_strategy_positions["spid-dot"] = _strategy_row(tp_id, sl_id)
    oco.note_exit_trade(FIRST_LEG)
    record = AsyncMock()
    oco.dispatcher.position_manager = MagicMock(record_position_close=record)

    async def stored(*_args: Any) -> MagicMock:
        oco.note_exit_trade(LAST_LEG)
        return MagicMock(ok=True, failed=False)

    order = {"orderId": 9001, "avgPrice": "3.6", "executedQty": "82.8"}
    with (
        patch.object(strategy_position_manager, "_persist_call", stored),
        patch.object(oco, "_fetch_oco_exit_details", return_value=order),
        patch(
            "tradeengine.strategy_position_manager.execution_event_publisher"
        ) as closed,
        patch("tradeengine.dispatcher.execution_event_publisher") as pub,
    ):
        pub.publish = closed.publish = AsyncMock(return_value=True)
        client.fill_leg(sl_id, 0.0)
        await oco._monitor_iteration()

    assert record.await_args is not None
    assert record.await_args.kwargs["commission"] == pytest.approx(0.10)
    assert strategy_row["status"] == "closed"
    assert "exit_fee_unknown" not in strategy_row


def test_exact_totals_need_a_quantity_to_check_against(oco: OCOManager) -> None:  # noqa: F811
    assert oco.exact_exit_fill_totals("9001", None) is None
    oco.note_exit_trade({**FIRST_LEG, "z": "0"})
    assert oco.exact_exit_fill_totals("9001", None) is None
    oco.note_exit_trade(LAST_LEG)
    totals = oco.exact_exit_fill_totals("9001", None)
    assert totals is not None
    assert totals["commission_total"] == pytest.approx(0.10)


@pytest.mark.asyncio
async def test_lost_filled_message_never_books_a_part_of_the_fee(
    oco: OCOManager,  # noqa: F811
    client: Any,  # noqa: F811
    clean_strategy_positions: dict[str, Any],  # noqa: F811
) -> None:
    event, strategy, row = await _close_with_unreadable_order(
        oco, client, clean_strategy_positions, 9001, legs=(FIRST_LEG,)
    )
    assert (strategy["exit_fee"], row["commission"], event["fee"]) == (
        None,
        None,
        None,
    )
    assert event["fee_status"] == "unknown"


def test_zero_fee_in_the_first_asset_does_not_hide_a_later_other_asset_fee() -> None:
    from tradeengine.entry_fills import EntryFillAggregator

    fills = EntryFillAggregator()
    fills.record("1", "t1", 100, 1, 0.0, "USDT")
    totals = fills.record("1", "t2", 100, 1, 0.0001, "BNB")
    assert totals is not None
    # Not "0.0 USDT, known": the fee that was paid is reported, in its asset.
    assert (totals["commission_total"], totals["commission_asset"]) == (
        pytest.approx(0.0001),
        "BNB",
    )
