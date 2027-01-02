"""#1059: every row a protective leg closes says so, also when the pair was rebuilt after a restart."""

from __future__ import annotations

import asyncio
import json
import logging
import threading
from collections.abc import Iterator
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

import tradeengine.dispatcher as dispatcher_module
import tradeengine.position_manager as position_module
import tradeengine.strategy_position_reconciler as reconciler_module
from tradeengine.dispatcher import Dispatcher, OCOManager
from tradeengine.exchange_truth_store import ExchangeTruthStore
from tradeengine.external_close_fills import (
    _leg_exit_reasons,
    leg_exit_reason,
    note_leg_exit,
)
from tradeengine.open_row_reconciler import OpenRowReconciler
from tradeengine.position_manager import PositionManager
from tradeengine.services.execution_event_publisher import execution_event_publisher
from tradeengine.strategy_position_manager import StrategyPositionManager
from tradeengine.strategy_position_reconciler import StrategyPositionReconciler

# The close of 2027-01-01 21:23:59Z: 39 rows, one exit order.
ROWS = 39
QUANTITY = 0.013
EXIT_PRICE = 1569.31
PROFIT = 26.81861
FEE = 0.31825606
ENTRY_PRICE = EXIT_PRICE + PROFIT / 0.507
KEY = "ETHUSDT_SHORT"
STOP, PROFIT_LEG = "1000000354119597", "1000000354119598"
LEGS = {"stop_loss": STOP, "take_profit": PROFIT_LEG}
OPENED = datetime.now(UTC) - timedelta(hours=8)


