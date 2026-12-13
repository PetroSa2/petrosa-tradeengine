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
