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


def _fill(tid, side, qty, price, minutes, commission="0.02", asset="USDT", order=None):
    return {
        "symbol": "BTCUSDT",
        "id": tid,
        "orderId": order or 9000 + tid,
        "side": side,
        "positionSide": "BOTH",
        "price": price,
        "qty": qty,
        "realizedPnl": "0",
        "commission": commission,
        "commissionAsset": asset,
        "time": int((T0 + timedelta(minutes=minutes)).timestamp() * 1000),
    }


def test_long_group_split_by_quantity_with_own_entry_prices():
    a = _pos("a", qty="0.03", price="50000")
    b = _pos("b", qty="0.01", price="52000", minutes=10)
    trades = [
        _fill(1, "SELL", "0.02", "51000", 30, commission="0.04"),
        _fill(2, "SELL", "0.02", "53000", 31, commission="0.04"),
    ]
    closure_a = attribute_closing_fills(a, trades, [a, b], closing_group=[a, b])
    closure_b = attribute_closing_fills(b, trades, [a, b], closing_group=[a, b])

    for closure in (closure_a, closure_b):
        assert closure["pnl_source"] == "exchange_fills"
        assert closure["reason"] == "pro_rata_shared"
        assert closure["exit_price"] == Decimal("52000")
    assert closure_a["exit_quantity"] == Decimal("0.03")
    assert closure_a["realized_pnl"] == Decimal("60.00")  # (52000-50000)*0.03
    assert closure_b["realized_pnl"] == Decimal("0.00")  # (52000-52000)*0.01
    assert closure_a["commission_by_asset"] == {"USDT": Decimal("0.0600")}
    assert closure_b["commission_by_asset"] == {"USDT": Decimal("0.0200")}
    assert closure_a["sharing_positions"] == ["b"]


def test_short_group_pnl_has_the_short_sign():
    a = _pos("a", side="SHORT", qty="0.01", price="50000")
    b = _pos("b", side="SHORT", qty="0.01", price="50000", minutes=5)
    trades = [_fill(1, "BUY", "0.02", "49000", 20)]
    closure = attribute_closing_fills(a, trades, [a, b], closing_group=[a, b])
    assert closure["realized_pnl"] == Decimal("10.00")  # price fell: a short gains


def test_quantity_that_does_not_add_up_stays_unattributed():
    a = _pos("a")
    b = _pos("b", minutes=5, exited="0.005")  # part of b was closed earlier
    trades = [
        _fill(1, "SELL", "0.005", "49000", 6),
        _fill(2, "SELL", "0.015", "51000", 30),
    ]
    closure = attribute_closing_fills(a, trades, [a, b], closing_group=[a, b])
    assert closure["pnl_source"] == "unattributed"
    assert closure["reason"] == "shared_quantity_mismatch"
    assert closure["group_remaining_quantity"] == "0.015"
    assert closure["closing_quantity"] == "0.020"


def test_the_groups_own_entry_orders_are_not_closing_fills():
    a = _pos("a", order="111")
    b = _pos("b", minutes=5, order="222")
    trades = [
        # after a's entry, before b's: still a closing fill of the group
        _fill(1, "SELL", "0.01", "50500", 1, order="999"),
        _fill(2, "SELL", "0.01", "51000", 30),
        # b's own entry order: excluded, or the 0.02 would not add up
        _fill(3, "SELL", "0.01", "1", 2, order="222"),
    ]
    closure = attribute_closing_fills(a, trades, [a, b], closing_group=[a, b])
    assert closure["pnl_source"] == "exchange_fills"
    assert closure["exit_price"] == Decimal("50750")


def test_missing_entry_price_books_nothing():
    a = _pos("a", price=None)
    b = _pos("b", minutes=5)
    trades = [_fill(1, "SELL", "0.02", "51000", 30)]
    closure = attribute_closing_fills(a, trades, [a, b], closing_group=[a, b])
    assert closure["pnl_source"] == "unattributed"
    assert closure["reason"] == "shared_entry_unknown"


def test_without_a_closing_group_sharing_is_still_refused():
    a = _pos("a")
    b = _pos("b", minutes=5)
    trades = [_fill(1, "SELL", "0.02", "51000", 30)]
    closure = attribute_closing_fills(a, trades, [a, b])
    assert closure["reason"] == "symbol_side_shared"


def test_a_non_usdt_commission_is_split_but_kept_by_asset():
    a = _pos("a")
    b = _pos("b", minutes=5)
    trades = [_fill(1, "SELL", "0.02", "51000", 30, commission="0.0002", asset="BNB")]
    closure = attribute_closing_fills(a, trades, [a, b], closing_group=[a, b])
    assert closure["commission_by_asset"] == {"BNB": Decimal("0.0001")}
