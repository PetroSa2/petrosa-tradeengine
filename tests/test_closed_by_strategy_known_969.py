"""A close names the strategy of the row, never "unknown" when the row knows better (#969).

Rows have the shape of live `positions` documents; FakeStore follows data-manager's position routes.
"""

from __future__ import annotations

import asyncio
from contextlib import ExitStack
from datetime import UTC, datetime
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from shared.position_identity import without_identity_downgrade
from tests.test_identity_never_downgraded_967 import (
    REAL,
    FakeStore,
    _client,
    _manager,
    _row,
)
from tradeengine.dispatcher import Dispatcher, OCOManager
from tradeengine.services.data_manager_client import APIError
from tradeengine.services.persist_retry_queue import PersistRetryQueue
from tradeengine.strategy_position_manager import strategy_position_manager

OWNER = REAL["strategy_id"]


class Events:
    def __init__(self) -> None:
        self.sent: list[dict[str, Any]] = []

    async def publish(self, **event: Any) -> None:
        self.sent.append(event)

    def one(self, event_type: str) -> dict[str, Any]:
        (event,) = [e for e in self.sent if e["event_type"] == event_type]
        return event


@pytest.fixture
def events() -> Any:
    seen = Events()
    with patch(
        "tradeengine.position_manager.execution_event_publisher.publish", seen.publish
    ):
        yield seen


def _use(store: FakeStore) -> Any:
    client = _client(store)
    stack = ExitStack()
    stack.enter_context(patch("tradeengine.position_manager.position_client", client))
    stack.enter_context(patch.object(client, "update_daily_pnl", AsyncMock()))
    return stack


async def _close(manager: Any, quantity: float = 0.002, **changes: Any) -> Any:
    return await manager.record_position_close(
        "p1",
        88000.0,
        quantity,
        "exit-1",
        datetime.now(UTC),
        "take_profit",
        **changes,
    )


def _oco(store: FakeStore, details: Any = None) -> tuple[Any, dict[str, Any]]:
    """An OCO pair whose strategy position the engine no longer has in memory."""
    oco: Any = OCOManager(MagicMock(), MagicMock())
    oco._fetch_oco_exit_details = MagicMock(
        return_value=details
        or {"avgPrice": "88000.0", "executedQty": "0.002", "trade_id": "801"}
    )
    pair = {
        "position_id": "p1",
        "strategy_position_id": "sp-gone",
        "entry_price": 87650.1,
        "quantity": 0.002,
        "sl_order_id": "4000001",
        "tp_order_id": "4000002",
        "symbol": "BTCUSDT",
        "position_side": "LONG",
        "status": "active",
        "surviving_leg_gone": True,
    }
    return oco, pair


async def _oco_close(oco: Any, pair: dict[str, Any], manager: Any) -> None:
    closed = AsyncMock(return_value={"side": "LONG", "decision_id": "dec-1"})
    with patch.object(strategy_position_manager, "close_strategy_position", closed):
        await oco._close_position_on_oco_completion(
            position_id="p1",
            filled_order_id="4000002",
            close_reason="take_profit",
            oco_info=pair,
            dispatcher=SimpleNamespace(position_manager=manager),
        )


@pytest.mark.asyncio
@pytest.mark.parametrize("closer", [None, "", "unknown"])
@pytest.mark.parametrize(("quantity", "status"), [(0.002, "closed"), (0.001, "open")])
async def test_unknown_closer_becomes_the_strategy_of_the_record(
    events: Events, closer: str | None, quantity: float, status: str
) -> None:
    store = FakeStore(_row(**REAL))
    with _use(store):
        await _close(_manager(_row(**REAL)), quantity, closed_by_strategy_id=closer)
    assert store.docs["p1"]["status"] == status
    assert store.docs["p1"]["closed_by_strategy_id"] == OWNER
    assert store.reads == 0


@pytest.mark.asyncio
@pytest.mark.parametrize("closer", [None, "unknown"])
async def test_stale_unknown_record_takes_the_strategy_of_the_stored_row(
    events: Events, closer: str | None
) -> None:
    store = FakeStore(_row(**REAL))
    manager = _manager(_row())
    with _use(store):
        returned = await _close(manager, closed_by_strategy_id=closer)
    assert store.docs["p1"]["strategy_id"] == OWNER
    assert store.docs["p1"]["closed_by_strategy_id"] == OWNER
    assert returned["closed_by_strategy_id"] == OWNER
    assert events.one("position_closed")["strategy_id"] == OWNER
    assert manager.position_records["p1"]["strategy_id"] == OWNER
    assert store.reads == 1


@pytest.mark.asyncio
async def test_unknown_close_never_replaces_a_stored_closer(events: Events) -> None:
    """Neither memory nor the row knows the owner, but an earlier partial close named its closer."""
    store = FakeStore(_row(closed_by_strategy_id="hedge_netting"))
    with _use(store):
        await _close(_manager(_row()), closed_by_strategy_id="unknown")
    assert store.docs["p1"]["status"] == "closed"
    assert store.docs["p1"]["closed_by_strategy_id"] == "hedge_netting"


@pytest.mark.asyncio
async def test_queued_unknown_closer_keeps_the_stored_one() -> None:
    store = FakeStore(_row(**REAL, closed_by_strategy_id=OWNER))
    queue = PersistRetryQueue()
    queue.configure_durable(
        client=None, store=_client(store), is_leader=lambda: True, owner="pod"
    )
    payload = {"data": {"status": "closed", "closed_by_strategy_id": "unknown"}}
    await queue._apply_durable("update_position", "p1", payload)
    assert store.docs["p1"]["status"] == "closed"
    assert store.docs["p1"]["closed_by_strategy_id"] == OWNER


