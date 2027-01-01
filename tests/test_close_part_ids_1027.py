"""te#1027: each part of a close is published once per module, with its own id and its own P&L."""

from __future__ import annotations

import itertools
import json
from collections.abc import Iterator
from datetime import UTC, datetime
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from tradeengine.position_manager import PositionManager
from tradeengine.services import execution_event_publisher as events
from tradeengine.strategy_position_manager import StrategyPositionManager

ENTRY = datetime(2026, 12, 31, 10, 0, tzinfo=UTC)
ORDER = "701"


class Engine:
    """Both real managers on one position of 1.0 at 100, and the messages they really send."""

    def __init__(self) -> None:
        self.nats = MagicMock(publish=AsyncMock())
        self.rows = PositionManager()
        self.rows.position_records["P"] = {
            "position_id": "P",  # a stored row has no client_order_id
            "strategy_id": "s1",
            "symbol": "BTCUSDT",
            "position_side": "LONG",
            "quantity": 1.0,
            "entry_quantity": 1.0,
            "entry_price": 100.0,
            "entry_time": ENTRY,
            "entry_order_id": "entry-1",
            "status": "open",
        }
        self.strategies = StrategyPositionManager()
        # As reloaded after a restart: no position_id.
        self.strategies.strategy_positions["SP"] = {
            "strategy_position_id": "SP",
            "client_order_id": "cio-1",
            "strategy_id": "s1",
            "symbol": "BTCUSDT",
            "side": "LONG",
            "entry_quantity": 1.0,
            "entry_price": 100.0,
            "entry_order_id": "entry-1",
            "status": "open",
            "exchange_position_key": "BTCUSDT_LONG",
        }

    async def row(
        self, trade_id: str | None, qty: float = 0.5, order: str = ORDER
    ) -> None:
        await self.rows.record_position_close(
            "P", 110.0, qty, order, ENTRY, "manual", trade_id=trade_id
        )

    async def strategy(
        self, trade_id: str | None, qty: float = 0.5, order: str = ORDER
    ) -> None:
        await self.strategies.close_strategy_position(
            "SP", 110.0, qty, "manual", exit_order_id=order, trade_id=trade_id
        )

    def sent(self, copy: str) -> list[dict[str, Any]]:
        bodies = [json.loads(c.args[1]) for c in self.nats.publish.await_args_list]
        return [b for b in bodies if ("pnl_from_exchange" in b) == (copy == "row")]


@pytest.fixture
def engine() -> Iterator[Engine]:
    e = Engine()
    publisher = events.execution_event_publisher
    client = MagicMock(
        update_position=AsyncMock(return_value=MagicMock(ok=True, status_code=200))
    )
    with (
        patch.object(publisher, "_ensure_connected", AsyncMock(return_value=e.nats)),
        patch.object(publisher, "_published_idempotency_keys", set()),
        patch.dict(events._close_part_ids, clear=True),
        patch("tradeengine.position_manager.position_client", client),
        patch.object(e.rows, "_apply_to_ledger", AsyncMock(return_value=False)),
        patch.object(e.strategies, "_update_strategy_position_closure", AsyncMock()),
        patch.object(e.strategies, "_close_contribution", AsyncMock()),
        patch.object(e.strategies, "_reduce_exchange_position", AsyncMock()),
    ):
        yield e


@pytest.mark.asyncio
async def test_two_parts_of_one_order_are_two_events_per_module(engine: Engine) -> None:
    for trade_id in ("11", "12"):
        await engine.row(trade_id)
        await engine.strategy(trade_id)
    for copy in ("row", "strategy"):
        sent = engine.sent(copy)
        assert [b["trade_id"] for b in sent] == ["11", "12"]
        assert len({b["idempotency_key"] for b in sent}) == 2
        assert [float(b["pnl"]) for b in sent] == [5.0, 5.0]  # 10.0 in all
        assert [float(b["closed_quantity"]) for b in sent] == [0.5, 0.5]


@pytest.mark.asyncio
async def test_a_part_reported_twice_is_published_once(engine: Engine) -> None:
    # the user-data stream knows the trade, the order poll does not
    await engine.strategy("11")
    await engine.strategy("11")
    await engine.strategy(None)
    await engine.row("11")
    await engine.row("11")
    await engine.row(None)
    assert [b["trade_id"] for b in engine.sent("row")] == ["11"]
    assert [b["trade_id"] for b in engine.sent("strategy")] == ["11"]


@pytest.mark.asyncio
async def test_a_close_without_a_trade_id_keeps_payload_and_key(engine: Engine) -> None:
    await engine.row(None, order="700")
    await engine.row(None)
    await engine.strategy(None)
    first, second = engine.sent("row")
    (strategy,) = engine.sent("strategy")
    assert (first["pnl"], second["pnl"]) == (5.0, 10.0)  # the running total of the row
    assert second["idempotency_key"] == "position_closed:701:P"
    assert strategy["idempotency_key"] == "position_closed:701:cio-1"
    common = {
        "decision_id", "strategy_id", "order_id", "event_type", "timestamp", "reason",
        "client_order_id", "idempotency_key", "position_id", "entry_order_id",
        "closed_quantity", "remaining_quantity", "exit_price", "exit_time", "actor",
        "exit_order_id", "pnl_basis", "pnl", "fee",
    }  # fmt: skip
    assert set(strategy) == common | {"strategy_position_id"}
    assert set(second) == common | {
        "pnl_from_exchange",
        "closure_reason",
        "candidate_fills",
    }


