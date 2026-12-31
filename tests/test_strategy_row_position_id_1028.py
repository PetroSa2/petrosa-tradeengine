"""#1028: a strategy row keeps its position_id across a restart, so an exit closes its own positions row."""

from __future__ import annotations

import json
import logging
from collections.abc import Iterator
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

import tradeengine.dispatcher as dispatcher_module
import tradeengine.position_manager as position_module
from shared.mysql_client import DataManagerPositionClient
from tradeengine.dispatcher import Dispatcher, OCOManager
from tradeengine.open_row_reconciler import OpenRowReconciler
from tradeengine.pending_entries import match_position_ids
from tradeengine.position_manager import PositionManager
from tradeengine.services.execution_event_publisher import execution_event_publisher
from tradeengine.strategy_position_manager import StrategyPositionManager

COLUMNS = DataManagerPositionClient._STRATEGY_POSITION_COLUMNS
OPENED = datetime.now(UTC) - timedelta(hours=5)
ENTRY = {1: 100.0, 2: 102.0}
EXIT = {"1": ("801", 110.0), "2": ("802", 107.0)}


def _row(n: int = 1, **overrides: Any) -> dict[str, Any]:
    return {
        "strategy_position_id": f"sp{n}",
        "strategy_id": "S",
        "decision_id": f"d{n}",
        "symbol": "BTCUSDT",
        "side": "LONG",
        "entry_quantity": 1.0,
        "entry_price": ENTRY[n],
        "entry_time": (OPENED + timedelta(minutes=n)).isoformat(),
        "entry_order_id": f"90{n}",
        "entry_fee": 0,
        "status": "open",
        "exchange_position_key": "BTCUSDT_LONG",
        "client_order_id": f"cio-{n}",
        **overrides,
    }


def _position(n: int = 1, **overrides: Any) -> dict[str, Any]:
    return {
        "position_id": f"P{n}",
        "strategy_id": "S",
        "decision_id": f"d{n}",
        "symbol": "BTCUSDT",
        "position_side": "LONG",
        "quantity": 1.0,
        "entry_price": ENTRY[n],
        "entry_time": OPENED + timedelta(minutes=n),
        "entry_order_id": f"90{n}",
        "commission_total": 0.0,
        "status": "open",
        "exchange": "binance",
        **overrides,
    }


@pytest.mark.asyncio
async def test_position_id_is_stored_on_insert_and_update() -> None:
    client = DataManagerPositionClient()
    with (
        patch.object(client, "_create_dedicated", AsyncMock()) as create,
        patch.object(client, "_update_dedicated", AsyncMock()) as update,
    ):
        await client.create_strategy_position(_row(position_id="P1"))
        await client.update_strategy_position("sp1", {"position_id": "P1"})
    for call in (create, update):
        columns = next(a for a in call.await_args.args if isinstance(a, frozenset))
        data = next(a for a in call.await_args.args if isinstance(a, dict))
        assert client._columns(data, columns)["position_id"] == "P1"


def test_match_takes_the_positions_row_of_the_same_entry_order() -> None:
    rows = [_row(1), _row(2, entry_order_id=902, side="long")]
    assert match_position_ids(rows, [_position(2), _position(1)], rows) == rows
    assert [r["position_id"] for r in rows] == ["P1", "P2"]


@pytest.mark.parametrize(
    "row,positions,others",
    [
        pytest.param({}, [], [], id="no_positions_row"),
        pytest.param({}, [_position(entry_order_id="1")], [], id="other_order"),
        pytest.param({}, [_position(symbol="ETHUSDT")], [], id="other_symbol"),
        pytest.param({}, [_position(position_side="SHORT")], [], id="other_side"),
        pytest.param({}, [_position(status="closed")], [], id="closed_positions_row"),
        pytest.param({}, [_position(position_id=None)], [], id="positions_row_no_id"),
        pytest.param(
            {}, [_position(), _position(position_id="P9")], [], id="two_candidates"
        ),
        pytest.param(
            {},
            [_position(), _position(position_id="P9")],
            [_row(2, position_id="P9")],
            id="two_candidates_one_taken",
        ),
        pytest.param({}, [_position()], [_row(2, position_id="P1")], id="id_taken"),
        pytest.param(
            {}, [_position()], [_row(2, entry_order_id="901")], id="shared_entry_order"
        ),
        pytest.param(
            {"entry_order_id": None},
            [_position(entry_order_id=None), _position(2, entry_order_id="None")],
            [],
            id="no_entry_order",
        ),
    ],
)
def test_unsafe_match_leaves_the_row_alone_and_logs_it(
    row: dict[str, Any],
    positions: list[dict[str, Any]],
    others: list[dict[str, Any]],
    caplog: pytest.LogCaptureFixture,
) -> None:
    target = _row(**row)
    with caplog.at_level(logging.WARNING):
        assert match_position_ids([target], positions, [target, *others]) == []
    assert "position_id" not in target
    assert "sp1" in caplog.text


