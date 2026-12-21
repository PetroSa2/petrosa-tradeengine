"""Whole-side stop closes: an old booked fill in the look-back window must not block the group."""

from __future__ import annotations

from typing import Any

from tradeengine.external_close_fills import (
    PNL_SOURCE_UNATTRIBUTED,
    attribute_shared_closing_fills,
)

T0 = 1_766_000_000_000  # ms


def _member(pid: str, entry_ms: int, qty: float | None, **extra: Any) -> dict[str, Any]:
    row: dict[str, Any] = {
        "strategy_position_id": pid,
        "symbol": "BTCUSDT",
        "side": "SHORT",
        "entry_time": entry_ms,
        "entry_price": 45000.0,
    }
    if qty is not None:
        row["entry_quantity"] = qty
    row.update(extra)
    return row


def _buy(order_id: int, qty: str, at_ms: int, trade_id: int) -> dict[str, Any]:
    return {
        "symbol": "BTCUSDT",
        "id": trade_id,
        "orderId": order_id,
        "side": "BUY",
        "positionSide": "BOTH",
        "price": "45000.0",
        "qty": qty,
        "realizedPnl": "0",
        "commission": "0.01",
        "commissionAsset": "USDT",
        "time": at_ms,
    }


def _group() -> list[dict[str, Any]]:
    return [_member(f"m{i}", T0 + i * 1000, 0.0011) for i in range(3)]


def _sell(order_id: int, qty: str, at_ms: int, trade_id: int) -> dict[str, Any]:
    fill = _buy(order_id, qty, at_ms, trade_id)
    fill["side"] = "SELL"
    return fill


def test_old_booked_fill_inside_the_window_is_ignored() -> None:
    # Live shape: a foreign row opened (order 110) and closed (111) while the group was building.
    group = [
        _member(f"m{i}", T0 + i * 1000, 0.0011, entry_order_id=str(900 + i))
        for i in range(3)
    ]
    foreign_open = _sell(110, "0.0011", T0 + 1400, 3)
    old = _buy(111, "0.0011", T0 + 1500, 1)  # exit of a row that is already booked
    flat = _buy(222, "0.0033", T0 + 60_000, 2)
    result = attribute_shared_closing_fills(
        group[0], [foreign_open, old, flat], group, None
    )
    assert result["pnl_source"] != PNL_SOURCE_UNATTRIBUTED
    assert result["exit_order_ids"] == ["222"]


def test_flattening_split_over_two_orders_is_still_refused() -> None:
    group = [
        _member(f"m{i}", T0 + i * 1000, 0.0011, entry_order_id=str(900 + i))
        for i in range(3)
    ]
    foreign_open = _sell(110, "0.0011", T0 + 1400, 4)
    old = _buy(111, "0.0011", T0 + 1500, 1)
    first = _buy(221, "0.0016", T0 + 1800, 2)  # before the last member opened
    second = _buy(222, "0.0017", T0 + 60_500, 3)
    result = attribute_shared_closing_fills(
        group[0], [foreign_open, old, first, second], group, None
    )
    assert result["pnl_source"] == PNL_SOURCE_UNATTRIBUTED


def test_flattening_order_that_began_before_the_last_member_is_still_not_concurrent() -> (
    None
):
    flat = _buy(222, "0.0033", T0 + 1500, 2)
    group = _group()
    result = attribute_shared_closing_fills(group[0], [flat], group, None)
    assert result["reason"] == "shared_not_concurrent"


def test_closed_member_with_zero_quantity_is_lifted_from_its_entry_fill() -> None:
    # Live shape of a row the stop path closed first: no entry quantity, exit_quantity 0.
    group = _group()
    closed = _member("c", T0, None, exit_quantity=0, entry_order_id="900")
    entry = _buy(900, "0.0011", T0, 5)
    entry["side"] = "SELL"
    flat = _buy(222, "0.0044", T0 + 60_000, 2)
    group.append(closed)
    result = attribute_shared_closing_fills(group[0], [entry, flat], group, None)
    assert result["pnl_source"] != PNL_SOURCE_UNATTRIBUTED


