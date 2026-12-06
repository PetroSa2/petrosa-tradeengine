"""#831: fills closing a shared exchange position are split pro rata, or not at all."""

from datetime import UTC, datetime, timedelta
from decimal import Decimal

from tradeengine.external_close_fills import attribute_closing_fills

T0 = datetime(2026, 11, 25, 12, 0, tzinfo=UTC)


def _pos(
    spid, side="LONG", qty="0.01", price="50000", minutes=0, exited="0", order=None
):
    return {
        "strategy_position_id": spid,
        "symbol": "BTCUSDT",
        "side": side,
        "entry_quantity": qty,
        "exit_quantity": exited,
        "entry_price": price,
        "entry_time": T0 + timedelta(minutes=minutes),
        "entry_order_id": order,
    }


def _fill(
    tid, side, qty, price, minutes, pnl, commission="0.02", asset="USDT", order=None
):
    return {
        "symbol": "BTCUSDT",
        "id": tid,
        "orderId": order or 9000 + tid,
        "side": side,
        "positionSide": "BOTH",
        "price": price,
        "qty": qty,
        "realizedPnl": pnl,
        "commission": commission,
        "commissionAsset": asset,
        "time": int((T0 + timedelta(minutes=minutes)).timestamp() * 1000),
    }


def test_long_group_split_by_quantity_with_own_entry_prices():
    a = _pos("a", qty="0.03", price="50000")
    b = _pos("b", qty="0.01", price="52000", minutes=10)
    # the exchange averaged the entries at 50500: (51000-50500)*0.02 and (53000-50500)*0.02
    trades = [
        _fill(1, "SELL", "0.02", "51000", 30, "10", commission="0.04"),
        _fill(2, "SELL", "0.02", "53000", 31, "50", commission="0.04"),
    ]
    closure_a = attribute_closing_fills(a, trades, [a, b], closing_group=[a, b])
    closure_b = attribute_closing_fills(b, trades, [a, b], closing_group=[a, b])

    for closure in (closure_a, closure_b):
        assert closure["pnl_source"] == "exchange_fills"
        assert closure["reason"] == "pro_rata_shared"
        assert closure["exit_price"] == Decimal("52000")
        assert closure["fills"] == []  # no group amounts repeated per row
        assert closure["exit_order_ids"] == ["9001", "9002"]
    assert closure_a["exit_quantity"] == Decimal("0.03")
    assert closure_a["realized_pnl"] == Decimal("60.00")  # (52000-50000)*0.03
    assert closure_b["realized_pnl"] == Decimal("0.00")  # (52000-52000)*0.01
    assert closure_a["realized_pnl"] + closure_b["realized_pnl"] == Decimal("60")
    assert closure_a["commission_by_asset"] == {"USDT": Decimal("0.0600")}
    assert closure_b["commission_by_asset"] == {"USDT": Decimal("0.0200")}
    assert closure_a["sharing_positions"] == ["b"]


def test_short_group_pnl_has_the_short_sign():
    a = _pos("a", side="SHORT", qty="0.01", price="50000")
    b = _pos("b", side="SHORT", qty="0.01", price="50000", minutes=5)
    trades = [_fill(1, "BUY", "0.02", "49000", 20, "20")]
    closure = attribute_closing_fills(a, trades, [a, b], closing_group=[a, b])
    assert closure["realized_pnl"] == Decimal("10.00")  # price fell: a short gains


def test_positions_never_open_together_are_not_blended():
    """Review of #862: a closed before b opened; one exit price for both would be wrong."""
    a = _pos("a", qty="0.01", price="50000")
    b = _pos("b", qty="0.01", price="52000", minutes=10)
    trades = [
        _fill(1, "SELL", "0.01", "49000", 5, "-10"),  # a's stop, before b existed
        _fill(2, "SELL", "0.01", "53000", 30, "10"),  # b's close
    ]
    closure = attribute_closing_fills(a, trades, [a, b], closing_group=[a, b])
    assert closure["pnl_source"] == "unattributed"
    assert closure["reason"] == "shared_not_concurrent"


def test_a_split_that_disagrees_with_the_exchange_is_refused():
    """Review of #862: a recorded entry price off the real fill must not invent P&L."""
    a = _pos("a", price="50000")
    b = _pos("b", minutes=5, price="50000")
    # the exchange's own entry was 50500, so it realized 10, not the 20 the rows imply
    trades = [_fill(1, "SELL", "0.02", "51000", 30, "10")]
    closure = attribute_closing_fills(a, trades, [a, b], closing_group=[a, b])
    assert closure["reason"] == "shared_pnl_mismatch"
    assert closure["group_gross"] == "20.00"
    assert closure["exchange_gross"] == "10"


