"""#1010: exit_now naming a CIO position id must find rows reloaded without it (live row shape)."""

from __future__ import annotations

from collections.abc import Iterator
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from shared.mysql_client import DataManagerPositionClient
from tradeengine import pending_entries
from tradeengine.dispatcher import Dispatcher

CIO_ID = "0123456789abcdef"


def _live_row(**overrides) -> dict:
    """A strategy_positions row as data-manager returns it live: no position_id, no client_order_id."""
    row = {
        "strategy_position_id": "sp-1",
        "strategy_id": "iceberg_detector",
        "decision_id": "eb3a492ac1584894811fa8bc4648d607",
        "signal_id": None,
        "symbol": "BTCUSDT",
        "side": "LONG",
        "entry_order_id": "16911658801",
        "entry_quantity": 1.0,
        "status": "open",
        "exchange_position_key": "BTCUSDT_LONG",
    }
    row.update(overrides)
    return row


def _done(cid: str, order_id: object) -> dict:
    return {
        "client_order_id": cid,
        "status": "done",
        "data": {"entry_order_id": order_id},
    }


def _store(entries: list[dict] | Exception):
    store = MagicMock()
    if isinstance(entries, Exception):
        store.list_status = AsyncMock(side_effect=entries)
    else:
        store.list_status = AsyncMock(return_value=entries)
    return patch.object(pending_entries.pec, "pending_entry_store", store), store


@pytest.mark.asyncio
async def test_fill_sets_client_order_id_from_done_entry() -> None:
    rows = [_live_row()]
    ctx, store = _store([_done(CIO_ID, "16911658801")])
    with ctx:
        assert await pending_entries.fill_client_order_ids(rows) == 1
    assert rows[0]["client_order_id"] == CIO_ID
    store.list_status.assert_awaited_once_with("done")


@pytest.mark.asyncio
async def test_fill_leaves_known_unmatched_and_ambiguous_rows() -> None:
    known = _live_row(strategy_position_id="a", client_order_id="mine")
    unmatched = _live_row(strategy_position_id="b", entry_order_id="1")
    ambiguous = _live_row(strategy_position_id="c", entry_order_id="2")
    ctx, _ = _store([_done("other", "16911658801"), _done("x", "2"), _done("y", "2")])
    with ctx:
        assert (
            await pending_entries.fill_client_order_ids([known, unmatched, ambiguous])
            == 0
        )
    assert known["client_order_id"] == "mine"
    assert "client_order_id" not in unmatched
    assert "client_order_id" not in ambiguous


@pytest.mark.asyncio
async def test_fill_skips_read_when_nothing_is_missing_and_survives_read_error() -> (
    None
):
    ctx, store = _store([])
    with ctx:
        assert (
            await pending_entries.fill_client_order_ids(
                [_live_row(client_order_id="z")]
            )
            == 0
        )
    store.list_status.assert_not_awaited()
    row = _live_row()
    ctx, _ = _store(RuntimeError("down"))
    with ctx:
        assert await pending_entries.fill_client_order_ids([row]) == 0
    assert "client_order_id" not in row


@pytest.fixture
def exit_once() -> Iterator[AsyncMock]:
    with patch.object(
        Dispatcher, "_cio_exit_once", AsyncMock(return_value={"closed": True})
    ) as mock:
        yield mock


@pytest.fixture
def dispatcher(exit_once: AsyncMock) -> Dispatcher:
    d = Dispatcher.__new__(Dispatcher)
    d.logger = MagicMock()
    return d


@pytest.mark.asyncio
async def test_named_exit_now_matches_live_row_after_fill(
    dispatcher: Dispatcher, exit_once: AsyncMock
) -> None:
    ctx, _ = _store([_done(CIO_ID, "16911658801")])
    with ctx, patch("tradeengine.dispatcher.strategy_position_manager") as spm:
        spm.get_strategy_positions_by_strategy.return_value = [_live_row()]
        result = await dispatcher.handle_cio_position_lifecycle_action(
            "exit_now", "iceberg_detector", {"position_id": CIO_ID}
        )
    assert result["positions_affected"] == 1
    exit_once.assert_awaited_once()
    dispatcher.logger.warning.assert_not_called()


@pytest.mark.asyncio
async def test_unknown_named_id_warns_and_closes_nothing(
    dispatcher: Dispatcher, exit_once: AsyncMock
) -> None:
    ctx, _ = _store([_done(CIO_ID, "16911658801")])
    with ctx, patch("tradeengine.dispatcher.strategy_position_manager") as spm:
        spm.get_strategy_positions_by_strategy.return_value = [_live_row()]
        result = await dispatcher.handle_cio_position_lifecycle_action(
            "exit_now", "iceberg_detector", {"position_id": "ffffffffffffffff"}
        )
    assert result["positions_affected"] == 0
    exit_once.assert_not_awaited()
    assert "unknown_position_id" in dispatcher.logger.warning.call_args.args[0]


@pytest.mark.asyncio
async def test_loader_fills_rows_at_restart() -> None:
    from tradeengine import dispatcher as d

    rows = [_live_row()]
    ctx, _ = _store([_done(CIO_ID, "16911658801")])
    with (
        ctx,
        patch(
            "shared.mysql_client.position_client.list_open_strategy_positions",
            AsyncMock(return_value=rows),
        ),
    ):
        loaded = await d._load_persisted_open_strategy_rows()
    assert loaded[0]["client_order_id"] == CIO_ID


def test_strategy_row_keeps_client_order_id_on_write() -> None:
    kept = DataManagerPositionClient._columns(
        {
            "strategy_position_id": "s",
            "position_id": "p",
            "client_order_id": CIO_ID,
            "junk": 1,
        },
        DataManagerPositionClient._STRATEGY_POSITION_COLUMNS,
    )
    assert kept == {
        "strategy_position_id": "s",
        "client_order_id": CIO_ID,
    }
