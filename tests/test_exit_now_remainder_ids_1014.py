"""petrosa-tradeengine#1014: the client ids of sent remainder closes are kept on the row and read after a restart."""

from __future__ import annotations

from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from shared.mysql_client import DataManagerPositionClient
from tests.test_cio_exit_now_by_position_1001 import (  # noqa: F401
    _exit_with_pub,
    dispatcher,
    lookup,
    no_hold,
)
from tradeengine.dispatcher import cio_exit_client_order_id as cid
from tradeengine.strategy_position_manager import StrategyPositionManager


def _row(**kw) -> dict:
    """A partially closed row as data-manager returns it after a restart (no in-memory state)."""
    base = {
        "strategy_position_id": "sp-a",
        "position_id": "pos-a",
        "client_order_id": "cid-a",
        "strategy_id": "spread_liquidity",
        "symbol": "BTCUSDT",
        "side": "SHORT",
        "entry_quantity": 1.0,
        "exit_quantity": 0.5,
        "status": "partially_closed",
        "exchange_position_key": "BTCUSDT_SHORT",
    }
    base.update(kw)
    return base


def _exchange_knows(dispatcher: Any, orders: dict[str, dict]) -> None:
    dispatcher.exchange.get_order_by_client_id = AsyncMock(
        side_effect=lambda _s, c: orders.get(c)
    )


async def _exit(d: Any, row: dict, store: AsyncMock):
    with (
        patch("tradeengine.dispatcher.strategy_position_manager") as spm,
        patch("tradeengine.dispatcher.execution_event_publisher") as pub,
    ):
        spm.get_strategy_positions_by_strategy.return_value = [row]
        spm.close_strategy_position = AsyncMock(return_value={})
        spm.store_exit_client_order_ids = store
        pub.publish = AsyncMock(return_value=True)
        return await d.handle_cio_position_lifecycle_action(
            action="exit_now",
            strategy_id="spread_liquidity",
            decision_payload={"position_id": "pos-a"},
        )


@pytest.mark.asyncio
@pytest.mark.parametrize("status", ["NEW", "PARTIALLY_FILLED"])
async def test_after_a_restart_a_working_remainder_is_found_and_no_second_one_is_sent(
    dispatcher: Any, no_hold: None, status: str
) -> None:
    # fresh dispatcher (no memory); R1 (id of 0.4 booked) is still working, 0.1 of it is booked
    row = _row(exit_quantity=0.5, exit_client_order_ids=[cid("sp-a", 0.4)])
    _exchange_knows(
        dispatcher,
        {
            cid("sp-a", 0.4): {
                "order_id": "r1",
                "status": status,
                "executed_qty": "0.1",
                "avg_price": "50000",
            }
        },
    )
    store = AsyncMock(return_value=True)
    await _exit(dispatcher, row, store)
    dispatcher.close_position_with_cleanup.assert_not_awaited()
    store.assert_not_awaited()


@pytest.mark.asyncio
async def test_a_remainder_id_is_stored_before_the_order_and_appended_to_the_earlier_ones(
    dispatcher: Any, no_hold: None
) -> None:
    row = _row(exit_quantity=0.5, exit_client_order_ids=[cid("sp-a", 0.4)])
    _exchange_knows(dispatcher, {})
    order_of_events: list[str] = []

    async def stored(*_a: Any) -> bool:
        order_of_events.append("store")
        return True

    async def sent(**_kw: Any) -> dict[str, Any]:
        order_of_events.append("send")
        return {
            "position_closed": True,
            "close_result": {
                "order_id": "o3",
                "status": "FILLED",
                "executed_qty": "0.5",
            },
            "status": "success",
        }

    store = AsyncMock(side_effect=stored)
    dispatcher.close_position_with_cleanup = AsyncMock(side_effect=sent)
    await _exit(dispatcher, row, store)
    store.assert_awaited_once_with("sp-a", [cid("sp-a", 0.4), cid("sp-a", 0.5)])
    assert order_of_events == ["store", "send"]
    assert row["exit_client_order_ids"] == [cid("sp-a", 0.4), cid("sp-a", 0.5)]


@pytest.mark.asyncio
async def test_an_id_that_cannot_be_stored_sends_no_order(
    dispatcher: Any, no_hold: None
) -> None:
    row = _row()
    _exchange_knows(dispatcher, {})
    result = await _exit(dispatcher, row, AsyncMock(return_value=False))
    dispatcher.close_position_with_cleanup.assert_not_awaited()
    assert result["details"][0]["status"] == "remainder_id_not_stored"
    assert "exit_client_order_ids" not in row


@pytest.mark.asyncio
async def test_the_first_close_stores_nothing(
    dispatcher: Any, lookup: AsyncMock
) -> None:
    row = _row(status="open")
    del row["exit_quantity"]
    store = AsyncMock(return_value=True)
    await _exit(dispatcher, row, store)
    store.assert_not_awaited()
    assert dispatcher.close_position_with_cleanup.await_count == 1