class _Engine:
    """Real pair monitor, row managers, reconcilers and publisher; exchange, store and bus faked."""

    def __init__(self, order: int, rows: int = ROWS) -> None:
        self.order = order
        self.sent: list[dict[str, Any]] = []
        self.pm = PositionManager()
        self.spm = StrategyPositionManager()
        self.held = 0.0
        for n in range(rows):
            shared = {
                "position_id": f"P{n}",
                "strategy_id": f"S{n % 3}",
                "symbol": "ETHUSDT",
                "entry_quantity": QUANTITY,
                # Entries around the average, so each row has its own profit.
                "entry_price": ENTRY_PRICE + (n - (rows - 1) / 2) * 0.5,
                "entry_time": OPENED + timedelta(minutes=n),
                "entry_order_id": f"{order}9{n}",
                "status": "open",
            }
            self.pm.position_records[f"P{n}"] = {
                **shared,
                "position_side": "SHORT",
                "quantity": QUANTITY,
            }
            self.spm.strategy_positions[f"sp{n}"] = {
                **shared,
                "strategy_position_id": f"sp{n}",
                "side": "SHORT",
                "exchange_position_key": KEY,
            }
        self.fills = [self.fill(order, rows * QUANTITY)]
        self.exchange = MagicMock()
        self.exchange.get_open_algo_orders = AsyncMock(
            return_value=[
                self.leg(STOP, "STOP_MARKET"),
                self.leg(PROFIT_LEG, "TAKE_PROFIT_MARKET"),
            ]
        )
        self.exchange.cancel_algo_order = AsyncMock(return_value={"code": "200"})
        self.exchange.get_all_open_orders = AsyncMock(return_value={STOP, PROFIT_LEG})
        self.exchange.client._request_futures_api.return_value = {
            "actualOrderId": order
        }
        self.exchange.client.futures_get_order.return_value = {
            "orderId": order,
            "avgPrice": str(EXIT_PRICE),
            "executedQty": str(rows * QUANTITY),
        }
        self.dispatcher = Dispatcher.__new__(Dispatcher)
        self.dispatcher.position_manager = self.pm
        self.oco = OCOManager(
            self.exchange, logging.getLogger("oco-1059"), self.dispatcher
        )
        self.store = ExchangeTruthStore()
        self.strategy_rows = StrategyPositionReconciler(
            self.spm,
            self.store,
            fills_fetcher=self.fetch,
            leg_fill_pending=self.oco.leg_fill_pending,
        )
        self.position_rows = OpenRowReconciler(
            self.pm, mode="close", fills_fetcher=self.fetch
        )
        self.closed: list[dict[str, Any]] = []

    @staticmethod
    def leg(algo_id: str, kind: str) -> dict[str, Any]:
        return {
            "algoId": algo_id,
            "orderType": kind,
            "symbol": "ETHUSDT",
            "positionSide": "SHORT",
            "quantity": "0.507",
        }

    @staticmethod
    def fill(order: int, quantity: float) -> dict[str, Any]:
        part = quantity / (ROWS * QUANTITY)
        return {
            "symbol": "ETHUSDT",
            "id": 372088853 + order,
            "orderId": order,
            "side": "BUY",
            "positionSide": "SHORT",
            "price": str(EXIT_PRICE),
            "qty": str(round(quantity, 3)),
            "realizedPnl": str(PROFIT * part),
            "commission": str(FEE * part),
            "commissionAsset": "USDT",
            "time": int(datetime.now(UTC).timestamp() * 1000),
        }

    async def fetch(self, _symbol: str, _start: int) -> list[dict[str, Any]]:
        return list(self.fills)

    async def publish(self, _subject: str, data: bytes) -> None:
        self.sent.append(json.loads(data))

    async def journal(self, _spid: str, row: dict[str, Any]) -> None:
        self.closed.append(dict(row))

    async def restart(self) -> None:
        with patch.object(self.oco, "start_monitoring", AsyncMock()):
            assert await self.oco.reconcile_from_exchange() == 1
        assert self.oco.active_oco_pairs[KEY][0]["strategy_position_id"] is None

    async def leg_fills(self, reason: str) -> None:
        other = next(leg for name, leg in LEGS.items() if name != reason)
        self.exchange.get_all_open_orders.return_value = {other}
        await self.oco._monitor_position_key(KEY)
        self.exchange.cancel_algo_order.assert_awaited_once_with("ETHUSDT", other)

    async def reconcile_strategy_rows(self) -> None:
        position = {
            "symbol": "ETHUSDT",
            "positionSide": "SHORT",
            "positionAmt": str(-self.held),
        }
        await self.store.update_from_rest([position], [])
        await self.strategy_rows.reconcile_once()

    async def reconcile(self, passes: int = 3) -> None:
        for _ in range(passes):
            await self.reconcile_strategy_rows()
            await self.position_rows.reconcile(
                {("ETHUSDT", "SHORT"): {"positionAmt": str(-self.held)}}
            )

    def events(self, kind: str = "position_closed") -> list[dict[str, Any]]:
        return [e for e in self.sent if e["event_type"] == kind]

    def amounts(self) -> tuple[list[Any], list[Any], list[Any]]:
        """Every booked value of each close but its label and its order."""
        return (
            [
                (
                    row["strategy_position_id"],
                    row["exit_price"],
                    row["exit_quantity"],
                    row["realized_pnl"],
                    row["gross_realized_pnl"],
                    row["commission_total"],
                )
                for row in self.closed
            ],
            [
                (
                    pid,
                    row["status"],
                    row["exit_price"],
                    row["quantity"],
                    row["pnl"],
                    row["pnl_after_fees"],
                    row["final_commission"],
                )
                for pid, row in self.pm.position_records.items()
            ],
            [
                (e["position_id"], e["closed_quantity"], e["pnl"], e["fee"])
                for e in self.events()
            ],
        )


_orders = iter(range(16916244282, 16916244382))


@pytest.fixture
def engine(request: pytest.FixtureRequest) -> Iterator[_Engine]:
    built = _Engine(next(_orders), getattr(request, "param", ROWS))
    nats = MagicMock(is_connected=True, is_closed=False, publish=built.publish)
    store = AsyncMock()
    store.get_position.return_value = None
    store.get_daily_pnl.return_value = 0.0
    store.update_position.return_value = SimpleNamespace(ok=True)
    store.update_daily_pnl.return_value = SimpleNamespace(ok=True)
    manager = "tradeengine.strategy_position_manager.strategy_position_manager"
    execution_event_publisher._published_idempotency_keys.clear()
    with (
        patch.object(
            execution_event_publisher, "_ensure_connected", AsyncMock(return_value=nats)
        ),
        patch.object(dispatcher_module, "strategy_position_manager", built.spm),
        patch(manager, built.spm),
        patch.object(position_module, "position_client", store),
        patch.object(
            built.spm, "_update_strategy_position_closure", side_effect=built.journal
        ),
        patch.object(built.pm, "_export_position_closed_metrics", AsyncMock()),
        patch.object(reconciler_module, "_LEG_LOOK_SECONDS", 0.01),
    ):
        yield built
    execution_event_publisher._published_idempotency_keys.clear()