def test_closed_member_without_its_entry_fill_stays_refused() -> None:
    group = _group()
    group.append(_member("c", T0, None, exit_quantity=0, entry_order_id="900"))
    flat = _buy(222, "0.0044", T0 + 60_000, 2)
    result = attribute_shared_closing_fills(group[0], [flat], group, None)
    assert result["reason"] == "shared_quantity_mismatch"


def _two() -> list[dict[str, Any]]:
    return [
        _member("a", T0, 0.0011, entry_order_id="900"),
        _member("b", T0 + 2000, 0.0011, entry_order_id="901"),
    ]


def test_unproven_old_fill_before_last_open_is_not_concurrent() -> None:
    # A closed at +1500, before B opened: they never coexisted, so no blended exit.
    group = _two()
    old = _buy(111, "0.0011", T0 + 1500, 1)
    last = _buy(222, "0.0022", T0 + 60_000, 2)
    result = attribute_shared_closing_fills(group[0], [old, last], group, None)
    assert result["reason"] == "shared_not_concurrent"


def test_old_plus_last_equal_to_group_is_refused() -> None:
    group = _two()
    old = _buy(111, "0.0011", T0 + 1500, 1)
    last = _buy(222, "0.0011", T0 + 60_000, 2)
    result = attribute_shared_closing_fills(group[0], [old, last], group, None)
    assert result["reason"] == "shared_not_concurrent"


def _priced(fill: dict[str, Any], price: str, pnl: str) -> dict[str, Any]:
    fill["price"] = price
    fill["realizedPnl"] = pnl
    return fill


def test_probe3_coincident_foreign_sell_and_early_close_is_refused() -> None:
    # A (entry 45000) closes early at 45500; an unrelated same-size SELL came before it; B (entry
    # 45200) opens later; the stop fills both at 45800. The exchange's own pnl for the stop is
    # (45000 - 45800) * 0.0011 + (45200 - 45800) * 0.0011 = -1.54, so the P&L check cannot refuse.
    a = _member("a", T0, 0.0011, entry_order_id="900")
    b = _member("b", T0 + 2000, 0.0011, entry_order_id="901", entry_price=45200.0)
    foreign_open = _priced(_sell(110, "0.0011", T0 + 500, 3), "45000.0", "0")
    early = _priced(_buy(111, "0.0011", T0 + 1500, 1), "45500.0", "-0.55")
    stop = _priced(_buy(222, "0.0022", T0 + 60_000, 2), "45800.0", "-1.54")
    result = attribute_shared_closing_fills(
        a, [foreign_open, early, stop], [a, b], None
    )
    assert result["reason"] == "shared_not_concurrent"


def test_probe3_equal_prices_with_fees_is_refused() -> None:
    group = _two()
    trades = [
        _sell(110, "0.0011", T0 + 500, 3),
        _buy(111, "0.0011", T0 + 1500, 1),
        _buy(222, "0.0022", T0 + 60_000, 2),
    ]
    result = attribute_shared_closing_fills(group[0], trades, group, None)
    assert result["reason"] == "shared_not_concurrent"


def test_live_shape_with_many_members_and_foreign_cycle_is_booked() -> None:
    group = [
        _member(f"m{i}", T0 + i * 1000, 0.0011, entry_order_id=str(900 + i))
        for i in range(4)
    ]
    trades = [
        _sell(110, "0.0011", T0 + 2400, 3),
        _buy(111, "0.0011", T0 + 2500, 1),
        _buy(222, "0.0044", T0 + 60_000, 2),
    ]
    result = attribute_shared_closing_fills(group[0], trades, group, None)
    assert result["exit_order_ids"] == ["222"]


def test_one_opener_justifies_only_one_old_fill() -> None:
    group = [
        _member(f"m{i}", T0 + i * 1000, 0.0011, entry_order_id=str(900 + i))
        for i in range(4)
    ]
    trades = [
        _sell(110, "0.0011", T0 + 2400, 3),
        _buy(111, "0.0011", T0 + 2500, 1),
        _buy(112, "0.0011", T0 + 2600, 4),
        _buy(222, "0.0044", T0 + 60_000, 2),
    ]
    result = attribute_shared_closing_fills(group[0], trades, group, None)
    assert result["reason"] == "shared_not_concurrent"