def test_quantity_that_does_not_add_up_stays_unattributed():
    a = _pos("a")
    b = _pos("b", minutes=5, exited="0.005")  # part of b was closed earlier
    trades = [
        _fill(1, "SELL", "0.005", "49000", 6, "-5"),
        _fill(2, "SELL", "0.015", "51000", 30, "15"),
    ]
    closure = attribute_closing_fills(a, trades, [a, b], closing_group=[a, b])
    assert closure["pnl_source"] == "unattributed"
    assert closure["reason"] == "shared_quantity_mismatch"
    assert closure["remaining_quantity"] == "0.015"
    assert closure["closing_quantity"] == "0.020"


def test_entry_orders_of_any_known_position_are_not_closing_fills():
    """One-way mode: a SHORT's SELL entry on the same symbol is not a LONG close."""
    a = _pos("a", order="111")
    b = _pos("b", minutes=5, order="222")
    short = _pos("s", side="SHORT", minutes=6, order="333")
    trades = [
        _fill(1, "SELL", "0.01", "50500", 7, "5", order="333"),  # the short's entry
        _fill(2, "SELL", "0.02", "51000", 30, "20"),
    ]
    closure = attribute_closing_fills(a, trades, [a, b, short], closing_group=[a, b])
    assert closure["pnl_source"] == "exchange_fills"
    assert closure["exit_price"] == Decimal("51000")


def test_missing_entry_price_books_nothing():
    a = _pos("a", price=None)
    b = _pos("b", minutes=5)
    trades = [_fill(1, "SELL", "0.02", "51000", 30, "20")]
    closure = attribute_closing_fills(a, trades, [a, b], closing_group=[a, b])
    assert closure["pnl_source"] == "unattributed"
    assert closure["reason"] == "shared_entry_unknown"


def test_without_a_closing_group_sharing_is_still_refused():
    a = _pos("a")
    b = _pos("b", minutes=5)
    trades = [_fill(1, "SELL", "0.02", "51000", 30, "20")]
    closure = attribute_closing_fills(a, trades, [a, b])
    assert closure["reason"] == "symbol_side_shared"


def test_three_members_and_float_entry_prices():
    a = _pos("a", qty=0.01, price=50000.0)
    b = _pos("b", qty=0.02, price=50000.0, minutes=3)
    c = _pos("c", qty=0.01, price=50000.0, minutes=6)
    trades = [_fill(1, "SELL", "0.04", "50500", 30, "20", commission="0.08")]
    closures = [
        attribute_closing_fills(p, trades, [a, b, c], closing_group=[a, b, c])
        for p in (a, b, c)
    ]
    assert [c["realized_pnl"] for c in closures] == [
        Decimal("5.00"),
        Decimal("10.00"),
        Decimal("5.00"),
    ]
    assert sum(c["commission_by_asset"]["USDT"] for c in closures) == Decimal("0.08")


def test_a_non_usdt_commission_is_split_but_kept_by_asset():
    a = _pos("a")
    b = _pos("b", minutes=5)
    trades = [
        _fill(1, "SELL", "0.02", "51000", 30, "20", commission="0.0002", asset="BNB")
    ]
    closure = attribute_closing_fills(a, trades, [a, b], closing_group=[a, b])
    assert closure["commission_by_asset"] == {"BNB": Decimal("0.0001")}


def test_entry_slippage_within_bound_is_booked_and_sums_to_the_exchange():
    """Live DOTUSDT-like group: entries 26 bps off the exchange average; rows must sum to realizedPnl."""
    a = _pos("a", side="SHORT", qty="0.03", price="50130")
    b = _pos("b", side="SHORT", qty="0.01", price="50130", minutes=5)
    # own gross (50130-49000)*0.04 = 45.20; the exchange realized 40.00 (entry avg 50000)
    trades = [_fill(1, "BUY", "0.04", "49000", 20, "40")]
    ca = attribute_closing_fills(a, trades, [a, b], closing_group=[a, b])
    cb = attribute_closing_fills(b, trades, [a, b], closing_group=[a, b])
    assert ca["reason"] == "pro_rata_shared"
    assert ca["realized_pnl"] == Decimal("30.00")
    assert cb["realized_pnl"] == Decimal("10.00")
    assert ca["realized_pnl"] + cb["realized_pnl"] == Decimal("40")
