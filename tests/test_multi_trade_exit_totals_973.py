"""An exit that fills in several trades reports its totals, not its last trade (petrosa-tradeengine#973)."""

from __future__ import annotations

from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from tests.test_exit_fill_pnl_891 import _row_and_fill_leg, dispatcher  # noqa: F401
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
from tradeengine.exchange_truth_store import ExchangeTruthStore
from tradeengine.strategy_position_manager import strategy_position_manager

ORDER_ID = 777


def _update(x: str, status: str, t: int, **fields: str) -> dict[str, Any]:
    order = {
        "s": "BTCUSDT",
        "i": ORDER_ID,
        "S": "SELL",
        "o": "MARKET",
        "R": True,
        "ps": "LONG",
        "q": "0.006",
        "x": x,
        "X": status,
        "t": t,
        "T": 1716163200123,
        **fields,
    }
    return {"e": "ORDER_TRADE_UPDATE", "o": order}


NEW = _update("NEW", "NEW", 0, l="0", z="0", L="0", ap="0", rp="0")
FIRST = _update(
    "TRADE", "PARTIALLY_FILLED", 11,
    l="0.003", z="0.003", L="50000", ap="50000", n="0.06", N="USDT", rp="-1.5",
)  # fmt: skip
SECOND = _update(
    "TRADE", "PARTIALLY_FILLED", 12,
    l="0.002", z="0.005", L="49950", ap="49980", n="0.04", N="USDT", rp="-1.0",
)  # fmt: skip
LAST = _update(
    "TRADE", "FILLED", 13,
    l="0.001", z="0.006", L="49900", ap="49966.67", n="0.02", N="USDT", rp="-0.6",
)  # fmt: skip


async def _stream(d: Any, *events: dict[str, Any]) -> AsyncMock:
    """Send the updates through the real stream handler and return the event publisher's ``publish``."""
    store = ExchangeTruthStore(on_fill=d._on_user_data_fill)
    store.set_on_trade(d._on_user_data_trade)
    positions = MagicMock()
    positions.get_all_open_strategy_positions.return_value = [
        {"symbol": "BTCUSDT", "side": "LONG", "strategy_id": "s1", "decision_id": "d"}
    ]
    with (
        patch("tradeengine.dispatcher.execution_event_publisher") as pub,
        patch(
            "tradeengine.strategy_position_manager.strategy_position_manager", positions
        ),
    ):
        pub.publish = AsyncMock(return_value=True)
        for event in events:
            await store.update_order_from_trade_update(event)
    return pub.publish


def _track_as_pair(d: Any) -> None:
    d.oco_manager.active_oco_pairs = {
        "BTCUSDT_LONG": [
            {"position_id": "p1", "sl_order_id": str(ORDER_ID), "tp_order_id": "1"}
        ]
    }


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "events",
    [(NEW, FIRST, SECOND, LAST), (NEW, FIRST, FIRST, SECOND, LAST)],
    ids=["once", "first-trade-repeated"],
)
async def test_event_carries_the_totals_of_every_trade(dispatcher, events):  # noqa: F811
    publish = await _stream(dispatcher, *events)

    assert publish.await_count == 1
    extra = publish.await_args.kwargs["extra"]
    assert extra["fill_qty"] == extra["fill_quantity"] == pytest.approx(0.006)
    assert extra["fill_price"] == extra["price"] == pytest.approx(49966.6667)
    assert extra["fee"] == pytest.approx(0.12)
    assert (extra["fee_asset"], extra["fee_status"]) == ("USDT", "known")
    assert extra["pnl"] == pytest.approx(-3.1)
    assert extra["trade_ids"] == ["11", "12", "13"]


@pytest.mark.asyncio
async def test_row_books_the_average_price_and_summed_fee(dispatcher):  # noqa: F811
    _track_as_pair(dispatcher)

    await _stream(dispatcher, NEW, FIRST, SECOND, LAST)

    booked = dispatcher.position_manager.record_position_close.await_args.kwargs
    assert booked["exit_qty"] == pytest.approx(0.006)
    assert booked["exit_price"] == pytest.approx(49966.6667)
    assert booked["commission"] == pytest.approx(0.12)
    assert booked["trade_id"] == "13"  # unchanged: part of the once-only key


@pytest.mark.asyncio
async def test_lost_message_reports_exchange_totals_and_an_unknown_fee(dispatcher):  # noqa: F811
    publish = await _stream(dispatcher, SECOND, LAST)
    extra = publish.await_args.kwargs["extra"]
    assert extra["fill_qty"] == pytest.approx(0.006)
    assert extra["fill_price"] == pytest.approx(49966.67)
    assert (extra["fee"], extra["fee_status"]) == (None, "unknown")

    _track_as_pair(dispatcher)
    await _stream(dispatcher, LAST)
    booked = dispatcher.position_manager.record_position_close.await_args.kwargs
    assert booked["exit_price"] == pytest.approx(49966.67)
    assert booked["commission"] is None


