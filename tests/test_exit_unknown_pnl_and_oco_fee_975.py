"""A part of an exit's profit is never published as its result, and OCO closes book their fee (#975)."""

from __future__ import annotations

from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from tests.test_exit_fill_pnl_891 import _row_and_fill_leg, dispatcher  # noqa: F401
from tests.test_multi_trade_exit_totals_973 import (
    FIRST,
    LAST,
    NEW,
    SECOND,
    _leg_trade,
    _stream,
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
from tradeengine.dispatcher import OCOManager
from tradeengine.strategy_position_manager import strategy_position_manager

REASON = "incomplete_exit_trades"
FIRST_LEG = _leg_trade(31, "40.0", "40.0", "PARTIALLY_FILLED")
LAST_LEG = _leg_trade(32, "42.8", "82.8", "FILLED")


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "seen", [(SECOND, LAST), (FIRST, LAST), (LAST,)], ids=["2-3", "1-3", "3"]
)
async def test_untracked_exit_with_a_lost_trade_has_an_unknown_pnl(dispatcher, seen):  # noqa: F811
    publish = await _stream(dispatcher, *seen)

    extra = publish.await_args.kwargs["extra"]
    assert extra["pnl"] is None
    assert extra["pnl_unavailable_reason"] == REASON


@pytest.mark.asyncio
async def test_complete_untracked_exit_keeps_its_pnl(dispatcher):  # noqa: F811
    publish = await _stream(dispatcher, NEW, FIRST, SECOND, LAST)

    extra = publish.await_args.kwargs["extra"]
    assert extra["pnl"] == pytest.approx(-3.1)
    assert "pnl_unavailable_reason" not in extra


async def _close_oco(
    manager: OCOManager,
    exchange: Any,
    rows: dict[str, Any],
    trades: list[dict[str, Any]],
    *,
    fetched: bool,
) -> tuple[dict[str, Any], dict[str, Any], dict[str, Any]]:
    """Close the pair on its stop. Returns the event and what the strategy and position rows were given."""
    sl_id, tp_id = _row_and_fill_leg(exchange)
    assert await manager.reconcile_from_exchange() == 1
    rows["spid-dot"] = _strategy_row(tp_id, sl_id)
    for trade in trades:
        manager.note_exit_trade(trade)
    manager.dispatcher.position_manager = MagicMock(record_position_close=AsyncMock())
    order = {"orderId": 9001, "avgPrice": "3.6", "executedQty": "82.8"}
    fetch = (
        {"return_value": order} if fetched else {"side_effect": LookupError("no order")}
    )
    close = AsyncMock(return_value={"decision_id": "d1", "side": "LONG"})
    with (
        patch.object(strategy_position_manager, "close_strategy_position", close),
        patch.object(manager, "_fetch_oco_exit_details", **fetch),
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
async def test_unfetched_oco_exit_with_a_lost_trade_has_an_unknown_pnl(
    oco: OCOManager,  # noqa: F811
    client,  # noqa: F811
    clean_strategy_positions,  # noqa: F811
):
    event, _, row = await _close_oco(
        oco, client, clean_strategy_positions, [LAST_LEG], fetched=False
    )
    assert event["pnl"] is None
    assert event["pnl_unavailable_reason"] == REASON
    assert row["pnl_unknown"] is True


@pytest.mark.asyncio
async def test_unfetched_oco_exit_with_every_trade_keeps_the_stream_pnl(
    oco: OCOManager,  # noqa: F811
    client,  # noqa: F811
    clean_strategy_positions,  # noqa: F811
):
    event, strategy, row = await _close_oco(
        oco, client, clean_strategy_positions, [FIRST_LEG, LAST_LEG], fetched=False
    )
    assert event["pnl"] == pytest.approx(-20.0)
    assert "pnl_unavailable_reason" not in event
    # Matched by side, not by order id: good enough for the event, not to book money on a row.
    assert (strategy["exit_fee"], row["commission"]) == (None, None)


@pytest.mark.asyncio
@pytest.mark.parametrize("asset", ["USDT", "BNB"])
async def test_complete_oco_exit_books_the_summed_fee_on_both_rows(
    oco: OCOManager,  # noqa: F811
    client,  # noqa: F811
    clean_strategy_positions,  # noqa: F811
    asset,
):
    trades = [{**trade, "N": asset} for trade in (FIRST_LEG, LAST_LEG)]
    event, strategy, row = await _close_oco(
        oco, client, clean_strategy_positions, trades, fetched=True
    )
    assert event["fee"] == pytest.approx(0.10)
    assert strategy["exit_fee"] == row["commission"] == pytest.approx(0.10)
    assert strategy["exit_fee_asset"] == row["fee_asset"] == asset
    # The once-only keys of both rows stay as they were.
    assert (strategy["trade_id"], row["trade_id"]) == (None, None)
    assert (strategy["exit_order_id"], row["exit_order_id"]) == ("9001", "9001")


@pytest.mark.asyncio
@pytest.mark.parametrize("trades", [[], [FIRST_LEG], [LAST_LEG]])
async def test_oco_exit_with_missing_trades_books_no_fee(
    oco: OCOManager,  # noqa: F811
    client,  # noqa: F811
    clean_strategy_positions,  # noqa: F811
    trades,
):
    event, strategy, row = await _close_oco(
        oco, client, clean_strategy_positions, trades, fetched=True
    )
    assert event["pnl"] is not None  # from the fetched price, not from the stream
    assert (strategy["exit_fee"], row["commission"], event["fee"]) == (None, None, None)
