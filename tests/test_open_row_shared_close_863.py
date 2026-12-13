"""#863: a shared external close books realized P&L despite a dust row and missing entry quantities."""

from __future__ import annotations

import logging
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from tradeengine import open_row_reconciler
from tradeengine.external_close_fills import attribute_closing_fills
from tradeengine.open_row_reconciler import OpenRowReconciler, RowAction, RowPlan

T0 = datetime(2026, 12, 10, 12, 0, tzinfo=UTC)
FILL_MS = int((T0 + timedelta(hours=4, minutes=2, seconds=19)).timestamp() * 1000)


def _row(spid: str, qty: str, price: str = "49936.3") -> dict:
    return {
        "strategy_position_id": spid,
        "symbol": "BTCUSDT",
        "side": "SHORT",
        "entry_quantity": qty,
        "exit_quantity": "0",
        "entry_price": price,
        "entry_time": T0
        + timedelta(minutes=int(spid[1:]) if spid[1:].isdigit() else 0),
    }


def _fill(qty: str, pnl: str) -> dict:
    return {
        "symbol": "BTCUSDT",
        "id": 1,
        "orderId": 9001,
        "side": "BUY",
        "positionSide": "BOTH",
        "price": "47343.7",
        "qty": qty,
        "realizedPnl": pnl,
        "commission": "0.78",
        "commissionAsset": "USDT",
        "time": FILL_MS,
    }


def _case_1210(dust: str = "3.07e-17") -> list[dict]:
    # 37 x 0.001 + 0.004 = 0.041 (the 12-10 BTC take-profit), plus a float-dust row: 39 rows.
    rows = [_row(f"r{i}", "0.001") for i in range(37)]
    rows.append(_row("r37", "0.004"))
    rows.append(_row("r38", dust))
    return rows


def test_1210_case_books_exchange_pnl_pro_rata_and_logs_residual(caplog):
    rows = _case_1210()
    trades = [_fill("0.041", "106.29573")]
    with caplog.at_level(logging.INFO, logger="tradeengine.external_close_fills"):
        closures = [
            attribute_closing_fills(r, trades, rows, closing_group=rows) for r in rows
        ]
    live = [
        c
        for r, c in zip(rows, closures, strict=True)
        if r["strategy_position_id"] != "r38"
    ]
    assert {c["reason"] for c in live} == {"pro_rata_shared"}
    assert round(sum(c["realized_pnl"] for c in live), 12) == Decimal("106.29573")
    assert closures[-1]["reason"] == "dust_residual"
    assert closures[-1]["realized_pnl"] == Decimal("0")
    assert any(
        "residual=" in m and "SHARED_EXCHANGE_CLOSE_ALLOCATED" in m
        for m in caplog.messages
    )


def test_dust_row_closes_at_zero_pnl_with_the_fills_exit_price():
    rows = _case_1210()
    closure = attribute_closing_fills(
        rows[-1], [_fill("0.041", "106.29573")], rows, closing_group=rows
    )
    assert closure["reason"] == "dust_residual"
    assert closure["realized_pnl"] == Decimal("0")
    assert closure["exit_price"] == Decimal("47343.7")


def test_row_left_open_is_still_refused():
    rows = _case_1210()
    # the exchange closed 0.040 only: one 0.001 row is still open on the exchange
    closure = attribute_closing_fills(
        rows[0], [_fill("0.040", "103.7")], rows, closing_group=rows
    )
    assert closure["pnl_source"] == "unattributed"
    assert closure["reason"] == "shared_quantity_mismatch"


def test_amount_over_tolerance_is_still_refused():
    rows = _case_1210()
    closure = attribute_closing_fills(
        rows[0], [_fill("0.041", "96.0")], rows, closing_group=rows
    )
    assert closure["pnl_source"] == "unattributed"
    assert closure["reason"] == "shared_pnl_mismatch"


@pytest.mark.asyncio
async def test_entry_quantity_comes_from_the_position_record_when_missing():
    now = T0 + timedelta(hours=6)
    records = {
        pid: {
            "position_id": pid,
            "symbol": "BTCUSDT",
            "position_side": "SHORT",
            "quantity": 0.002,
            "entry_price": 49936.3,
            "status": "open",
            "entry_time": T0,
        }
        for pid in ("a", "b")
    }
    pm = MagicMock()
    pm.position_records = records
    rec = OpenRowReconciler(
        pm,
        mode="close",
        confirm_passes=1,
        clock=lambda: now.timestamp(),
        fills_fetcher=AsyncMock(return_value=[]),
    )
    plan = RowPlan("BTCUSDT", "SHORT", 0.0, 0.004, 0.004)
    plan.actions = [RowAction(p, "close", 0.002, 0.002) for p in ("a", "b")]
    seen: list[dict] = []

    async def fake_fetch(fetcher, row, same_side, cache, closing_group=None):
        seen.append(row)
        return {"pnl_source": "unattributed", "reason": "x"}

    with patch.object(open_row_reconciler, "fetch_closure", fake_fetch):
        await rec._closures(plan)
    assert [r["entry_quantity"] for r in seen] == [0.002, 0.002]
    assert [r["exit_quantity"] for r in seen] == [0, 0]


# ---- reconciler level (review of #938) ----

NOW = datetime(2026, 11, 6, 12, 30, tzinfo=UTC)
ENTRY = NOW - timedelta(hours=2)


def _rec(pid: str, qty: float, minutes: int = 0, **extra) -> dict:
    return {
        "position_id": pid,
        "symbol": "BTCUSDT",
        "position_side": "SHORT",
        "quantity": qty,
        "entry_price": 49936.3,
        "status": "open",
        "entry_time": ENTRY + timedelta(minutes=minutes),
        **extra,
    }