def test_known_id_is_kept_without_a_log_line(caplog: pytest.LogCaptureFixture) -> None:
    row = _row(position_id="mine")
    assert match_position_ids([row], [_position()], [row]) == []
    assert row["position_id"] == "mine"
    assert not caplog.records


@pytest.mark.asyncio
@pytest.mark.parametrize("write", ["ok", "refused", "raises"])
async def test_reload_fills_the_id_and_stores_it(write: str) -> None:
    update = AsyncMock(return_value=SimpleNamespace(ok=write == "ok"))
    if write == "raises":
        update.side_effect = RuntimeError("down")
    with (
        patch(
            "shared.mysql_client.position_client.list_open_strategy_positions",
            AsyncMock(return_value=[_row(1), _row(2, entry_order_id="7")]),
        ),
        patch(
            "shared.mysql_client.position_client.update_strategy_position",
            update,
        ),
    ):
        rows = await dispatcher_module._load_persisted_open_strategy_rows(
            {"P1": _position(1), "P2": _position(2)}
        )
    assert [r.get("position_id") for r in rows] == ["P1", None]
    update.assert_awaited_once_with("sp1", {"position_id": "P1"})


class _Engine:
    """The real exit handler, both row managers, the reconciler and the publisher; stores and exchange faked."""

    def __init__(self, rows: list[dict[str, Any]]) -> None:
        self.sent: list[dict[str, Any]] = []
        self.fills: list[dict[str, Any]] = []
        self.day_total = AsyncMock(return_value=False)
        self.spm = StrategyPositionManager()
        self.spm.strategy_positions = {r["strategy_position_id"]: r for r in rows}
        self.pm = PositionManager()
        self.pm.position_records = {f"P{n}": _position(n) for n in ENTRY}
        self.dispatcher = Dispatcher.__new__(Dispatcher)
        self.dispatcher.logger = MagicMock()
        self.dispatcher.exchange = MagicMock(spec=[])
        self.dispatcher.oco_manager = AsyncMock()
        self.dispatcher.position_manager = self.pm

    async def publish(self, _subject: str, data: bytes) -> None:
        self.sent.append(json.loads(data))

    async def close(
        self, position_id: str, quantity: float, reason: str, **_: Any
    ) -> dict[str, Any]:
        order_id, price = EXIT[position_id[-1]]
        self.fills.append(
            {
                "symbol": "BTCUSDT",
                "id": int(order_id),
                "orderId": int(order_id),
                "side": "SELL",
                "positionSide": "LONG",
                "price": str(price),
                "qty": "1",
                "realizedPnl": str(price - 101.0),
                "commission": "0",
                "commissionAsset": "USDT",
                "time": int(datetime.now(UTC).timestamp() * 1000) + len(self.fills),
            }
        )
        await self.pm.record_position_close(
            position_id=position_id,
            exit_price=price,
            exit_qty=quantity,
            exit_order_id=order_id,
            exit_time=datetime.now(UTC),
            close_reason=reason,
            commission=0.0,
        )
        return {
            "position_closed": True,
            "status": "success",
            "close_result": {
                "order_id": order_id,
                "status": "FILLED",
                "fill_price": price,
                "executed_qty": quantity,
                "commission": 0.0,
                "commission_asset": "USDT",
            },
        }

    async def exit_now(self, n: int) -> None:
        await self.dispatcher.handle_cio_position_lifecycle_action(
            "exit_now", "S", {"position_id": f"cio-{n}"}
        )

    async def reconcile_flat_side(self) -> None:
        async def fetch(_symbol: str, _start: int) -> list[dict[str, Any]]:
            return list(self.fills)

        reconciler = OpenRowReconciler(self.pm, mode="close", fills_fetcher=fetch)
        for _ in range(2):
            await reconciler.reconcile(
                {("BTCUSDT", "LONG"): {"positionAmt": "0", "markPrice": "107"}}
            )

    def closes(self) -> list[tuple[Any, ...]]:
        return [
            (e["order_id"], e["entry_order_id"], e["position_id"], e["pnl"])
            for e in self.sent
            if e["event_type"] == "position_closed"
        ]


