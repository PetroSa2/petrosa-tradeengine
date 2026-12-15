"""#946: a stop that flattens a whole side books P&L for every row, young ones included."""

from __future__ import annotations

import logging
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from unittest.mock import AsyncMock, MagicMock

import pytest

from tradeengine.open_row_reconciler import OpenRowReconciler

NOW = datetime(2026, 12, 15, 4, 8, 44, tzinfo=UTC)
FILL_TIME = NOW - timedelta(seconds=100)
YOUNG_ENTRY = NOW - timedelta(seconds=130)  # inside the 300 s grace, before the fill
AGED_ENTRY = NOW - timedelta(hours=3)


def _rec(pid, qty, entry, side="SHORT", price=47000.0):
    # The live shape: no entry_quantity, no exit fields; only the open quantity.
    return {
        "position_id": pid,
        "symbol": "BTCUSDT",
        "position_side": side,
        "quantity": qty,
        "entry_price": price,
        "status": "open",
        "entry_time": entry,
    }


def _fill(qty, pnl, fee, side="BUY"):
    return {
        "symbol": "BTCUSDT",
        "id": 1,
        "orderId": 28731042418,
        "side": side,
        "positionSide": "BOTH",
        "price": "45013.2",
        "qty": qty,
        "realizedPnl": pnl,
        "commission": fee,
        "commissionAsset": "USDT",
        "time": int(FILL_TIME.timestamp() * 1000),
    }


async def _run(rows, fills, side="SHORT"):
    pm = MagicMock()
    pm.position_records = {r["position_id"]: r for r in rows}
    pm.record_position_close = AsyncMock(return_value={})
    pm.publish_unattributed_exchange_close = AsyncMock()
    rec = OpenRowReconciler(
        pm,
        mode="close",
        confirm_passes=1,
        clock=lambda: NOW.timestamp(),
        fills_fetcher=AsyncMock(return_value=fills),
    )
    flat = {("BTCUSDT", side): {"positionAmt": "0.0", "markPrice": "45000"}}
    await rec.reconcile(flat)
    return {
        c.kwargs["position_id"]: c.kwargs
        for c in pm.record_position_close.await_args_list
    }


def _net(calls):
    gross = sum(Decimal(str(c["realized_pnl"])) for c in calls.values())
    fees = sum(Decimal(str(c["commission"])) for c in calls.values())
    return gross, fees, gross - fees


@pytest.mark.asyncio
async def test_44_row_stop_books_the_whole_fill_including_the_young_row():
    rows = [_rec(f"r{i}", 0.001, AGED_ENTRY + timedelta(minutes=i)) for i in range(42)]
    rows.append(_rec("big", 0.0054, AGED_ENTRY, price=47300.0))
    rows.append(_rec("d4187b40", 0.0012, YOUNG_ENTRY, price=47500.0))
    calls = await _run(rows, [_fill("0.0486", "102.04855", "0.87506")])
    assert len(calls) == 44
    assert all(c["pnl_unknown"] is False for c in calls.values())
    gross, fees, net = _net(calls)
    assert round(gross, 8) == Decimal("102.04855")
    assert round(fees, 8) == Decimal("0.87506")
    assert round(net, 8) == Decimal("101.17349")


@pytest.mark.asyncio
async def test_4_row_long_stop_books_all_four():
    rows = [_rec(f"l{i}", 0.002, AGED_ENTRY, "LONG", 46000.0) for i in range(3)]
    rows.append(_rec("late", 0.001, YOUNG_ENTRY, "LONG", 46100.0))
    fill = _fill("0.007", "-6.9", "0.126", side="SELL")
    calls = await _run(rows, [fill], side="LONG")
    assert set(calls) == {"l0", "l1", "l2", "late"}
    assert all(c["pnl_unknown"] is False for c in calls.values())
    gross, fees, _ = _net(calls)
    assert round(gross, 8) == Decimal("-6.9")
    assert round(fees, 8) == Decimal("0.126")


@pytest.mark.asyncio
async def test_true_mismatch_stays_refused_and_names_the_rows(caplog):
    rows = [_rec(f"r{i}", 0.001, AGED_ENTRY) for i in range(3)]
    rows.append(_rec("young", 0.001, YOUNG_ENTRY))
    # the exchange closed 0.005, the ledger holds 0.004: not provable
    with caplog.at_level(logging.WARNING, logger="tradeengine.open_row_reconciler"):
        calls = await _run(rows, [_fill("0.005", "10", "0.1")])
    assert set(calls) == {"r0", "r1", "r2"}  # the young row stays open
    assert all(c["pnl_unknown"] is True for c in calls.values())
    assert all(
        c["closure_reason"] == "shared_quantity_mismatch" for c in calls.values()
    )
    text = " ".join(caplog.messages)
    assert "EXTERNAL_CLOSE_REFUSED" in text
    assert "closing_quantity=0.005" in text
    assert "young" in text


def _sell_stop():
    # 12-14: SELL stop 28730573767, 0.0033 at 45240.0, realizedPnl -4.33807, fee 0.05972.
    fill = _fill("0.0033", "-4.33807", "0.05972", side="SELL")
    fill.update(orderId=28730573767, price="45240.0")
    return fill


@pytest.mark.asyncio
async def test_3_row_long_stop_splits_the_exit_fee_pro_rata():
    # own-entry gross: 0.0033 * (45240 - entry) = -4.33807 -> entry = 46554.6...
    entry = 45240.0 + 4.33807 / 0.0033
    rows = [_rec(f"ice{i}", 0.0011, AGED_ENTRY, "LONG", entry) for i in range(3)]
    calls = await _run(rows, [_sell_stop()], side="LONG")
    assert set(calls) == {"ice0", "ice1", "ice2"}
    assert all(c["pnl_unknown"] is False for c in calls.values())
    assert {round(Decimal(str(c["commission"])), 8) for c in calls.values()} == {
        Decimal("0.01990667")
    }
    gross, fees, _ = _net(calls)
    assert round(gross, 5) == Decimal("-4.33807")
    assert round(fees, 8) == Decimal("0.05972")


@pytest.mark.asyncio
async def test_row_already_booked_is_not_booked_twice_and_group_is_refused():
    entry = 45240.0 + 4.33807 / 0.0033
    booked = _rec("ice0", 0.0011, AGED_ENTRY, "LONG", entry)
    booked.update(status="closed", close_reason="stop_loss", final_commission=0.0)
    rows = [booked] + [
        _rec(f"ice{i}", 0.0011, AGED_ENTRY, "LONG", entry) for i in (1, 2)
    ]
    calls = await _run(rows, [_sell_stop()], side="LONG")
    # the closed row is never touched; the other two cannot be split (0.0022 vs 0.0033)
    assert "ice0" not in calls
    assert all(c["pnl_unknown"] is True for c in calls.values())
    assert {c["closure_reason"] for c in calls.values()} == {"shared_quantity_mismatch"}