def _btc_fill(qty: str, pnl: str) -> dict:
    return {
        "symbol": "BTCUSDT",
        "id": 1,
        "orderId": 777,
        "side": "BUY",
        "positionSide": "BOTH",
        "price": "47343.7",
        "qty": qty,
        "realizedPnl": pnl,
        "commission": "0.78",
        "commissionAsset": "USDT",
        "time": int((ENTRY + timedelta(minutes=90)).timestamp() * 1000),
    }


_FLAT = {("BTCUSDT", "SHORT"): {"positionAmt": "0.0", "markPrice": "47000"}}


def _reconciler(pm, fills) -> OpenRowReconciler:
    return OpenRowReconciler(
        pm,
        mode="close",
        confirm_passes=1,
        clock=lambda: NOW.timestamp(),
        fills_fetcher=AsyncMock(return_value=fills),
    )


def _mock_pm(rows: list[dict]) -> MagicMock:
    pm = MagicMock()
    pm.position_records = {r["position_id"]: r for r in rows}
    pm.record_position_close = AsyncMock(return_value={})
    pm.publish_unattributed_exchange_close = AsyncMock()
    return pm


@pytest.mark.asyncio
async def test_sub_epsilon_dust_row_does_not_block_the_group():
    # fill 0.10 x (49936.3 - 47343.7) = 259.26; the dust row (3.07e-17) is not in the plan.
    rows = [_rec("a", 0.05), _rec("b", 0.05, 5), _rec("d", 3.07e-17, 10)]
    pm = _mock_pm(rows)
    await _reconciler(pm, [_btc_fill("0.10", "259.26")]).reconcile(_FLAT)
    closes = [c.kwargs for c in pm.record_position_close.await_args_list]
    assert [c["position_id"] for c in closes] == ["a", "b"]
    assert all(c["pnl_unknown"] is False for c in closes)
    assert all(c["closure_reason"] == "pro_rata_shared" for c in closes)


@pytest.mark.asyncio
async def test_38_rows_without_entry_quantity_book_the_exchange_pnl():
    rows = [_rec(f"r{i:02d}", 0.001, i) for i in range(37)] + [_rec("r37", 0.004, 37)]
    pm = _mock_pm(rows)
    await _reconciler(pm, [_btc_fill("0.041", "106.29573")]).reconcile(_FLAT)
    closes = [c.kwargs for c in pm.record_position_close.await_args_list]
    assert len(closes) == 38
    assert all(c["pnl_unknown"] is False for c in closes)
    assert round(sum(Decimal(str(c["realized_pnl"])) for c in closes), 8) == Decimal(
        "106.29573"
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("dust_at", [0, 1, 2])
async def test_real_position_manager_books_dust_first_middle_and_last(dust_at):
    from tradeengine.position_manager import PositionManager

    # 3e-9 is above the planner's threshold (1e-9) and rounds to 0 at 8 places: a dust row in the plan.
    rows = [_rec("a", 0.05, 0), _rec("b", 0.05, 5)]
    rows.insert(dust_at, _rec("d", 3e-9, 10 + dust_at))
    for i, r in enumerate(rows):
        r["entry_time"] = ENTRY + timedelta(minutes=i)
    pm = PositionManager()
    pm.position_records = {r["position_id"]: r for r in rows}
    pm.publish_unattributed_exchange_close = AsyncMock()  # type: ignore[method-assign]
    with patch(
        "tradeengine.position_manager.position_client.update_position",
        new=AsyncMock(return_value=MagicMock(ok=True)),
    ) as update:
        await _reconciler(pm, [_btc_fill("0.10", "259.26")]).reconcile(_FLAT)
    closed = [
        c.args[1] for c in update.await_args_list if c.args[1].get("status") == "closed"
    ]
    assert len(closed) == 3  # the dust row is not dropped as a duplicate
    assert all(r["status"] == "closed" for r in pm.position_records.values())


@pytest.mark.asyncio
async def test_partly_closed_open_row_keeps_exit_quantity_unknown():
    now = T0 + timedelta(hours=6)
    rec_row = {
        "position_id": "a",
        "symbol": "BTCUSDT",
        "position_side": "SHORT",
        "quantity": 0.002,  # remainder after a partial close
        "entry_price": 49936.3,
        "status": "open",
        "entry_time": T0,
        "exit_order_id": "555",
        "exit_time": T0 + timedelta(hours=1),
    }
    pm = MagicMock()
    pm.position_records = {"a": rec_row}
    rec = OpenRowReconciler(
        pm,
        mode="close",
        confirm_passes=1,
        clock=lambda: now.timestamp(),
        fills_fetcher=AsyncMock(return_value=[]),
    )
    plan = RowPlan("BTCUSDT", "SHORT", 0.0, 0.002, 0.002)
    plan.actions = [RowAction("a", "close", 0.002, 0.002)]
    seen: list[dict] = []

    async def fake_fetch(fetcher, row, same_side, cache, closing_group=None):
        seen.append(row)
        return {"pnl_source": "unattributed", "reason": "x"}

    with patch.object(open_row_reconciler, "fetch_closure", fake_fetch):
        await rec._closures(plan)
    assert seen[0]["exit_quantity"] is None


@pytest.mark.asyncio
async def test_refused_row_logs_its_reason(caplog):
    rows = [_rec("a", 0.05), _rec("b", 0.05, 5)]
    pm = _mock_pm(rows)
    with caplog.at_level(logging.WARNING, logger="tradeengine.open_row_reconciler"):
        await _reconciler(pm, [_btc_fill("0.10", "5.0")]).reconcile(_FLAT)
    msgs = [m for m in caplog.messages if "EXTERNAL_CLOSE_REFUSED" in m]
    assert len(msgs) == 2
    assert all("reason=shared_pnl_mismatch" in m for m in msgs)
