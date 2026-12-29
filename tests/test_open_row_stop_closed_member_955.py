"""te#955: ETHUSDT SHORT 2026-12-28 23:34Z, whole side flat, one row already closed by its own stop path.

Live shape: row 31f86511 (0.014) was booked by the stop path (exit order = the flattening order,
quantity 0, no entry_quantity, no realized_pnl); the 7 open rows (0.096) were closed by the reconciler
with pnl NULL because the group came to 0.096 against 0.110 of closing fills.
"""

from __future__ import annotations

from datetime import UTC, datetime
from unittest.mock import AsyncMock, MagicMock

import pytest

from tradeengine.open_row_reconciler import OpenRowReconciler

NOW = datetime(2026, 12, 28, 23, 34, 18, tzinfo=UTC)


def _t(h, m, s, ms=0, day=28):
    return datetime(2026, 12, day, h, m, s, ms * 1000, tzinfo=UTC)


def _ms(dt):
    return int(dt.timestamp() * 1000)


def _fill(tid, oid, side, qty, price, dt, pnl="0", fee="0.0086"):
    return {
        "id": tid,
        "orderId": oid,
        "symbol": "ETHUSDT",
        "side": side,
        "positionSide": "SHORT",
        "price": price,
        "qty": qty,
        "realizedPnl": pnl,
        "commission": fee,
        "commissionAsset": "USDT",
        "time": _ms(dt),
    }


# (position_id, entry_order_id, quantity, entry price, entry time)
OPENS = [
    ("7ea9b7d7", "16911653584", 0.014, "1537.07", _t(9, 27, 32, 937)),
    ("fbcd4f23", "16911665874", 0.014, "1536.53", _t(9, 46, 55, 61)),
    ("871492ef", "16911719311", 0.014, "1534.54", _t(11, 4, 14, 182)),
    ("c8805687", "16911742816", 0.014, "1536.46", _t(11, 38, 0, 472)),
    ("7f8ca5cc", "16911922671", 0.013, "1541.65", _t(13, 33, 5, 920)),
    ("7a2571b4", "16911979573", 0.014, "1534.01", _t(14, 38, 9, 784)),
    ("871d0240", "16912068495", 0.013, "1541.25", _t(15, 54, 18, 95)),
]
STOPPED = ("31f86511", "16911578482", 0.014, "1531.75", _t(7, 29, 51, 783))
STOPPED_FILL_AT = _t(
    7, 29, 51, 291
)  # live: the fill is 492 ms before the booked entry_time
FLATTENING = "16912373548"


def _rows(entry_quantity_of_stopped=None):
    rows = [
        {
            "position_id": pid,
            "symbol": "ETHUSDT",
            "position_side": "SHORT",
            "status": "open",
            "quantity": qty,
            "entry_price": float(price),
            "entry_order_id": oid,
            "entry_time": when,
        }
        for pid, oid, qty, price, when in OPENS
    ]
    pid, oid, _qty, price, when = STOPPED
    rows.append(
        {
            "position_id": pid,
            "symbol": "ETHUSDT",
            "position_side": "SHORT",
            "status": "closed",
            "quantity": 0.0,
            "entry_quantity": entry_quantity_of_stopped,
            "entry_price": float(price),
            "entry_order_id": oid,
            "entry_time": when,
            "exit_order_id": FLATTENING,
            "exit_time": _t(23, 32, 47, 145),
            "exit_price": 1574.1,
            "close_reason": "stop_loss",
            "pnl_unknown": False,
        }
    )
    return rows


def _trades():
    out = [
        _fill(1, STOPPED[1], "SELL", "0.014", STOPPED[3], STOPPED_FILL_AT),
        # other side of the hedge: must never count
        {
            **_fill(2, "16911587846", "SELL", "0.118", "1529.33", _t(7, 44, 51)),
            "positionSide": "LONG",
        },
    ]
    for i, (_pid, oid, qty, price, when) in enumerate(OPENS):
        out.append(_fill(10 + i, oid, "SELL", f"{qty}", price, when))
    out.append(
        _fill(
            99,
            FLATTENING,
            "BUY",
            "0.110",
            "1574.10",
            _t(23, 32, 44),
            pnl="-4.12826000",
            fee="0.0692604",
        )
    )
    return sorted(out, key=lambda t: t["time"])


async def _run(rows, trades):
    pm = MagicMock()
    pm.position_records = {r["position_id"]: r for r in rows}
    pm.record_position_close = AsyncMock(return_value={})
    pm.publish_unattributed_exchange_close = AsyncMock()
    pm.record_close_fee_share = AsyncMock(return_value={})
    rec = OpenRowReconciler(
        pm,
        mode="close",
        confirm_passes=1,
        clock=lambda: NOW.timestamp(),
        fills_fetcher=AsyncMock(
            side_effect=lambda symbol, start_ms, *a: [
                t for t in trades if t["time"] >= start_ms
            ]
        ),
    )
    await rec.reconcile(
        {("ETHUSDT", "SHORT"): {"positionAmt": "0.0", "markPrice": "1574.2"}}
    )
    return {
        c.kwargs["position_id"]: c.kwargs
        for c in pm.record_position_close.await_args_list
    }


@pytest.mark.asyncio
async def test_open_rows_booked_when_stopped_sibling_has_no_entry_quantity():
    calls = await _run(_rows(), _trades())
    opens = {o[0] for o in OPENS}
    assert opens <= set(calls)
    assert all(calls[p]["pnl_unknown"] is False for p in opens)
    # Whole group: the stopped row's 0.014 is in the split, so the 7 rows carry 0.096 of the 0.110.
    assert {calls[p]["trade_id"] for p in opens} and all(
        calls[p]["commission"] is not None for p in opens
    )
    assert "31f86511" not in calls  # booked by its own stop path, never booked again


@pytest.mark.asyncio
async def test_entry_fill_missing_keeps_pnl_unknown():
    trades = [t for t in _trades() if t["orderId"] != STOPPED[1]]
    calls = await _run(_rows(), trades)
    assert all(c["pnl_unknown"] is True for c in calls.values())