@pytest.mark.asyncio
async def test_single_trade_exit_is_unchanged(dispatcher):  # noqa: F811
    _track_as_pair(dispatcher)
    only = _update(
        "TRADE", "FILLED", 21,
        l="0.006", z="0.006", L="50000", ap="50000", n="0.12", N="USDT", rp="1",
    )  # fmt: skip
    await _stream(dispatcher, NEW, only)
    booked = dispatcher.position_manager.record_position_close.await_args.kwargs
    assert (booked["exit_qty"], booked["exit_price"]) == (0.006, 50000.0)
    assert (booked["commission"], booked["fee_asset"]) == (0.12, "USDT")


@pytest.mark.asyncio
async def test_exit_without_commission_books_a_zero_fee(dispatcher):  # noqa: F811
    _track_as_pair(dispatcher)
    free = _update(
        "TRADE", "FILLED", 21, l="0.006", z="0.006", L="50000", ap="50000", rp="1"
    )
    await _stream(dispatcher, NEW, free)
    booked = dispatcher.position_manager.record_position_close.await_args.kwargs
    assert booked["commission"] == 0.0


def test_side_fallback_skips_a_partially_filled_exit(dispatcher):  # noqa: F811
    manager = dispatcher.oco_manager
    dispatcher._on_user_data_trade(FIRST["o"])
    assert manager.exit_rp("algo-1", side_key="BTCUSDT_LONG") is None

    dispatcher._on_user_data_trade(SECOND["o"])
    dispatcher._on_user_data_trade(LAST["o"])
    dispatcher._on_user_data_trade(FIRST["o"])  # a late repeat does not reopen it
    found = manager.exit_rp("algo-1", side_key="BTCUSDT_LONG")
    assert found is not None
    assert found[0] == pytest.approx(-3.1)
    assert found[3] == ["11", "12", "13"]


def _leg_trade(t: int, qty: str, done: str, status: str) -> dict[str, Any]:
    return {
        "s": SYMBOL, "i": 9001, "S": "SELL", "o": "MARKET", "R": True, "ps": "LONG",
        "X": status, "t": t, "l": qty, "z": done, "L": "3.6", "ap": "3.6",
        "n": "0.05", "N": "USDT", "rp": "-10",
    }  # fmt: skip


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("trades", "trade_ids", "fee"),
    [
        (
            [
                _leg_trade(31, "40.0", "40.0", "PARTIALLY_FILLED"),
                _leg_trade(32, "42.8", "82.8", "FILLED"),
            ],
            ["31", "32"],
            0.10,
        ),
        ([_leg_trade(31, "40.0", "40.0", "PARTIALLY_FILLED")], None, None),
        ([_leg_trade(32, "42.8", "82.8", "FILLED")], None, None),
        ([], None, None),
    ],
    ids=["complete", "last-trade-not-seen-yet", "first-trade-lost", "no-stream"],
)
async def test_fetched_oco_exit_publishes_trade_ids_and_fee_only_when_complete(
    oco: OCOManager,  # noqa: F811
    client,  # noqa: F811
    clean_strategy_positions,  # noqa: F811
    trades,
    trade_ids,
    fee,
):
    sl_id, tp_id = _row_and_fill_leg(client)
    assert await oco.reconcile_from_exchange() == 1
    clean_strategy_positions["spid-dot"] = _strategy_row(tp_id, sl_id)
    for trade in trades:
        getattr(oco, "note_exit_trade", lambda _order: None)(trade)
    fetched = {"orderId": 9001, "avgPrice": "3.6", "executedQty": "82.8"}
    close = AsyncMock(return_value={"decision_id": "d1", "side": "LONG"})
    with (
        patch.object(strategy_position_manager, "close_strategy_position", close),
        patch.object(oco, "_fetch_oco_exit_details", return_value=fetched),
        patch("tradeengine.dispatcher.execution_event_publisher") as pub,
    ):
        pub.publish = AsyncMock(return_value=True)
        client.fill_leg(sl_id, 0.0)
        await oco._monitor_iteration()

    sent = pub.publish.await_args.kwargs
    assert sent["idempotency_key"] == "exit_fill:9001"
    assert sent["extra"]["pnl"] is not None
    assert sent["extra"]["trade_ids"] == trade_ids
    assert sent["extra"]["fee"] == (None if fee is None else pytest.approx(fee))
