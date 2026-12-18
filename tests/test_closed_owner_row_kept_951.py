"""#951: the 30 s store sync must keep the already-closed owner row for the whole-side join.

Real shape of the 2026-12-16 20:00 ETHUSDT SHORT stop (exchange order 16899834037): one 0.203 fill,
12 open rows holding 0.187 (7 x 0.016 and 5 x 0.015, the last one inside the grace period) and the
owner row (spread_liquidity, 0.016) already closed by its own stop_loss path. A closed row has
quantity 0.0 and no entry_quantity. data-manager answers 404 to a PATCH of a closed row.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from decimal import Decimal
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from shared.retry import PersistResult
from tradeengine import position_manager as pm_module
from tradeengine.open_row_reconciler import OpenRowReconciler
from tradeengine.position_manager import PositionManager

# Times keep the live offsets (stop 98 s before the reconcile pass, owner booked 2 s later) but are
# relative to now, because the sync ages closed records out by the wall clock.
NOW = datetime.now(UTC).replace(microsecond=0)
FILL_TIME = NOW - timedelta(seconds=98)
OWNER_EXIT = NOW - timedelta(seconds=96)
AGED = NOW - timedelta(hours=3, minutes=20)
YOUNG = NOW - timedelta(seconds=258)  # inside the 300 s grace, before the fill
CLOSE_ORDER = 16899834037
OWNER_ENTRY_ORDER = "16899709353"
EXIT_PRICE = Decimal("1351.0")
OWNER_ID = "8c6ea32f-eb82-4d90-a2d3-66e2663572ae"
QTYS = ["0.016"] * 7 + ["0.015"] * 5


def _open_row(i, qty):
    return {
        "position_id": f"open-{i}",
        "symbol": "ETHUSDT",
        "position_side": "SHORT",
        "quantity": float(qty),
        "entry_price": 1330.0 + i,
        "status": "open",
        "entry_time": YOUNG if i == 11 else AGED + timedelta(minutes=i),
        "strategy_id": "unknown",
    }


def _owner_row():
    # Live shape of a row the stop_loss path closed first: quantity 0, no entry_quantity.
    return {
        "position_id": OWNER_ID,
        "symbol": "ETHUSDT",
        "position_side": "SHORT",
        "quantity": 0.0,
        "entry_price": 1329.5,
        "status": "closed",
        "entry_time": AGED,
        "strategy_id": "spread_liquidity",
        "close_reason": "stop_loss",
        "close_actor": "protective_leg",
        "exit_order_id": str(CLOSE_ORDER),
        "exit_time": OWNER_EXIT,
        "entry_order_id": OWNER_ENTRY_ORDER,
        "pnl": -0.7184,
    }


def _records(with_owner=True):
    rows = [_open_row(i, q) for i, q in enumerate(QTYS)]
    if with_owner:
        rows.append(_owner_row())
    return {r["position_id"]: r for r in rows}


def _fills():
    members = [
        (Decimal(str(r["entry_price"])), Decimal(str(r["quantity"])))
        for r in _records(False).values()
    ]
    members.append((Decimal("1329.5"), Decimal("0.016")))
    realized = sum((entry - EXIT_PRICE) * qty for entry, qty in members)
    closing = {
        "symbol": "ETHUSDT",
        "id": 360787900,
        "orderId": CLOSE_ORDER,
        "side": "BUY",
        "positionSide": "SHORT",
        "price": str(EXIT_PRICE),
        "qty": "0.203",
        "realizedPnl": str(realized),
        "commission": "0.1371",
        "commissionAsset": "USDT",
        "time": int(FILL_TIME.timestamp() * 1000),
    }
    owner_entry = {
        "symbol": "ETHUSDT",
        "id": 360700001,
        "orderId": int(OWNER_ENTRY_ORDER),
        "side": "SELL",
        "positionSide": "SHORT",
        "price": "1329.5",
        "qty": "0.016",
        "realizedPnl": "0",
        "commission": "0.01",
        "commissionAsset": "USDT",
        "time": int(AGED.timestamp() * 1000),
    }
    return [owner_entry, closing], realized


def _manager(records):
    pm = PositionManager(exchange=MagicMock())
    pm.position_records = records
    return pm


def _store(calls, closed_status):
    async def update_position(position_id, fields):
        calls.append(position_id)
        if position_id == OWNER_ID:
            return PersistResult(
                ok=closed_status == 200,
                operation="update_position",
                status_code=closed_status,
            )
        return PersistResult(ok=True, operation="update_position")

    return (
        patch.object(pm_module.position_client, "_legacy_override", return_value=None),
        patch.object(pm_module.position_client, "update_position", update_position),
        patch.object(
            pm_module.position_client,
            "update_daily_pnl",
            AsyncMock(return_value=PersistResult(ok=True, operation="x")),
        ),
    )


async def _sync(pm, closed_status):
    calls: list[str] = []
    p = _store(calls, closed_status)
    with p[0], p[1], p[2]:
        await pm._sync_positions_to_store()
    return calls


async def _reconcile(records):
    pm = MagicMock()
    pm.position_records = records
    pm.record_position_close = AsyncMock(return_value={})
    pm.publish_unattributed_exchange_close = AsyncMock()
    pm.record_close_fee_share = AsyncMock(return_value={})
    fills, realized = _fills()
    rec = OpenRowReconciler(
        pm,
        mode="close",
        confirm_passes=1,
        clock=lambda: NOW.timestamp(),
        fills_fetcher=AsyncMock(return_value=fills),
    )
    await rec.reconcile(
        {("ETHUSDT", "SHORT"): {"positionAmt": "0.0", "markPrice": "1351"}}
    )
    booked = {
        c.kwargs["position_id"]: c.kwargs
        for c in pm.record_position_close.await_args_list
    }
    return booked, realized


@pytest.mark.asyncio
async def test_404_for_the_closed_owner_keeps_it_and_the_group_books_pro_rata():
    pm = _manager(_records())
    sent = await _sync(pm, 404)
    assert OWNER_ID in sent  # the sync did try the closed row, data-manager said 404
    assert OWNER_ID in pm.position_records
    booked, realized = await _reconcile(pm.position_records)
    assert set(booked) == {f"open-{i}" for i in range(12)}
    assert OWNER_ID not in booked  # never booked a second time
    assert all(c["closure_reason"] == "pro_rata_shared" for c in booked.values())
    assert all(c["pnl_unknown"] is False for c in booked.values())
    assert sum(Decimal(str(c["exit_qty"])) for c in booked.values()) == Decimal("0.187")
    owner_share = (Decimal("1329.5") - EXIT_PRICE) * Decimal("0.016")
    total = sum(Decimal(str(c["realized_pnl"])) for c in booked.values()) + owner_share
    assert abs(total - realized) < Decimal("0.0001")


@pytest.mark.asyncio
async def test_without_the_owner_the_group_stays_refused_and_nothing_is_forced():
    booked, _ = await _reconcile(_records(with_owner=False))
    assert set(booked) == {f"open-{i}" for i in range(11)}  # the young row stays open
    assert all(
        c["closure_reason"] == "shared_quantity_mismatch" for c in booked.values()
    )
    assert all(c["pnl_unknown"] is True for c in booked.values())


@pytest.mark.asyncio
async def test_200_for_a_closed_record_syncs_and_keeps_it():
    pm = _manager(_records())
    sent = await _sync(pm, 200)
    assert OWNER_ID in sent
    assert OWNER_ID in pm.position_records
    assert pm._synced_fingerprints[OWNER_ID][0] == pm._record_fingerprint(
        pm.position_records[OWNER_ID]
    )


@pytest.mark.asyncio
async def test_404_for_an_open_record_still_drops_it():
    records = _records()
    pm = _manager(records)
    calls: list[str] = []

    async def update_position(position_id, fields):
        calls.append(position_id)
        return PersistResult(ok=False, operation="update_position", status_code=404)

    with (
        patch.object(pm_module.position_client, "_legacy_override", return_value=None),
        patch.object(pm_module.position_client, "update_position", update_position),
        patch.object(
            pm_module.position_client,
            "update_daily_pnl",
            AsyncMock(return_value=PersistResult(ok=True, operation="x")),
        ),
    ):
        await pm._sync_positions_to_store()
    assert "open-0" in calls
    assert (
        "open-0" not in pm.position_records
    )  # unchanged: an open row with no store row is dropped


@pytest.mark.asyncio
async def test_closed_records_age_out_after_the_retention_window():
    old = _owner_row()
    old.update(position_id="old-owner", exit_time=NOW - timedelta(hours=3))
    no_time = _owner_row()
    no_time.update(position_id="no-exit-time", exit_time=None)
    records = _records()
    records["old-owner"] = old
    records["no-exit-time"] = no_time
    pm = _manager(records)
    pm.last_reconcile_ok_at = NOW  # a pass finished after the old row's exit
    await _sync(pm, 404)
    assert (
        OWNER_ID in pm.position_records
    )  # under two minutes after its close: inside the window
    assert "old-owner" not in pm.position_records
    assert "no-exit-time" not in pm.position_records
    assert "open-0" in pm.position_records


@pytest.mark.asyncio
async def test_closed_record_kept_past_window_until_a_reconcile_pass_finishes():
    old = _owner_row()
    old.update(position_id="old-owner", exit_time=NOW - timedelta(hours=3))
    ancient = _owner_row()
    ancient.update(position_id="ancient", exit_time=NOW - timedelta(hours=25))
    records = _records()
    records["old-owner"] = old
    records["ancient"] = ancient
    pm = _manager(records)
    await _sync(pm, 404)  # no pass has run: the reconciler is delayed
    assert "old-owner" in pm.position_records
    assert "ancient" not in pm.position_records  # the hard upper bound still prunes
    pm.last_reconcile_ok_at = NOW - timedelta(hours=4)  # a pass before the exit
    await _sync(pm, 404)
    assert "old-owner" in pm.position_records
    pm.last_reconcile_ok_at = NOW
    await _sync(pm, 404)
    assert "old-owner" not in pm.position_records


@pytest.mark.asyncio
async def test_reconcile_pass_marks_the_manager():
    pm = MagicMock()
    pm.position_records = {}
    pm.last_reconcile_ok_at = None
    rec = OpenRowReconciler(pm, mode="close")
    await rec.reconcile({})
    assert pm.last_reconcile_ok_at is not None