def _reasons(rows: list[dict[str, Any]]) -> set[str]:
    return {row["close_reason"] for row in rows}


@pytest.mark.asyncio
@pytest.mark.parametrize("engine", [3, ROWS], indirect=True)
@pytest.mark.parametrize("reason", ["take_profit", "stop_loss"])
async def test_every_row_and_event_names_the_leg(engine: _Engine, reason: str) -> None:
    rows = len(engine.pm.position_records)
    await engine.restart()
    await engine.leg_fills(reason)
    await engine.reconcile()

    assert len(engine.closed) == rows
    assert _reasons(engine.closed) == {reason}
    assert {r["exit_order_id"] for r in engine.closed} == {str(engine.order)}
    booked = list(engine.pm.position_records.values())
    assert _reasons(booked) == {reason}
    assert {r["close_actor"] for r in booked} == {"protective_leg"}
    assert {r["exit_order_id"] for r in booked} == {str(engine.order)}
    assert len(engine.events()) == rows
    assert {e["reason"] for e in engine.events()} == {reason}
    assert engine.events("unattributed_exchange_close") == []


@pytest.mark.asyncio
async def test_the_amounts_are_those_of_a_close_without_a_known_leg(
    engine: _Engine,
) -> None:
    await engine.restart()
    await engine.leg_fills("take_profit")
    await engine.reconcile()

    strategy, positions, events = engine.amounts()
    assert sum(float(row[4]) for row in strategy) == pytest.approx(PROFIT, abs=1e-6)
    assert sum(float(row[5]) for row in strategy) == pytest.approx(FEE, abs=1e-6)
    assert sum(float(row[2]) for row in strategy) == pytest.approx(0.507)
    assert sum(row[4] for row in positions) == pytest.approx(PROFIT, abs=1e-6)
    assert sum(row[6] for row in positions) == pytest.approx(FEE, abs=1e-6)
    assert {row[1:4] for row in positions} == {("closed", EXIT_PRICE, 0.0)}

    other = _Engine(next(_orders))
    other.spm = engine.spm
    with (
        patch.object(
            engine.spm, "_update_strategy_position_closure", side_effect=other.journal
        ),
        patch.object(engine, "sent", other.sent),
        patch.object(other.pm, "_export_position_closed_metrics", AsyncMock()),
    ):
        fresh = _Engine(other.order)
        engine.spm.strategy_positions.update(fresh.spm.strategy_positions)
        other.strategy_rows = StrategyPositionReconciler(
            engine.spm, other.store, fills_fetcher=other.fetch
        )
        await other.reconcile()
        assert _reasons(other.closed) == {"no_exchange_position"}
        assert other.amounts() == (strategy, positions, events)


@pytest.mark.asyncio
async def test_a_manual_close_keeps_its_reason(engine: _Engine) -> None:
    await engine.restart()
    await engine.reconcile()
    assert len(engine.closed) == ROWS
    assert _reasons(engine.closed) == {"no_exchange_position"}
    booked = list(engine.pm.position_records.values())
    assert _reasons(booked) == {"reconciled_to_exchange"}
    assert {r["close_actor"] for r in booked} == {"reconciler"}
    assert len(engine.events("unattributed_exchange_close")) == ROWS


@pytest.mark.asyncio
async def test_a_leg_and_another_order_together_name_no_leg(engine: _Engine) -> None:
    await engine.restart()
    await engine.leg_fills("stop_loss")
    engine.fills = [
        engine.fill(engine.order, 0.3),
        engine.fill(engine.order + 5000, 0.207),
    ]
    await engine.reconcile()
    assert len(engine.closed) == ROWS
    assert _reasons(engine.closed) == {"no_exchange_position"}
    assert _reasons(list(engine.pm.position_records.values())) == {
        "reconciled_to_exchange"
    }


