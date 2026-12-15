"""#946: a stop that flattens a whole side books P&L for every row, young ones included."""

from __future__ import annotations

import logging
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from unittest.mock import AsyncMock, MagicMock

import pytest

from tradeengine.open_row_reconciler import OpenRowReconciler

LAST: dict = {}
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
    pm.record_close_fee_share = AsyncMock(return_value={})
    rec = OpenRowReconciler(
        pm,
        mode="close",
        confirm_passes=1,
        clock=lambda: NOW.timestamp(),
        fills_fetcher=AsyncMock(return_value=fills),
    )
    flat = {("BTCUSDT", side): {"positionAmt": "0.0", "markPrice": "45000"}}
    await rec.reconcile(flat)
    LAST["pm"] = pm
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


def _entry_fill(order_id, qty, price, side="BUY"):
    return {
        "symbol": "BTCUSDT",
        "id": 2,
        "orderId": order_id,
        "side": side,
        "positionSide": "BOTH",
        "price": str(price),
        "qty": qty,
        "realizedPnl": "0",
        "commission": "0.02",
        "commissionAsset": "USDT",
        "time": int(AGED_ENTRY.timestamp() * 1000),
    }


def _closed_by_stop(pid, entry, side, price, order_id, entry_order_id, fee=0.0):
    # Live shape of a row the stop_loss path closed first: quantity 0, no entry_quantity.
    row = _rec(pid, 0.0, entry, side, price)
    row.update(
        status="closed",
        close_reason="stop_loss",
        exit_order_id=str(order_id),
        exit_time=FILL_TIME,
        final_commission=fee,
        pnl=-1.0,
        pnl_after_fees=-1.0,
        entry_order_id=entry_order_id,
    )
    return row


ICE_ENTRY = 45240.0 + 4.33807 / 0.0033  # own-entry gross of the 3 rows sums to -4.33807


def _sell_stop():
    # 12-14: SELL stop 28730573767, 0.0033 at 45240.0, realizedPnl -4.33807, fee 0.05972.
    fill = _fill("0.0033", "-4.33807", "0.05972", side="SELL")
    fill.update(orderId=28730573767, price="45240.0")
    return fill


def _ice_rows(booked_fee=0.0):
    booked = _closed_by_stop(
        "52819570", AGED_ENTRY, "LONG", ICE_ENTRY, 28730573767, "e1", booked_fee
    )
    rows = [_rec(f"ice{i}", 0.0011, AGED_ENTRY, "LONG", ICE_ENTRY) for i in (1, 2)]
    trades = [_entry_fill("e1", "0.0011", ICE_ENTRY), _sell_stop()]
    return [booked, *rows], trades


@pytest.mark.asyncio
async def test_1214_stop_books_the_two_open_rows_and_the_booked_rows_fee():
    rows, trades = _ice_rows()
    calls = await _run(rows, trades, side="LONG")
    assert set(calls) == {"ice1", "ice2"}  # the booked row is not re-booked
    assert all(c["pnl_unknown"] is False for c in calls.values())
    gross, fees, _ = _net(calls)
    assert round(gross, 5) == round(Decimal("-4.33807") * 2 / 3, 5)
    fee_call = LAST["pm"].record_close_fee_share.await_args
    assert fee_call.kwargs["position_id"] == "52819570"
    share = Decimal(str(fee_call.kwargs["commission"]))
    assert round(share, 8) == Decimal("0.01990667")
    assert round(fees + share, 8) == Decimal("0.05972")
    assert fee_call.kwargs["exit_order_id"] == "28730573767"


@pytest.mark.asyncio
async def test_0649_long_stop_with_one_row_closed_early_books_the_other_three():
    entry = 46000.0
    booked = _closed_by_stop("early", AGED_ENTRY, "LONG", entry, 555, "e9")
    rows = [booked] + [
        _rec(f"l{i}", 0.002, AGED_ENTRY, "LONG", entry) for i in range(3)
    ]
    fill = _fill("0.008", "-7.89", "0.144", side="SELL")
    fill.update(orderId=555, price=str(entry - 7.89 / 0.008))
    calls = await _run(rows, [_entry_fill("e9", "0.002", entry), fill], side="LONG")
    assert set(calls) == {"l0", "l1", "l2"}
    assert all(c["pnl_unknown"] is False for c in calls.values())
    gross, fees, _ = _net(calls)
    assert round(gross, 6) == round(Decimal("-7.89") * 3 / 4, 6)
    assert round(fees, 8) == round(Decimal("0.144") * 3 / 4, 8)
    assert LAST["pm"].record_close_fee_share.await_count == 1