@pytest.fixture
def engine(request: pytest.FixtureRequest) -> Iterator[_Engine]:
    built = _Engine([dict(r) for r in request.param])
    built.dispatcher.close_position_with_cleanup = built.close  # type: ignore[method-assign]
    nats = MagicMock(is_connected=True, is_closed=False, publish=built.publish)
    store = AsyncMock()
    store.get_position = AsyncMock(return_value=None)
    store.update_position = AsyncMock(return_value=SimpleNamespace(ok=True))
    execution_event_publisher._published_idempotency_keys.clear()
    connected = AsyncMock(return_value=nats)
    with (
        patch.object(execution_event_publisher, "_ensure_connected", connected),
        patch.object(dispatcher_module, "strategy_position_manager", built.spm),
        patch.object(position_module, "position_client", store),
        patch.object(built.spm, "_update_strategy_position_closure", AsyncMock()),
        patch.object(built.spm, "_close_contribution", AsyncMock()),
        patch.object(built.spm, "_reduce_exchange_position", AsyncMock()),
        patch.object(
            built.spm,
            "_persist_call",
            AsyncMock(return_value=SimpleNamespace(ok=True)),
        ),
        patch.object(built.pm, "_apply_to_ledger", built.day_total),
        patch.object(built.pm, "_roll_daily_pnl_if_new_day", AsyncMock()),
        patch.object(built.pm, "_export_position_closed_metrics", AsyncMock()),
    ):
        yield built
    execution_event_publisher._published_idempotency_keys.clear()


def _stop_pair(pair_id: str, quantity: float) -> dict[str, Any]:
    return {
        "position_id": pair_id,
        "strategy_position_id": "sp1",
        "symbol": "BTCUSDT",
        "position_side": "LONG",
        "entry_price": 0.0,
        "quantity": quantity,
        "sl_order_id": "55",
        "tp_order_id": None,
        "status": "active",
    }


STORED = [
    {k: v for k, v in _row(n, position_id=f"P{n}").items() if k in COLUMNS}
    for n in ENTRY
]
UNFILLED = [_row(n) for n in ENTRY]


def _matched(*numbers: int) -> list[dict[str, Any]]:
    """Two reloaded rows; the ones not named have no entry order id, so they stay unmatched."""
    return [_row(n) if n in numbers else _row(n, entry_order_id=None) for n in ENTRY]


@pytest.mark.asyncio
@pytest.mark.parametrize("order", [(1, 2), (2, 1)])
@pytest.mark.parametrize(
    "engine",
    [
        pytest.param(STORED, id="stored_id"),
        pytest.param(UNFILLED, id="filled_at_exit"),
        pytest.param([_row(n, position_id=None) for n in ENTRY], id="null_id"),
    ],
    indirect=True,
)
async def test_two_exits_after_a_restart_close_their_own_positions_rows(
    engine: _Engine, order: tuple[int, int]
) -> None:
    for n in order:
        await engine.exit_now(n)
    await engine.reconcile_flat_side()

    expected = {1: ("801", "901", "P1", 10.0), 2: ("802", "902", "P2", 5.0)}
    assert engine.closes() == [expected[n] for n in order for _ in range(2)]
    assert {
        pid: (r["status"], r["exit_order_id"])
        for pid, r in engine.pm.position_records.items()
    } == {"P1": ("closed", "801"), "P2": ("closed", "802")}


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "engine",
    [[_row(1, entry_order_id="7", position_id=None), _row(2)]],
    indirect=True,
)
async def test_exit_of_an_unmatched_row_closes_no_other_positions_row(
    engine: _Engine, caplog: pytest.LogCaptureFixture
) -> None:
    with caplog.at_level(logging.WARNING):
        await engine.exit_now(1)
    assert "sp1" in caplog.text
    assert engine.spm.strategy_positions["sp1"]["status"] == "closed"
    assert {r["status"] for r in engine.pm.position_records.values()} == {"open"}


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "engine", [[_row(1), _row(2, position_id="P1")]], indirect=True
)
async def test_exit_leaves_an_id_that_another_row_in_memory_holds(
    engine: _Engine, caplog: pytest.LogCaptureFixture
) -> None:
    with caplog.at_level(logging.WARNING):
        await engine.exit_now(1)
    assert "sp1" in caplog.text
    assert engine.spm.strategy_positions["sp1"]["status"] == "closed"
    assert engine.pm.position_records["P1"]["status"] == "open"