ONE_SIDED_IDS = pytest.mark.parametrize(
    ("row_id", "strategy_id"),
    [
        ("pro_rata:P:701", "12"),  # open_row_reconciler, a shared close
        ("11,12", "12"),  # open_row_reconciler, every trade of the order
        ("12", None),  # the stream saw the trade, the poll did not
        (None, "12"),  # exit_now: only the strategy row read the trades
    ],
)


async def _both(
    engine: Engine,
    row_id: str | None,
    strategy_id: str | None,
    qty: float,
    row_first: bool,
    restart: bool = False,
) -> tuple[dict[str, Any], dict[str, Any]]:
    steps = [engine.row(row_id, qty), engine.strategy(strategy_id, qty)]
    first, second = steps if row_first else reversed(steps)
    await first
    if restart:
        events._close_part_ids.clear()
    await second
    (row,), (strategy,) = engine.sent("row"), engine.sent("strategy")
    return row, strategy


@pytest.mark.asyncio
@pytest.mark.parametrize("restart", [True, False])
@pytest.mark.parametrize("row_first", [True, False])
@ONE_SIDED_IDS
async def test_a_position_closed_in_one_piece_has_no_part_id(
    engine: Engine,
    row_id: str | None,
    strategy_id: str | None,
    row_first: bool,
    restart: bool,
) -> None:
    row, strategy = await _both(engine, row_id, strategy_id, 1.0, row_first, restart)
    assert "trade_id" not in row and "trade_id" not in strategy
    assert row["idempotency_key"] == "position_closed:701:P"
    assert row["pnl"] == float(strategy["pnl"]) == 10.0


@pytest.mark.asyncio
@pytest.mark.parametrize("row_first", [True, False])
@ONE_SIDED_IDS
async def test_both_copies_of_one_part_have_one_id(
    engine: Engine, row_id: str | None, strategy_id: str | None, row_first: bool
) -> None:
    row, strategy = await _both(engine, row_id, strategy_id, 0.5, row_first)
    assert row.get("trade_id") == strategy.get("trade_id")
    assert row.get("trade_id") in (None, "12")
    assert row["pnl"] == float(strategy["pnl"]) == 5.0


@pytest.mark.asyncio
async def test_parts_after_a_copy_without_an_id_are_still_published(
    engine: Engine,
) -> None:
    await engine.row("pro_rata:P:701", 1.0)
    await engine.strategy("11")
    await engine.strategy("12")
    assert [b.get("trade_id") for b in engine.sent("strategy")] == [None, "12"]


@pytest.mark.asyncio
async def test_a_part_without_an_id_takes_the_id_of_the_same_part(
    engine: Engine,
) -> None:
    await engine.row("11", 0.4)
    await engine.row("12", 0.6)
    await engine.strategy(None, 0.4)
    assert [b["trade_id"] for b in engine.sent("row")] == ["11", "12"]
    assert [b["trade_id"] for b in engine.sent("strategy")] == ["11"]


@pytest.mark.asyncio
@pytest.mark.parametrize("copy", ["row", "strategy"])
async def test_a_part_reported_again_with_its_id_is_published_once(
    engine: Engine, copy: str
) -> None:
    report = getattr(engine, copy)
    await report(None, 0.4)  # the order poll
    await report("12", 0.4)  # the user-data stream, the same part
    assert [b.get("trade_id") for b in engine.sent(copy)] == [None]


def test_positions_closed_by_one_order_do_not_share_ids() -> None:
    with patch.dict(events._close_part_ids, clear=True):
        ids = [
            events.close_part_id("strategy", ORDER, position, trade_id)
            for position, trade_id in (("P1", None), ("P2", "11"), ("P2", "12"))
        ]
    assert ids == [None, "11", "12"]


@pytest.mark.asyncio
@pytest.mark.parametrize("order", list(itertools.permutations(["whole", "11", "12"])))
async def test_a_row_closed_whole_shares_the_id_of_one_part(
    engine: Engine, order: tuple[str, ...]
) -> None:
    """The row closes in one piece without an id, the strategy position in two parts (an exit_now reply without fills)."""
    for step in order:
        if step == "whole":
            await engine.row(None, 1.0)
        else:
            await engine.strategy(step, {"11": 0.4, "12": 0.6}[step])
    (row,) = engine.sent("row")
    parts = engine.sent("strategy")
    part_ids = [b.get("trade_id") for b in parts]
    assert row["pnl"] == 10.0
    assert sum(float(b["pnl"]) for b in parts) == pytest.approx(10.0)
    assert len({b["idempotency_key"] for b in parts}) == len(set(part_ids)) == 2
    assert row.get("trade_id") == part_ids[0]