@pytest.mark.asyncio
async def test_closed_row_of_another_order_does_not_join_and_group_stays_refused():
    rows, trades = _ice_rows()
    rows[0]["exit_order_id"] = "999"  # closed by some other order
    calls = await _run(rows, trades, side="LONG")
    assert set(calls) == {"ice1", "ice2"}
    assert all(c["pnl_unknown"] is True for c in calls.values())
    assert {c["closure_reason"] for c in calls.values()} == {"shared_quantity_mismatch"}
    assert LAST["pm"].record_close_fee_share.await_count == 0


@pytest.mark.asyncio
async def test_fee_share_is_booked_once_and_never_rebooks_gross():
    from unittest.mock import patch

    from tradeengine.position_manager import PositionManager

    manager = PositionManager()
    rows, _ = _ice_rows()
    manager.position_records = {"52819570": dict(rows[0])}
    day = FILL_TIME.date().isoformat()
    manager._seed_ledger(day, 0)
    with (
        patch(
            "shared.mysql_client.position_client.update_position",
            new_callable=AsyncMock,
        ) as update,
        patch(
            "tradeengine.position_manager.trading_store.update_daily_pnl",
            new_callable=AsyncMock,
        ),
    ):
        first = await manager.record_close_fee_share(
            "52819570", 0.01990667, "USDT", "28730573767", FILL_TIME
        )
        second = await manager.record_close_fee_share(
            "52819570", 0.01990667, "USDT", "28730573767", FILL_TIME
        )
    assert first is not None and second is None
    assert update.await_count == 1
    assert "pnl" not in update.await_args.args[1]
    record = manager.position_records["52819570"]
    assert record["pnl"] == -1.0
    assert record["final_commission"] == pytest.approx(0.01990667)
    assert record["pnl_after_fees"] == pytest.approx(-1.01990667)
    assert manager._fill_ledger[day] == round(Decimal("-0.01990667"), 8)


@pytest.mark.asyncio
async def test_row_booked_with_its_fee_gets_no_second_fee():
    from tradeengine.position_manager import PositionManager

    manager = PositionManager()
    rows, _ = _ice_rows(booked_fee=0.0199)
    manager.position_records = {"52819570": dict(rows[0])}
    result = await manager.record_close_fee_share(
        "52819570", 0.01990667, "USDT", "28730573767", FILL_TIME
    )
    assert result is None
    assert manager.position_records["52819570"]["final_commission"] == 0.0199


# ---- review of #947: an order that closed an older row before the flatten ----

OLD_ENTRY = AGED_ENTRY - timedelta(hours=2)
OLD_EXIT = AGED_ENTRY - timedelta(hours=1)


def _prior_stop_case(with_same_order_row: bool):
    entry = 46000.0
    old = _closed_by_stop("old1", OLD_ENTRY, "LONG", entry, 111, "e-old")
    old["exit_time"] = OLD_EXIT
    rows = [old, *(_rec(f"n{i}", 0.002, AGED_ENTRY, "LONG", entry) for i in range(2))]
    old_close = _fill("0.002", "-3.0", "0.04", side="SELL")
    old_close.update(orderId=111, time=int(OLD_EXIT.timestamp() * 1000))
    trades = [_entry_fill("e-old", "0.002", entry), old_close]
    qty = 0.004
    if with_same_order_row:
        rows.append(_closed_by_stop("late", AGED_ENTRY, "LONG", entry, 222, "e-late"))
        trades.append(_entry_fill("e-late", "0.002", entry))
        qty = 0.006
    gross = -1.5 * qty / 0.002
    flat = _fill(f"{qty:.3f}", str(gross), str(0.04 * qty / 0.002), side="SELL")
    flat.update(orderId=222, price=str(entry + gross / qty))
    trades.append(flat)
    return rows, trades


