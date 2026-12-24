"""A position write never puts strategy_id "unknown" or an empty decision_id over a real value.

The rows below have the shape of live `positions` documents. The store stand-in follows data-manager: a PATCH drops
nulls and touches open rows only, the generic upsert is a plain $set (nulls included), both leave other fields alone.
"""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, patch

import pytest

from shared.mysql_client import DataManagerPositionClient
from shared.position_identity import without_identity_downgrade
from shared.trading_store_client import TradingStoreClient
from tradeengine.position_manager import PositionManager
from tradeengine.services import persist_retry_queue as prq
from tradeengine.services.data_manager_client import APIError
from tradeengine.services.persist_retry_queue import PendingWrite, PersistRetryQueue

REAL = {"strategy_id": "ema_alignment_bullish", "decision_id": "dec-1"}


def _row(**changes: Any) -> dict[str, Any]:
    return {
        "position_id": "p1",
        "exchange": "binance",
        "symbol": "BTCUSDT",
        "position_side": "LONG",
        "entry_price": 87650.1,
        "quantity": 0.002,
        "entry_time": "2026-12-23T22:05:11.120000+00:00",
        "stop_loss": 86700.0,
        "take_profit": 89400.0,
        "status": "open",
        "metadata": {"timeframe": "15m", "confidence": 0.71},
        "exchange_position_id": None,
        "entry_order_id": "16906815077",
        "entry_trade_ids": ["701"],
        "stop_loss_order_id": "4000001",
        "take_profit_order_id": "4000002",
        "commission_asset": "USDT",
        "commission_total": 0.07,
        "entry_commission": 0.07,
        "fee_status": "known",
        "strategy_id": "unknown",
        **changes,
    }