@pytest.mark.asyncio
async def test_a_leg_that_closed_a_part_closes_no_strategy_row(engine: _Engine) -> None:
    await engine.restart()
    await engine.leg_fills("take_profit")
    engine.held = 0.013 * 19
    engine.fills = [engine.fill(engine.order, 0.013 * 20)]
    await engine.reconcile()
    assert engine.closed == []
    assert len(engine.spm.strategy_positions) == ROWS
    still_open = [
        r for r in engine.pm.position_records.values() if r["status"] == "open"
    ]
    assert len(still_open) == 19
    assert all(r.get("close_reason") is None for r in still_open)


@pytest.mark.asyncio
async def test_rows_too_young_to_split_still_name_the_leg(engine: _Engine) -> None:
    engine.spm.strategy_positions["sp38"]["entry_time"] = datetime.now(UTC) - timedelta(
        seconds=120
    )
    await engine.restart()
    await engine.leg_fills("take_profit")
    await engine.reconcile_strategy_rows()
    assert len(engine.closed) == ROWS - 1
    assert _reasons(engine.closed) == {"take_profit"}
    assert {r["realized_pnl"] for r in engine.closed} == {None}


@pytest.mark.asyncio
async def test_an_unreadable_exit_order_keeps_the_reasons_of_before(
    engine: _Engine,
) -> None:
    engine.exchange.client._request_futures_api.side_effect = RuntimeError("down")
    await engine.restart()
    await engine.leg_fills("take_profit")
    await engine.reconcile()
    assert len(engine.closed) == ROWS
    assert _reasons(engine.closed) == {"no_exchange_position"}


def _after_look(engine: _Engine, *steps: Any) -> Any:
    """Patch the wait between two looks: each look runs the next of ``steps``, then nothing."""
    left = list(steps)

    async def look(_seconds: float) -> None:
        if left:
            await left.pop(0)()

    return patch.object(
        reconciler_module, "asyncio", SimpleNamespace(sleep=AsyncMock(side_effect=look))
    )


@pytest.mark.asyncio
async def test_a_leg_read_during_the_pass_names_the_rows(engine: _Engine) -> None:
    await engine.restart()
    with _after_look(engine, lambda: engine.leg_fills("take_profit")):
        await engine.reconcile_strategy_rows()
    assert len(engine.closed) == ROWS
    assert _reasons(engine.closed) == {"take_profit"}


@pytest.mark.asyncio
async def test_a_pass_while_the_exit_order_is_read_waits(engine: _Engine) -> None:
    started, release = threading.Event(), threading.Event()

    def slow_read(*_: Any, **__: Any) -> dict[str, Any]:
        started.set()
        release.wait(5)
        return {"actualOrderId": engine.order}

    engine.exchange.client._request_futures_api.side_effect = slow_read
    await engine.restart()
    fill = asyncio.create_task(engine.leg_fills("stop_loss"))
    assert await asyncio.to_thread(started.wait, 5)

    async def finish() -> None:
        assert engine.closed == []
        release.set()
        await fill

    with _after_look(engine, finish):
        await engine.reconcile_strategy_rows()
    assert len(engine.closed) == ROWS
    assert _reasons(engine.closed) == {"stop_loss"}


