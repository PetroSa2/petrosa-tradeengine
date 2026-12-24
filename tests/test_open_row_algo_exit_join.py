"""te#955 part A, live shape of ETHUSDT LONG 2026-12-22 21:39Z (rows 8c765199 / 2c226910 / 4b3bbb84)."""

from __future__ import annotations

import logging
from datetime import UTC, datetime, timedelta
from unittest.mock import AsyncMock, MagicMock

import pytest

from tradeengine.open_row_reconciler import OpenRowReconciler

NOW = datetime(2026, 12, 22, 21, 40, 30, tzinfo=UTC)


def _ms(h, m, s, ms=0):
    return int(
        datetime(2026, 12, 22, h, m, s, ms * 1000, tzinfo=UTC).timestamp() * 1000
    )


def _buy(trade_id, order_id, qty, price, ms):
    return {
        "id": trade_id,
        "orderId": order_id,
        "symbol": "ETHUSDT",
        "side": "BUY",
        "positionSide": "LONG",
        "price": price,
        "qty": qty,
        "realizedPnl": "0",
        "commission": "0.004",
        "commissionAsset": "USDT",
        "time": ms,
    }


# Live shape: the take_profit row closed by the protective-leg path with the ALGO id as
# exit_order_id (the actualOrderId lookup failed), quantity 0, no entry_quantity, pnl_unknown.
def _rows(algo_exit_id="1000000339212335"):
    closed = {
        "position_id": "8c765199",
        "symbol": "ETHUSDT",
        "position_side": "LONG",
        "status": "closed",
        "quantity": 0.0,
        "entry_price": 1467.9185714285713,
        "entry_time": datetime(2026, 12, 22, 10, 8, 44, 401000, tzinfo=UTC),
        "entry_order_id": "16905349079",
        "exit_order_id": algo_exit_id,
        "exit_time": datetime(2026, 12, 22, 21, 39, 24, 995455, tzinfo=UTC),
        "close_reason": "take_profit",
        "close_actor": "protective_leg",
        "pnl_unknown": True,
    }
    opens = [
        {
            "position_id": pid,
            "symbol": "ETHUSDT",
            "position_side": "LONG",
            "status": "open",
            "quantity": 0.014,
            "entry_price": price,
            "entry_order_id": oid,
            "entry_time": t,
        }
        for pid, price, oid, t in (
            (
                "2c226910",
                1468.23,
                "16905352411",
                datetime(2026, 12, 22, 10, 14, 46, 821000, tzinfo=UTC),
            ),
            (
                "4b3bbb84",
                1477.79,
                "16905366567",
                datetime(2026, 12, 22, 10, 40, 51, 482000, tzinfo=UTC),
            ),
        )
    ]
    return [closed, *opens]


TRADES = [
    _buy(367354861, 16905349079, "0.008", "1467.91", _ms(10, 8, 44, 401)),
    _buy(367354862, 16905349079, "0.006", "1467.93", _ms(10, 8, 44, 401)),
    _buy(367356765, 16905352411, "0.014", "1468.23", _ms(10, 14, 46, 821)),
    _buy(367364589, 16905366567, "0.014", "1477.79", _ms(10, 40, 51, 482)),
    {
        "id": 367565594,
        "orderId": 16905824323,
        "symbol": "ETHUSDT",
        "side": "SELL",
        "positionSide": "LONG",
        "price": "1541.43",
        "qty": "0.042",
        "realizedPnl": "2.94491999",
        "commission": "0.02589602",
        "commissionAsset": "USDT",
        "time": _ms(21, 39, 23, 48),
    },
]


async def _run(rows):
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
        fills_fetcher=AsyncMock(return_value=TRADES),
    )
    await rec.reconcile(
        {("ETHUSDT", "LONG"): {"positionAmt": "0.0", "markPrice": "1541.44"}}
    )
    return {
        c.kwargs["position_id"]: c.kwargs
        for c in pm.record_position_close.await_args_list
    }


@pytest.mark.asyncio
async def test_open_rows_booked_when_sibling_closed_by_algo_id():
    calls = await _run(_rows())
    assert set(calls) == {"2c226910", "4b3bbb84"}
    assert all(c["pnl_unknown"] is False for c in calls.values())