def _store(client: MagicMock, stored: Any, ok: bool = True) -> AsyncMock:
    """data-manager with one stored row whose id list is ``stored``; returns the update mock."""
    client.list_strategy_positions = AsyncMock(
        return_value=[{"strategy_position_id": "sp-a", "exit_client_order_ids": stored}]
    )
    client.update_strategy_position = AsyncMock(return_value=MagicMock(ok=ok))
    return client.update_strategy_position


@pytest.mark.asyncio
@pytest.mark.parametrize("ok", [True, False])
async def test_the_manager_writes_the_ids_and_reports_the_result(ok: bool) -> None:
    with patch("tradeengine.strategy_position_manager.position_client") as client:
        update = _store(client, None, ok)
        stored = await StrategyPositionManager().store_exit_client_order_ids(
            "sp-a", ["x", "y"]
        )
    assert stored is ok
    client.list_strategy_positions.assert_awaited_once_with(
        {"strategy_position_id": "sp-a"}
    )
    update.assert_awaited_once_with("sp-a", {"exit_client_order_ids": ["x", "y"]})


@pytest.mark.asyncio
@pytest.mark.parametrize("stored", [["x", "other"], '["x", "other"]'])
async def test_a_stale_row_keeps_the_ids_another_replica_stored_1017(
    stored: Any,
) -> None:
    with patch("tradeengine.strategy_position_manager.position_client") as client:
        update = _store(client, stored)
        assert await StrategyPositionManager().store_exit_client_order_ids(
            "sp-a", ["x", "mine"]
        )
    update.assert_awaited_once_with(
        "sp-a", {"exit_client_order_ids": ["x", "other", "mine"]}
    )


@pytest.mark.asyncio
async def test_ids_that_are_already_stored_are_not_written_again_1017() -> None:
    # data-manager counts modified rows: an unchanged write reports 0 and would read as "not stored"
    with patch("tradeengine.strategy_position_manager.position_client") as client:
        update = _store(client, ["x", "mine"], ok=False)
        assert await StrategyPositionManager().store_exit_client_order_ids(
            "sp-a", ["mine"]
        )
    update.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "read", [AsyncMock(side_effect=RuntimeError("down")), AsyncMock(return_value=[])]
)
async def test_a_stored_row_that_cannot_be_read_writes_nothing_1017(
    read: AsyncMock,
) -> None:
    with patch("tradeengine.strategy_position_manager.position_client") as client:
        update = _store(client, None)
        client.list_strategy_positions = read
        assert not await StrategyPositionManager().store_exit_client_order_ids(
            "sp-a", ["x"]
        )
    update.assert_not_awaited()


@pytest.mark.asyncio
async def test_a_close_write_leaves_the_stored_ids_alone_1017() -> None:
    row = _row(exit_client_order_ids=["x"])
    with patch("tradeengine.strategy_position_manager.position_client") as client:
        update = _store(client, ["x", "other"])
        await StrategyPositionManager()._update_strategy_position_closure("sp-a", row)
    written = update.await_args.args[1]
    assert "exit_client_order_ids" not in written
    assert written["exit_quantity"] == 0.5
    assert row["exit_client_order_ids"] == ["x"]  # the row in memory is not changed


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("value", "kept"),
    [
        ('["r1", "r2"]', ["r1", "r2"]),
        ("r1", []),
        ('"r1"', []),
        ('{"r1": 1}', []),
        ({"r1": 1}, []),
        (7, []),
        (["r1", None, "", 7], ["r1"]),
    ],
)
async def test_a_reloaded_id_value_is_a_list_or_json_text_of_one_1017(
    dispatcher: Any, no_hold: None, value: Any, kept: list[str]
) -> None:
    row = _row(exit_client_order_ids=value)
    _exchange_knows(dispatcher, {})
    store = AsyncMock(return_value=True)
    await _exit(dispatcher, row, store)
    asked = {
        c.args[1] for c in dispatcher.exchange.get_order_by_client_id.await_args_list
    }
    assert asked == {cid("sp-a"), cid("sp-a", 0.5), *kept}
    store.assert_awaited_once_with("sp-a", [*kept, cid("sp-a", 0.5)])


@pytest.mark.asyncio
async def test_the_manager_reports_a_raising_store_as_not_stored() -> None:
    with patch("tradeengine.strategy_position_manager.position_client") as client:
        _store(client, None)
        client.update_strategy_position = AsyncMock(side_effect=RuntimeError("down"))
        assert not await StrategyPositionManager().store_exit_client_order_ids(
            "sp-a", ["x"]
        )


def test_the_field_is_kept_when_a_row_is_written() -> None:
    kept = DataManagerPositionClient._columns(
        {"exit_client_order_ids": ["x"], "junk": 1},
        DataManagerPositionClient._STRATEGY_POSITION_COLUMNS,
    )
    assert kept == {"exit_client_order_ids": ["x"]}