@pytest.mark.asyncio
@pytest.mark.parametrize("engine", [STORED], indirect=True)
@pytest.mark.parametrize(
    "pair_id,rows,stop_quantity,exchange_pnl,expected",
    [
        pytest.param("reconciled_1", 2, 2.0, -22.0, [-10.0, -12.0], id="restart"),
        pytest.param("P1", 2, 2.0, -22.0, [-10.0, -12.0], id="no_restart"),
        pytest.param(
            "reconciled_1", 3, 3.0, -36.0, [-10.0, -12.0, -14.0], id="three_rows"
        ),
        pytest.param("reconciled_1", 2, 1.5, -16.5, [-10.0, None], id="too_few_fills"),
        pytest.param("reconciled_1", 2, 1.0, -11.0, [-10.0, None], id="first_row_only"),
        pytest.param("reconciled_1", 2, 2.0, -60.0, [-10.0, None], id="pnl_disagrees"),
    ],
)
async def test_one_stop_for_several_rows_books_each_row_once(
    engine: _Engine,
    pair_id: str,
    rows: int,
    stop_quantity: float,
    exchange_pnl: float,
    expected: list[float | None],
) -> None:
    """The stop's own path closes the first row, the reconciler the rest, from the same fill."""
    entries = {1: 100.0, 2: 102.0, 3: 104.0}
    records = {
        f"P{n}": _position(
            min(n, 2),
            position_id=f"P{n}",
            entry_order_id=f"90{n}",
            entry_price=entries[n],
            entry_time=OPENED + timedelta(minutes=n),
        )
        for n in range(1, rows + 1)
    }
    engine.pm.position_records = records
    fee = 0.1 * stop_quantity

    def fill(order: int, side: str, price: float, qty: float, **extra: Any) -> dict:
        return {
            "symbol": "BTCUSDT",
            "id": order,
            "orderId": order,
            "side": side,
            "positionSide": "LONG",
            "price": str(price),
            "qty": str(qty),
            "realizedPnl": "0",
            "commission": "0",
            "commissionAsset": "USDT",
            **extra,
        }

    def ms(when: datetime) -> int:
        return int(when.timestamp() * 1000)

    engine.fills = [
        fill(900 + n, "BUY", entries[n], 1.0, time=ms(OPENED + timedelta(minutes=n)))
        for n in range(1, rows + 1)
    ]
    engine.fills.append(
        fill(
            801,
            "SELL",
            90.0,
            stop_quantity,
            time=ms(datetime.now(UTC)),
            realizedPnl=str(exchange_pnl),
            commission=str(fee),
        )
    )
    details = {
        "avgPrice": "90",
        "executedQty": str(stop_quantity),
        "orderId": "801",
        "commission": fee,
        "commission_asset": "USDT",
    }
    pair = _stop_pair(pair_id, stop_quantity)
    oco = OCOManager(MagicMock(), logging.getLogger("oco-1028"), engine.dispatcher)
    with (
        patch(
            "tradeengine.strategy_position_manager.strategy_position_manager",
            engine.spm,
        ),
        patch.object(oco, "_fetch_oco_exit_details", return_value=details),
        patch.object(oco, "exit_rp", return_value=None),
        patch.object(oco, "_emit_oco_exit_filled_event", AsyncMock()),
        patch.object(
            engine.pm, "_apply_to_ledger", AsyncMock(return_value=False)
        ) as day_total,
    ):
        await oco._close_position_on_oco_completion(
            pair_id, "55", "stop_loss", pair, engine.dispatcher
        )
        await engine.reconcile_flat_side()
        booked = sum(float(c.args[1]) for c in day_total.await_args_list)
        await engine.reconcile_flat_side()
        assert booked == sum(float(c.args[1]) for c in day_total.await_args_list)

    assert [r["pnl"] for r in records.values()] == expected
    assert [r["pnl_unknown"] for r in records.values()] == [
        pnl is None for pnl in expected
    ]
    known = [pnl for pnl in expected if pnl is not None]
    assert booked == pytest.approx(sum(known) - 0.1 * len(known))


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "pair_id,row_id,expected",
    [
        ("reconciled_BTCUSDT_LONG_1", "P1", "P1"),
        ("reconciled_orphan_sl_BTCUSDT_LONG_1", "P1", "P1"),
        ("reconciled_BTCUSDT_LONG_1", None, "reconciled_BTCUSDT_LONG_1"),
        ("P7", "P1", "P7"),
    ],
)
async def test_stop_filled_after_a_restart_closes_the_rows_own_positions_row(
    pair_id: str, row_id: str | None, expected: str
) -> None:
    pair = _stop_pair(pair_id, 1.0)
    positions = MagicMock(record_position_close=AsyncMock())
    dispatcher = MagicMock(position_manager=positions)
    oco = OCOManager(MagicMock(), logging.getLogger("oco-1028"), dispatcher)
    manager = StrategyPositionManager()
    manager.strategy_positions = {"sp1": _row(position_id=row_id)}
    details = {"avgPrice": "90", "executedQty": "1", "orderId": "801"}
    with (
        patch(
            "tradeengine.strategy_position_manager.strategy_position_manager"
        ) as module_manager,
        patch.object(oco, "_fetch_oco_exit_details", return_value=details),
        patch.object(oco, "exact_exit_fill_totals", return_value=None),
        patch.object(oco, "exit_rp", return_value=None),
        patch.object(oco, "_emit_oco_exit_filled_event", AsyncMock()),
    ):
        module_manager.get_strategy_position = manager.get_strategy_position
        module_manager.close_strategy_position = AsyncMock(return_value={})
        await oco._close_position_on_oco_completion(
            pair_id, "55", "stop_loss", pair, dispatcher
        )
    positions.record_position_close.assert_awaited_once()
    call = positions.record_position_close.await_args.kwargs
    assert call["position_id"] == expected