@pytest.mark.asyncio
async def test_row_closed_by_an_older_order_does_not_join_and_new_rows_book():
    rows, trades = _prior_stop_case(with_same_order_row=False)
    calls = await _run(rows, trades, side="LONG")
    assert set(calls) == {"n0", "n1"}
    assert all(c["pnl_unknown"] is False for c in calls.values())
    gross, fees, _ = _net(calls)
    assert round(gross, 8) == Decimal("-3.0")
    assert round(fees, 8) == Decimal("0.08")
    assert LAST["pm"].record_close_fee_share.await_count == 0


@pytest.mark.asyncio
async def test_with_an_older_order_present_the_same_order_row_still_joins():
    rows, trades = _prior_stop_case(with_same_order_row=True)
    calls = await _run(rows, trades, side="LONG")
    assert set(calls) == {"n0", "n1"}
    assert all(c["pnl_unknown"] is False for c in calls.values())
    gross, fees, _ = _net(calls)
    assert round(gross, 8) == Decimal("-3.0")
    fee_call = LAST["pm"].record_close_fee_share.await_args
    assert LAST["pm"].record_close_fee_share.await_count == 1
    assert fee_call.kwargs["position_id"] == "late"
    assert fee_call.kwargs["exit_order_id"] == "222"
    assert round(fees + Decimal(str(fee_call.kwargs["commission"])), 8) == Decimal(
        "0.12"
    )


@pytest.mark.asyncio
async def test_row_closed_by_the_flattening_order_before_the_open_rows_entered_is_ignored():
    rows, trades = _prior_stop_case(with_same_order_row=False)
    rows[0]["exit_order_id"] = "222"  # same order id, but it exited before n0/n1 opened
    calls = await _run(rows, trades, side="LONG")
    assert set(calls) == {"n0", "n1"}
    assert all(c["pnl_unknown"] is False for c in calls.values())
    assert LAST["pm"].record_close_fee_share.await_count == 0


# ---- review of #947: same-millisecond ties ----


@pytest.mark.asyncio
async def test_same_millisecond_older_order_loses_the_tie_to_the_higher_trade_id():
    entry = 46000.0
    fill_ms = int(FILL_TIME.timestamp() * 1000)
    # old1 was closed by order 111 in the same millisecond as the flattening order 222.
    old = _closed_by_stop("old1", AGED_ENTRY, "LONG", entry, 111, "e-old")
    rows = [old, *(_rec(f"n{i}", 0.002, AGED_ENTRY, "LONG", entry) for i in range(2))]
    older = _fill("0.002", "-1.5", "0.04", side="SELL")
    older.update(orderId=111, id=10, time=fill_ms, price=str(entry - 750))
    flat = _fill("0.004", "-3.0", "0.08", side="SELL")
    flat.update(orderId=222, id=11, time=fill_ms, price=str(entry - 750))
    # Listed with the flattening fill first, so a plain max on time would pick 111.
    trades = [_entry_fill("e-old", "0.002", entry), flat, older]
    calls = await _run(rows, trades, side="LONG")
    assert set(calls) == {"n0", "n1"}
    # old1 must not join: 111 is not the flattening order, so its fee is never booked.
    assert LAST["pm"].record_close_fee_share.await_count == 0
    # 111's fill is still inside the window, so the group cannot be proven: refused.
    assert all(c["pnl_unknown"] is True for c in calls.values())


@pytest.mark.asyncio
async def test_row_that_exited_in_the_entry_millisecond_does_not_join():
    rows, trades = _prior_stop_case(with_same_order_row=False)
    tie = _closed_by_stop("tie", OLD_ENTRY, "LONG", 46000.0, 222, "e-tie")
    tie["exit_time"] = AGED_ENTRY  # same millisecond as the earliest open entry
    rows.append(tie)
    trades.insert(0, _entry_fill("e-tie", "0.002", 46000.0))
    calls = await _run(rows, trades, side="LONG")
    assert set(calls) == {"n0", "n1"}
    assert all(c["pnl_unknown"] is False for c in calls.values())
    assert LAST["pm"].record_close_fee_share.await_count == 0