@pytest.mark.asyncio
async def test_a_pair_that_stays_active_holds_the_rows_for_ten_looks_only(
    engine: _Engine,
) -> None:
    await engine.restart()
    with _after_look(engine) as clock:
        await engine.reconcile_strategy_rows()
    assert clock.sleep.await_count == 10
    assert len(engine.closed) == ROWS
    assert sum(float(r["realized_pnl"]) for r in engine.closed) == pytest.approx(
        PROFIT - FEE, abs=1e-6
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("engine", [3, ROWS], indirect=True)
async def test_an_entry_during_the_wait_closes_every_old_row_at_once(
    engine: _Engine,
) -> None:
    """Closed by hand with the pair still active, then entered again on the same side."""
    old = set(engine.spm.strategy_positions)
    await engine.restart()

    async def enter() -> None:
        assert engine.closed == []
        engine.spm.strategy_positions["new"] = {
            **engine.spm.strategy_positions["sp0"],
            "strategy_position_id": "new",
            "position_id": "PN",
            "entry_time": datetime.now(UTC),
        }
        engine.held = QUANTITY
        await engine.store.update_from_rest(
            [
                {
                    "symbol": "ETHUSDT",
                    "positionSide": "SHORT",
                    "positionAmt": str(-QUANTITY),
                }
            ],
            [],
        )

    with _after_look(engine, enter) as clock:
        await engine.reconcile_strategy_rows()
    assert clock.sleep.await_count == 1
    assert {r["strategy_position_id"] for r in engine.closed} == old
    assert _reasons(engine.closed) == {"no_exchange_position"}
    assert sum(float(r["gross_realized_pnl"]) for r in engine.closed) == pytest.approx(
        PROFIT * len(old) / ROWS, abs=1e-6
    )
    assert set(engine.spm.strategy_positions) == {"new"}
    assert engine.spm.strategy_positions["new"]["status"] == "open"


def _share(row: int, rows: int) -> float:
    """What the exchange paid for one row of a close of ``rows`` rows, before fees."""
    return PROFIT / ROWS - ((rows - 1) / 2 - row) * 0.5 * QUANTITY


def _check_split(engine: _Engine, taken: dict[str, str]) -> None:
    """Each row was written once; the rows not in ``taken`` by the pass, with their own share."""
    rows = len(engine.pm.position_records)
    written = sorted(r["strategy_position_id"] for r in engine.closed)
    assert written == sorted(f"sp{n}" for n in range(rows))
    for row in engine.closed:
        spid = row["strategy_position_id"]
        assert row["exit_quantity"] == pytest.approx(QUANTITY)
        assert float(row["gross_realized_pnl"]) == pytest.approx(
            _share(int(spid[2:]), rows), abs=1e-4
        )
        if spid in taken:
            assert (row["status"], row["close_reason"]) == ("closed", taken[spid])
        else:
            assert row["status"] == "closed_externally"
    events = engine.events()
    assert len(events) == len({e["position_id"] for e in events})


@pytest.mark.asyncio
@pytest.mark.parametrize("engine", [1, 3, ROWS], indirect=True)
@pytest.mark.parametrize("reason", ["take_profit", "stop_loss"])
async def test_a_row_its_leg_closes_during_the_wait_is_written_once(
    engine: _Engine, reason: str
) -> None:
    """Through the engine's own close, which leaves the closed row in memory."""
    await engine.restart()
    column = {"take_profit": "tp_order_id", "stop_loss": "sl_order_id"}[reason]
    engine.spm.strategy_positions["sp0"][column] = LEGS[reason]

    with _after_look(engine, lambda: engine.leg_fills(reason)):
        await engine.reconcile_strategy_rows()
    await engine.reconcile_strategy_rows()

    _check_split(engine, {"sp0": reason})
    assert _reasons(engine.closed) == {reason}


@pytest.mark.asyncio
@pytest.mark.parametrize("engine", [3, ROWS], indirect=True)
async def test_rows_closed_by_hand_or_by_a_second_leg_during_the_wait(
    engine: _Engine,
) -> None:
    await engine.restart()
    taken = {"sp0": "manual", "sp1": "stop_loss"}

    async def closes() -> None:
        for spid, reason in taken.items():
            await engine.spm.close_strategy_position(
                spid, EXIT_PRICE, QUANTITY, reason, str(engine.order)
            )

    with _after_look(engine, closes):
        await engine.reconcile_strategy_rows()

    _check_split(engine, taken)


@pytest.mark.asyncio
async def test_a_row_reduced_during_the_wait_books_no_made_up_profit(
    engine: _Engine,
) -> None:
    """A leg smaller than its row: the rest closes with an unknown profit, as on a later pass."""
    await engine.restart()

    async def reduce() -> None:
        await engine.spm.close_strategy_position(
            "sp0", EXIT_PRICE, 0.005, "stop_loss", str(engine.order)
        )

    with _after_look(engine, reduce):
        await engine.reconcile_strategy_rows()

    writes = [r for r in engine.closed if r["strategy_position_id"] == "sp0"]
    assert [(r["status"], r["exit_quantity"]) for r in writes] == [
        ("partially_closed", 0.005),
        ("closed_externally", 0.005),
    ]
    assert len(engine.closed) == ROWS + 1
    assert {r["realized_pnl"] for r in engine.closed if r is not writes[0]} == {None}


@pytest.mark.asyncio
async def test_another_symbol_closes_before_the_wait(engine: _Engine) -> None:
    await engine.restart()
    engine.spm.strategy_positions["btc"] = {
        **engine.spm.strategy_positions["sp0"],
        "strategy_position_id": "btc",
        "symbol": "BTCUSDT",
    }
    first: list[Any] = []

    async def look() -> None:
        first.extend(r["strategy_position_id"] for r in engine.closed)

    with _after_look(engine, look):
        await engine.reconcile_strategy_rows()
    assert first == ["btc"]
    assert len(engine.closed) == ROWS + 1


@pytest.mark.asyncio
async def test_the_start_of_the_engine_does_not_wait_for_a_leg(engine: _Engine) -> None:
    await engine.restart()
    await engine.store.update_from_rest([], [])
    with _after_look(engine) as clock:
        clock.create_task = MagicMock(side_effect=lambda loop, name: loop.close())
        await engine.strategy_rows.start()
    assert clock.sleep.await_count == 0
    assert len(engine.closed) == ROWS


@pytest.mark.asyncio
async def test_a_pass_that_waited_does_not_push_the_next_one_back(
    engine: _Engine,
) -> None:
    rows = engine.strategy_rows
    rows._running = True
    waits: list[float] = []

    async def sleep(seconds: float) -> None:
        waits.append(seconds)
        rows._running = len(waits) < 4

    clock = SimpleNamespace(sleep=sleep, CancelledError=asyncio.CancelledError)
    ticks = SimpleNamespace(
        monotonic=MagicMock(side_effect=[0, 10, 100, 101, 200, 290])
    )
    with (
        patch.object(reconciler_module, "asyncio", clock),
        patch.object(reconciler_module, "time", ticks),
        patch.object(rows, "reconcile_once", AsyncMock()),
    ):
        await rows._loop()
    assert waits == [60, 50, 59, 1]


@pytest.mark.asyncio
async def test_rows_beside_the_owner_name_the_leg_too(engine: _Engine) -> None:
    """Without a restart the leg has one owner; the other rows of the side are closed by the same order."""
    await engine.restart()
    engine.spm.strategy_positions["sp0"]["tp_order_id"] = PROFIT_LEG
    with (
        patch.object(engine.oco, "_emit_oco_exit_filled_event", AsyncMock()),
        patch.object(
            engine.spm,
            "close_strategy_position",
            AsyncMock(
                side_effect=lambda **kw: engine.spm.strategy_positions.pop("sp0")
            ),
        ),
        patch.object(engine.pm, "record_position_close", AsyncMock()),
    ):
        await engine.leg_fills("take_profit")
    await engine.reconcile_strategy_rows()
    assert len(engine.closed) == ROWS - 1
    assert _reasons(engine.closed) == {"take_profit"}


@pytest.mark.asyncio
async def test_a_position_row_without_a_proven_profit_keeps_the_general_reason(
    engine: _Engine,
) -> None:
    """A stop reason on a row with an unknown profit would put it in the late pricing of #1032."""
    await engine.restart()
    await engine.leg_fills("stop_loss")
    engine.fills = [engine.fill(engine.order, 0.5)]
    await engine.reconcile()
    booked = list(engine.pm.position_records.values())
    assert _reasons(booked) == {"reconciled_to_exchange"}
    assert {r["pnl_unknown"] for r in booked} == {True}
    assert engine.pm.unpriced_stops == {}


def test_only_the_newest_legs_are_kept_and_symbols_do_not_mix() -> None:
    with patch.dict(_leg_exit_reasons, clear=True):
        for order in range(513):
            note_leg_exit("ETHUSDT", order, "stop_loss")
        note_leg_exit("ETHUSDT", None, "stop_loss")
        note_leg_exit("ETHUSDT", 9999, "manual")

        def reason(symbol: str, *orders: Any) -> str | None:
            return leg_exit_reason(symbol, {"exit_order_ids": list(orders)})

        assert reason("ETHUSDT", 0) is None
        assert reason("ETHUSDT", 1, "512") == "stop_loss"
        assert reason("ETHUSDT", 9999) is None
        assert reason("ETHUSDT") is None
        assert reason("BTCUSDT", 512) is None