class FakeStore:
    """The position routes of data-manager that the engine writes through."""

    def __init__(self, *rows: dict[str, Any]) -> None:
        self.docs = {row["position_id"]: dict(row) for row in rows}
        self.reads = 0
        self.read_error: Exception | None = None
        self.hang = False

    async def request(
        self,
        method: str,
        url: str,
        *,
        params: Any = None,
        json: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        position_id = url.rsplit("/", 1)[-1]
        doc = self.docs.get(position_id)
        if method == "GET":
            self.reads += 1
            if self.hang:
                await asyncio.sleep(30)
            if self.read_error is not None:
                raise self.read_error
            if doc is None:
                raise APIError("missing", status_code=404)
            return {**doc, "version": 7} if params else dict(doc)
        if doc is None or doc["status"] != "open":
            raise APIError("open position not found", status_code=404)
        doc.update({k: v for k, v in (json or {}).items() if v is not None})
        return {"position_id": position_id}

    async def upsert_one(
        self, *, database: str, collection: str, filter: Any, record: Any
    ) -> dict[str, Any]:
        existed = filter["position_id"] in self.docs
        self.docs.setdefault(filter["position_id"], {}).update(record)
        return {"updated_count": 1, "upserted": not existed}


def _client(store: Any) -> Any:
    client: Any = TradingStoreClient()
    client.data_manager_client = SimpleNamespace(_client=store)
    client._legacy_override = lambda _name: None
    return client


def _manager(record: dict[str, Any]) -> Any:
    manager: Any = PositionManager()
    manager.position_records = {record["position_id"]: record}
    manager._seed_ledger(datetime.now(UTC).date().isoformat(), 0)
    return manager


def _identity(store: FakeStore, position_id: str = "p1") -> dict[str, Any]:
    doc = store.docs[position_id]
    return {key: doc.get(key) for key in REAL}


async def _close(manager: Any, client: Any, quantity: float = 0.002) -> None:
    with (
        patch("tradeengine.position_manager.position_client", client),
        patch.object(client, "update_daily_pnl", AsyncMock()),
        patch(
            "tradeengine.position_manager.execution_event_publisher.publish",
            AsyncMock(),
        ),
    ):
        await manager.record_position_close(
            "p1", 88000.0, quantity, "exit-1", datetime.now(UTC), "take_profit"
        )


@pytest.mark.asyncio
@pytest.mark.parametrize(("quantity", "status"), [(0.002, "closed"), (0.001, "open")])
async def test_close_with_a_stale_unknown_record_keeps_the_repaired_row(
    quantity, status
):
    """The engine loaded the row as unknown, the row was repaired, then the position closed."""
    store = FakeStore(_row(**REAL))
    await _close(_manager(_row()), _client(store), quantity)
    assert store.docs["p1"]["status"] == status
    assert store.docs["p1"]["exit_price"] == 88000.0
    assert _identity(store) == REAL


@pytest.mark.asyncio
async def test_close_of_a_record_without_a_strategy_keeps_the_row():
    record = _row()
    del record["strategy_id"]
    store = FakeStore(_row(**REAL))
    await _close(_manager(record), _client(store))
    assert store.docs["p1"]["status"] == "closed"
    assert _identity(store) == REAL


@pytest.mark.asyncio
async def test_inline_close_snapshot_without_a_strategy_keeps_the_row():
    store = FakeStore(_row(**REAL))
    client = _client(store)
    manager = _manager(_row(position_id="other"))
    with (
        patch("tradeengine.position_manager.position_client", client),
        patch.object(client, "update_daily_pnl", AsyncMock()),
        patch(
            "tradeengine.position_manager.execution_event_publisher.publish",
            AsyncMock(),
        ),
    ):
        await manager.close_position_record(
            "p1",
            {
                "symbol": "BTCUSDT",
                "position_side": "LONG",
                "entry_price": 87650.1,
                "quantity": 0.002,
                "exit_price": 88000.0,
                "order_id": "exit-1",
            },
        )
    assert store.docs["p1"]["status"] == "closed"
    assert _identity(store) == REAL


@pytest.mark.asyncio
async def test_position_record_without_a_strategy_keeps_the_row_the_fill_wrote():
    store = FakeStore(_row(**REAL))
    order: Any = SimpleNamespace(
        position_id="p1",
        order_id="o1",
        symbol="BTCUSDT",
        position_side="LONG",
        exchange="binance",
        amount=0.002,
        target_price=87650.1,
        stop_loss=86700.0,
        take_profit=89400.0,
        strategy_metadata={},
    )
    manager = _manager(_row(position_id="other"))
    with patch("tradeengine.position_manager.position_client", _client(store)):
        await manager.create_position_record(
            order, {"order_id": "16906815077", "fill_price": 87650.1, "amount": 0.002}
        )
    assert store.docs["p1"]["stop_loss"] == 86700.0
    assert _identity(store) == REAL


@pytest.mark.asyncio
@pytest.mark.parametrize("empty", [None, "", "unknown"])
async def test_upsert_with_an_empty_identity_keeps_the_row(empty):
    store = FakeStore(_row(**REAL))
    result = await _client(store).upsert_position(
        _row(strategy_id=empty, decision_id=empty, quantity=0.003)
    )
    assert result.ok
    assert store.docs["p1"]["quantity"] == 0.003
    assert _identity(store) == REAL


@pytest.mark.asyncio
async def test_queued_close_replayed_after_the_repair_keeps_the_row():
    """Durable replay: the write was queued as unknown before the row was repaired."""
    store = FakeStore(_row(**REAL))
    queue = PersistRetryQueue()
    queue.configure_durable(
        client=None, store=_client(store), is_leader=lambda: True, owner="pod"
    )
    payload = {"data": {"status": "closed", "strategy_id": "unknown"}}
    await queue._apply_durable("update_position", "p1", payload)
    assert store.docs["p1"]["status"] == "closed"
    assert _identity(store) == REAL


@pytest.mark.asyncio
async def test_memory_queue_replay_after_the_repair_keeps_the_row():
    store = FakeStore(_row(**REAL))
    queue = PersistRetryQueue()
    prq.register_default_handlers(queue, _client(store))
    write = PendingWrite(
        operation="update_position",
        data={"_retry_position_id": "p1", "status": "closed", "strategy_id": "unknown"},
        symbol="BTCUSDT",
        position_id="p1",
    )
    assert await queue._try_one(write)
    assert store.docs["p1"]["status"] == "closed"
    assert _identity(store) == REAL


@pytest.mark.asyncio
@pytest.mark.parametrize("failure", ["error", "hang"])
async def test_unreadable_row_does_not_stop_the_close_or_lose_the_identity(failure):
    store = FakeStore(_row(**REAL))
    store.hang = failure == "hang"
    if failure == "error":
        store.read_error = APIError("down", status_code=503)
    with patch("shared.trading_store_client._IDENTITY_READ_SECONDS", 0.05, create=True):
        await _close(_manager(_row()), _client(store))
    assert store.docs["p1"]["status"] == "closed"
    assert _identity(store) == REAL


@pytest.mark.asyncio
@pytest.mark.parametrize("failure", ["error", "hang"])
async def test_unreadable_row_fails_the_upsert_for_a_retry_and_writes_nothing(failure):
    store = FakeStore(_row(**REAL))
    store.hang = failure == "hang"
    if failure == "error":
        store.read_error = APIError("down", status_code=503)
    with patch("shared.trading_store_client._IDENTITY_READ_SECONDS", 0.05, create=True):
        result = await _client(store).upsert_position(_row(quantity=0.003))
    assert (result.ok, result.reason) == (False, "transient")
    assert store.docs["p1"] == _row(**REAL)


@pytest.mark.asyncio
async def test_strategy_position_close_does_not_clear_a_stored_decision():
    """The strategy-position close writes the whole in-memory row."""
    update_one = AsyncMock(return_value={"updated_count": 1})
    client: Any = DataManagerPositionClient()
    client.data_manager_client = SimpleNamespace(
        _client=SimpleNamespace(update_one=update_one)
    )
    result = await client.update_strategy_position(
        "sp1",
        {"strategy_id": "ema", "decision_id": None, "status": "closed"},
    )
    assert result.ok
    sent = update_one.await_args.kwargs["update"]
    assert sent == {"strategy_id": "ema", "status": "closed"}


# Behaviour that must stay as it is.


@pytest.mark.asyncio
async def test_a_new_row_with_no_known_strategy_still_says_unknown():
    """MySQL needs a strategy_id on every row."""
    store = FakeStore()
    assert (await _client(store).upsert_position(_row())).ok
    assert store.docs["p1"]["strategy_id"] == "unknown"


@pytest.mark.asyncio
async def test_close_still_sets_unknown_on_a_row_that_has_no_strategy():
    row = _row()
    del row["strategy_id"]
    store = FakeStore(row)
    await _close(_manager(_row()), _client(store))
    assert store.docs["p1"]["strategy_id"] == "unknown"


@pytest.mark.asyncio
async def test_a_known_identity_is_written_without_an_extra_read():
    store = FakeStore(_row())
    client = _client(store)
    assert (await client.upsert_position(_row(**REAL))).ok
    assert (await client.update_position("p1", {**REAL, "quantity": 0.001})).ok
    assert _identity(store) == REAL
    assert store.reads == 0


def test_only_the_unknown_field_is_dropped():
    fields = {"strategy_id": "unknown", "decision_id": "dec-2", "quantity": 1}
    assert without_identity_downgrade(fields, REAL) == {
        "decision_id": "dec-2",
        "quantity": 1,
    }
    assert without_identity_downgrade(fields, {}) == fields