@pytest.mark.asyncio
async def test_sibling_closed_long_before_the_fill_stays_out_and_group_refused():
    rows = _rows()
    rows[0]["exit_time"] = datetime(2026, 12, 22, 20, 0, 0, tzinfo=UTC)
    calls = await _run(rows)
    assert all(c["pnl_unknown"] is True for c in calls.values())
    assert {c["closure_reason"] for c in calls.values()} == {"shared_quantity_mismatch"}


def _refused(calls):
    return all(c["pnl_unknown"] is True for c in calls.values()) and {
        c["closure_reason"] for c in calls.values()
    } == {"shared_quantity_mismatch"}


@pytest.mark.asyncio
async def test_sibling_closed_more_than_60s_after_the_fill_is_not_joined():
    rows = _rows()
    rows[0]["exit_time"] = datetime(2026, 12, 22, 21, 40, 24, tzinfo=UTC)  # fill + 61 s
    assert _refused(await _run(rows))


@pytest.mark.asyncio
async def test_sibling_closed_before_the_fill_is_not_joined():
    rows = _rows()
    rows[0]["exit_time"] = datetime(2026, 12, 22, 21, 39, 22, tzinfo=UTC)
    assert _refused(await _run(rows))


@pytest.mark.asyncio
async def test_exit_order_id_of_another_real_fill_is_not_joined():
    # 16905352411 is a real fill order (the entry of an open row), so it is not an unresolved algo id.
    assert _refused(await _run(_rows(algo_exit_id="16905352411")))


@pytest.mark.asyncio
async def test_joined_quantity_sum_must_equal_the_fill_exactly(monkeypatch):
    short = [dict(t) for t in TRADES]
    short[1]["qty"] = "0.005"  # closed row entered 0.013, so 0.013 + 0.028 != 0.042
    monkeypatch.setattr(f"{__name__}.TRADES", short)
    assert _refused(await _run(_rows()))


# The flattening SELL fill in TRADES.
FILL_TIME = datetime(2026, 12, 22, 21, 39, 23, 48000, tzinfo=UTC)
JOIN_LOG = "joined by the algo-id window"


@pytest.mark.asyncio
@pytest.mark.parametrize(("gap_ms", "joins"), [(60_000, True), (60_001, False)])
async def test_join_window_boundary_is_exactly_60s(gap_ms, joins):
    rows = _rows()
    rows[0]["exit_time"] = FILL_TIME + timedelta(milliseconds=gap_ms)
    calls = await _run(rows)
    assert set(calls) == {"2c226910", "4b3bbb84"}
    if joins:
        assert all(c["pnl_unknown"] is False for c in calls.values())
    else:
        assert _refused(calls)


@pytest.mark.asyncio
async def test_sibling_with_known_pnl_is_not_joined():
    rows = _rows()
    rows[0]["pnl_unknown"] = False
    calls = await _run(rows)
    assert set(calls) == {"2c226910", "4b3bbb84"}
    assert _refused(calls)


@pytest.mark.asyncio
@pytest.mark.parametrize("close_reason", ["manual", None])
async def test_sibling_not_closed_by_a_protective_leg_is_not_joined(close_reason):
    rows = _rows()
    rows[0]["close_reason"] = close_reason
    calls = await _run(rows)
    assert set(calls) == {"2c226910", "4b3bbb84"}
    assert _refused(calls)


@pytest.mark.asyncio
async def test_algo_window_join_is_logged_with_ids_and_gap(caplog):
    with caplog.at_level(logging.WARNING, logger="tradeengine.open_row_reconciler"):
        await _run(_rows())
    lines = [r.getMessage() for r in caplog.records if JOIN_LOG in r.getMessage()]
    assert len(lines) == 1
    for part in (
        "row 8c765199 ",
        "exit_order_id=1000000339212335",
        "flattening_order=16905824323",
        "gap_ms=1947",
    ):
        assert part in lines[0]


@pytest.mark.asyncio
async def test_join_by_matching_order_id_is_not_logged_as_a_window_join(caplog):
    with caplog.at_level(logging.WARNING, logger="tradeengine.open_row_reconciler"):
        calls = await _run(_rows(algo_exit_id="16905824323"))
    assert all(c["pnl_unknown"] is False for c in calls.values())
    assert not [r for r in caplog.records if JOIN_LOG in r.getMessage()]