@pytest.mark.asyncio
@pytest.mark.parametrize("engine", [STORED], indirect=True)
async def test_a_mixed_asset_fee_is_shared_by_quantity_too(engine: _Engine) -> None:
    await engine.pm.record_position_close(
        position_id="P1",
        exit_price=90.0,
        exit_qty=4.0,
        exit_order_id="801",
        exit_time=datetime.now(UTC),
        close_reason="stop_loss",
        commission=0.4,
        fee_asset="USDT",
        commission_by_asset={"USDT": 0.4, "BNB": 0.02},
    )
    row = engine.pm.position_records["P1"]
    assert row["final_commission"] == pytest.approx(0.1)
    assert row["exit_commission_by_asset"] == pytest.approx({"USDT": 0.1, "BNB": 0.005})


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "engine,order,prices,expected",
    [
        pytest.param(
            _matched(1), (2, 1), (110.0, 90.0), [10.0, None], id="unmatched_first"
        ),
        pytest.param(
            _matched(1), (1, 2), (110.0, 90.0), [10.0, None], id="unmatched_last"
        ),
        pytest.param(
            _matched(2), (1, 2), (110.0, 90.0), [None, -12.0], id="other_row_first"
        ),
        pytest.param(
            _matched(2), (2, 1), (110.0, 90.0), [None, -12.0], id="other_row_last"
        ),
        pytest.param(
            _matched(1, 2), (1, 2), (110.0, 90.0), [10.0, -12.0], id="all_matched"
        ),
        pytest.param(
            _matched(1, 2),
            (2, 1),
            (110.0, 90.0),
            [10.0, -12.0],
            id="all_matched_reversed",
        ),
        pytest.param(
            _matched(1),
            (3, 2, 1),
            (110.0, 90.0, 90.0),
            [10.0, None, None],
            id="three_rows",
        ),
    ],
    indirect=["engine"],
)
async def test_rows_closed_by_different_orders_never_share_an_average_price(
    engine: _Engine,
    order: tuple[int, ...],
    prices: tuple[float, ...],
    expected: list[float | None],
) -> None:
    """Only the rows the engine booked from their own order have a known profit."""
    if len(prices) == 3:
        engine.pm.position_records["P3"] = _position(
            2, position_id="P3", entry_order_id="903", entry_price=101.0
        )
        engine.spm.strategy_positions["sp3"] = _row(
            2,
            strategy_position_id="sp3",
            entry_order_id=None,
            entry_price=101.0,
            client_order_id="cio-3",
        )
    for record in engine.pm.position_records.values():
        record["entry_quantity"] = 1.0
    exits = {str(n): (f"80{n}", price) for n, price in enumerate(prices, 1)}
    with patch.dict(EXIT, exits):
        for n in order:
            await engine.exit_now(n)
    await engine.reconcile_flat_side()

    rows = list(engine.pm.position_records.values())
    assert [r["status"] for r in rows] == ["closed"] * len(prices)
    assert [r["pnl"] for r in rows] == expected
    assert [r["pnl_unknown"] for r in rows] == [pnl is None for pnl in expected]
    booked = sum(float(c.args[1]) for c in engine.day_total.await_args_list)
    assert booked == pytest.approx(sum(pnl or 0.0 for pnl in expected))