@pytest.mark.asyncio
@pytest.mark.parametrize("failure", ["error", "hang"])
async def test_unreadable_row_still_closes_and_writes_no_unknown(
    events: Events, failure: str
) -> None:
    store = FakeStore(_row(**REAL, closed_by_strategy_id=OWNER))
    store.hang = failure == "hang"
    if failure == "error":
        store.read_error = APIError("down", status_code=503)
    with (
        _use(store),
        patch("shared.trading_store_client._IDENTITY_READ_SECONDS", 0.05),
    ):
        await _close(_manager(_row()), closed_by_strategy_id="unknown")
    assert store.docs["p1"]["status"] == "closed"
    assert store.docs["p1"]["exit_price"] == 88000.0
    assert store.docs["p1"]["closed_by_strategy_id"] == OWNER
    assert store.reads == 1


@pytest.mark.asyncio
async def test_cleanup_close_names_the_strategy_of_the_row(events: Events) -> None:
    """The exchange close result carries no strategy at all."""
    store = FakeStore(_row(**REAL))
    exchange = AsyncMock()
    exchange.execute = AsyncMock(
        return_value={
            "status": "FILLED",
            "order_id": "exit-1",
            "fill_price": 88000.0,
            "amount": 0.002,
        }
    )
    dispatcher: Any = Dispatcher(exchange=exchange)
    dispatcher.oco_manager.active_oco_pairs = {}
    dispatcher.position_manager = _manager(_row(**REAL))
    dispatcher._exchange_position_presence = AsyncMock(return_value=True)
    dispatcher._fetch_binance_position_qty = AsyncMock(return_value=0.002)
    dispatcher._reconcile_close_residual = AsyncMock()
    dispatcher._request_leg_sync = MagicMock()
    with _use(store):
        result = await dispatcher.close_position_with_cleanup(
            "p1", "BTCUSDT", "LONG", 0.002, "manual"
        )
    assert result["status"] == "success"
    assert store.docs["p1"]["status"] == "closed"
    assert store.docs["p1"]["closed_by_strategy_id"] == OWNER


@pytest.mark.asyncio
@pytest.mark.parametrize("record_strategy", ["unknown", OWNER])
async def test_oco_close_without_a_strategy_position_uses_the_row(
    events: Events, record_strategy: str
) -> None:
    store = FakeStore(_row(**REAL))
    oco, pair = _oco(store)
    with _use(store):
        await _oco_close(oco, pair, _manager(_row(strategy_id=record_strategy)))
    filled = events.one("filled")
    assert filled["extra"]["closed_by_strategy_id"] == OWNER
    assert filled["strategy_id"] == OWNER
    assert events.one("position_closed")["strategy_id"] == OWNER
    assert store.docs["p1"]["closed_by_strategy_id"] == OWNER
    assert store.reads == (1 if record_strategy == "unknown" else 0)


@pytest.mark.asyncio
async def test_oco_close_with_an_unreadable_row_says_nothing_and_completes(
    events: Events,
) -> None:
    store = FakeStore(_row(**REAL, closed_by_strategy_id=OWNER))
    store.read_error = APIError("down", status_code=503)
    oco, pair = _oco(store)
    with _use(store):
        await _oco_close(oco, pair, _manager(_row()))
    assert events.one("filled")["extra"]["closed_by_strategy_id"] is None
    assert store.docs["p1"]["status"] == "closed"
    assert store.docs["p1"]["closed_by_strategy_id"] == OWNER
    assert pair["status"] == "completed"


# Behaviour that must stay as it is.


@pytest.mark.asyncio
async def test_two_reports_of_one_fill_during_the_row_read_book_it_once(
    events: Events,
) -> None:
    store = FakeStore(_row(**REAL))
    manager = _manager(_row())
    read = store.request

    async def slow_read(method: str, url: str, **kwargs: Any) -> dict[str, Any]:
        if method == "GET":
            await asyncio.sleep(0.02)
        return await read(method, url, **kwargs)

    store.request = slow_read  # type: ignore[method-assign]
    with _use(store):
        results = await asyncio.gather(_close(manager), _close(manager))
    assert [r is None for r in results] == [False, True]
    assert manager.daily_pnl == pytest.approx((88000.0 - 87650.1) * 0.002)
    assert len(events.sent) == 1


@pytest.mark.asyncio
async def test_a_real_closer_that_is_not_the_owner_is_kept(events: Events) -> None:
    store = FakeStore(_row(**REAL))
    with _use(store):
        await _close(_manager(_row()), closed_by_strategy_id="hedge_netting")
    assert store.docs["p1"]["closed_by_strategy_id"] == "hedge_netting"
    assert store.docs["p1"]["strategy_id"] == OWNER


@pytest.mark.asyncio
async def test_a_row_nobody_can_name_still_closes_as_unknown(events: Events) -> None:
    store = FakeStore(_row())
    with _use(store):
        await _close(_manager(_row()))
    assert store.docs["p1"]["status"] == "closed"
    assert store.docs["p1"]["closed_by_strategy_id"] == "unknown"


def test_guard_compares_the_closer_with_the_stored_closer() -> None:
    fields = {"closed_by_strategy_id": "unknown", "quantity": 1}
    assert without_identity_downgrade(fields, {"closed_by_strategy_id": OWNER}) == {
        "quantity": 1
    }
    assert without_identity_downgrade(fields, {}) == fields
