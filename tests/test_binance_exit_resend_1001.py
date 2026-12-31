"""petrosa-tradeengine#1001: a retried CIO exit close never becomes a second order."""

from unittest.mock import Mock, patch

import pytest

import tests.test_binance_exchange_comprehensive as _shared_mocks  # noqa: F401
from shared.fees import fills_fee_problem
from tradeengine.exchange.binance import BinanceAPIException, BinanceFuturesExchange

CID = "cx-0123456789abcdef0123456789abcdef"


def _exchange() -> BinanceFuturesExchange:
    ex = BinanceFuturesExchange()
    ex.client = Mock()
    ex.initialized = True
    return ex


def _api_exc(code: int) -> BinanceAPIException:
    exc = BinanceAPIException({"code": code}, f"code={code}")
    exc.code = code
    return exc


@pytest.mark.asyncio
async def test_timeout_then_resend_returns_the_filled_order_and_sends_no_second() -> (
    None
):
    ex = _exchange()
    calls = 0

    def place(**_kw):
        nonlocal calls
        calls += 1
        raise TimeoutError("read timed out")  # the order reached Binance and filled

    ex.client.futures_get_order = Mock(return_value={"orderId": 7, "status": "FILLED"})
    with patch("tradeengine.exchange.binance.asyncio.sleep"):
        result = await ex._execute_with_retry(
            place, symbol="BTCUSDT", newClientOrderId=CID
        )
    assert calls == 1 and result["orderId"] == 7


@pytest.mark.asyncio
async def test_resend_after_an_unknown_lookup_is_refused() -> None:
    ex = _exchange()
    calls = 0

    def place(**_kw):
        nonlocal calls
        calls += 1
        raise TimeoutError("read timed out")

    ex.client.futures_get_order = Mock(side_effect=RuntimeError("down"))
    with (
        patch("tradeengine.exchange.binance.asyncio.sleep"),
        pytest.raises(TimeoutError),
    ):
        await ex._execute_with_retry(place, symbol="BTCUSDT", newClientOrderId=CID)
    assert calls == 1


@pytest.mark.asyncio
async def test_resend_after_no_such_order_goes_ahead() -> None:
    ex = _exchange()
    calls = 0

    def place(**_kw):
        nonlocal calls
        calls += 1
        if calls == 1:
            raise TimeoutError("never arrived")
        return {"orderId": 8}

    ex.client.futures_get_order = Mock(side_effect=_api_exc(-2013))
    with patch("tradeengine.exchange.binance.asyncio.sleep"):
        result = await ex._execute_with_retry(
            place, symbol="BTCUSDT", newClientOrderId=CID
        )
    assert calls == 2 and result["orderId"] == 8


# ---- petrosa-tradeengine#1009: the lookup reply carries the exit fee, read from the order's trades ----

_TRADES = [
    {
        "id": 11,
        "price": "50000",
        "qty": "0.4",
        "commission": "0.008",
        "commissionAsset": "USDT",
    },
    {
        "id": 12,
        "price": "50010",
        "qty": "0.6",
        "commission": "0.012",
        "commissionAsset": "USDT",
    },
]


def _order(status: str, executed: str) -> dict:
    return {
        "orderId": 7,
        "status": status,
        "executedQty": executed,
        "avgPrice": "50000",
        "origQty": "1",
    }


@pytest.mark.asyncio
async def test_lookup_of_a_filled_order_carries_the_summed_fee_and_asset() -> None:
    ex = _exchange()
    ex.client.futures_get_order = Mock(return_value=_order("FILLED", "1"))
    ex.client.futures_account_trades = Mock(return_value=_TRADES)
    found = await ex.get_order_by_client_id("BTCUSDT", CID)
    assert found["commission"] == pytest.approx(0.02)
    assert found["commission_asset"] == "USDT" and found["trade_id"] == 12
    ex.client.futures_account_trades.assert_called_once_with(
        symbol="BTCUSDT", orderId=7
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("status,executed", [("NEW", "0"), ("CANCELED", "0")])
async def test_lookup_of_an_unfilled_order_asks_for_no_trades(
    status: str, executed: str
) -> None:
    ex = _exchange()
    ex.client.futures_get_order = Mock(return_value=_order(status, executed))
    ex.client.futures_account_trades = Mock(return_value=_TRADES)
    found = await ex.get_order_by_client_id("BTCUSDT", CID)
    assert "commission" not in found
    ex.client.futures_account_trades.assert_not_called()


@pytest.mark.asyncio
async def test_lookup_of_a_partial_order_carries_the_fee_of_its_trades() -> None:
    ex = _exchange()
    ex.client.futures_get_order = Mock(return_value=_order("PARTIALLY_FILLED", "0.4"))
    ex.client.futures_account_trades = Mock(return_value=_TRADES[:1])
    found = await ex.get_order_by_client_id("BTCUSDT", CID)
    assert found["commission"] == pytest.approx(0.008)


@pytest.mark.asyncio
async def test_lookup_without_an_exact_fee_still_answers() -> None:
    """A failed trade read and a fee in two assets both leave the fee out; the order is still returned."""
    ex = _exchange()
    ex.client.futures_get_order = Mock(return_value=_order("FILLED", "1"))
    ex.client.futures_account_trades = Mock(side_effect=RuntimeError("down"))
    found = await ex.get_order_by_client_id("BTCUSDT", CID)
    assert found["status"] == "FILLED" and "commission" not in found
    mixed = [dict(_TRADES[0]), {**_TRADES[1], "commissionAsset": "BNB"}]
    ex.client.futures_account_trades = Mock(return_value=mixed)
    found = await ex.get_order_by_client_id("BTCUSDT", CID)
    assert found["status"] == "FILLED" and "commission" not in found


# ---- petrosa-tradeengine#1015: trades that outrun executedQty never reach the booked fee ----


@pytest.mark.asyncio
async def test_lookup_drops_the_fee_when_trades_cover_more_than_executed_qty() -> None:
    """The order read said 0.4 executed; a fill landed before the trades read, so trades hold 1.0."""
    ex = _exchange()
    ex.client.futures_get_order = Mock(return_value=_order("PARTIALLY_FILLED", "0.4"))
    ex.client.futures_account_trades = Mock(return_value=_TRADES)
    with patch("tradeengine.exchange.binance.logger") as log:
        found = await ex.get_order_by_client_id("BTCUSDT", CID)
    assert found["status"] == "PARTIALLY_FILLED" and found["executed_qty"] == "0.4"
    assert "commission" not in found and "trade_id" not in found
    # #1019: the drop is visible, once, with what is needed to look it up.
    log.warning.assert_called_once()
    template, *values = log.warning.call_args.args
    line = template % tuple(values)
    assert "symbol=BTCUSDT order_id=7 trades_qty=1.0 executed_qty=0.4" in line


@pytest.mark.asyncio
async def test_lookup_keeps_the_fee_when_trades_match_executed_qty_exactly() -> None:
    ex = _exchange()
    ex.client.futures_get_order = Mock(return_value=_order("PARTIALLY_FILLED", "1.0"))
    ex.client.futures_account_trades = Mock(return_value=_TRADES)
    with patch("tradeengine.exchange.binance.logger") as log:
        found = await ex.get_order_by_client_id("BTCUSDT", CID)
    assert found["commission"] == pytest.approx(0.02)
    log.warning.assert_not_called()


@pytest.mark.asyncio
async def test_lookup_drops_the_fee_when_a_trade_qty_is_unreadable() -> None:
    ex = _exchange()
    ex.client.futures_get_order = Mock(return_value=_order("FILLED", "1"))
    bad = [dict(_TRADES[0]), {**_TRADES[1], "qty": "n/a", "quoteQty": "30006"}]
    ex.client.futures_account_trades = Mock(return_value=bad)
    with patch("tradeengine.exchange.binance.logger") as log:
        found = await ex.get_order_by_client_id("BTCUSDT", CID)
    assert "commission" not in found
    log.warning.assert_called_once()


# ---- petrosa-tradeengine#1022: trades below the executed quantity give no fee either ----


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "executed,trades,text",
    [
        ("2.0", _TRADES, "trades do not cover"),
        ("0.4", _TRADES, "trades exceed"),
        ("n/a", _TRADES, "unreadable"),
    ],
    ids=["below", "above", "unreadable"],
)
async def test_lookup_drop_warning_says_why(
    executed: str, trades: list, text: str
) -> None:
    ex = _exchange()
    ex.client.futures_get_order = Mock(return_value=_order("FILLED", executed))
    ex.client.futures_account_trades = Mock(return_value=trades)
    with patch("tradeengine.exchange.binance.logger") as log:
        found = await ex.get_order_by_client_id("BTCUSDT", CID)
    assert "commission" not in found and "trade_id" not in found
    log.warning.assert_called_once()
    template, *values = log.warning.call_args.args
    line = template % tuple(values)
    assert text in line
    assert f"order_id=7 trades_qty=1.0 executed_qty={executed}" in line
    assert "symbol=BTCUSDT" in line


@pytest.mark.asyncio
async def test_lookup_gives_no_fee_when_a_trade_has_no_commission() -> None:
    ex = _exchange()
    ex.client.futures_get_order = Mock(return_value=_order("FILLED", "1"))
    bare = {k: v for k, v in _TRADES[1].items() if k != "commission"}
    ex.client.futures_account_trades = Mock(return_value=[_TRADES[0], bare])
    with patch("tradeengine.exchange.binance.logger") as log:
        found = await ex.get_order_by_client_id("BTCUSDT", CID)
    assert "commission" not in found
    log.warning.assert_called_once()
    assert "a trade has no readable commission" in log.warning.call_args.args


@pytest.mark.asyncio
@pytest.mark.parametrize("bad", ["nan", "inf", "-inf"])
@pytest.mark.parametrize("field", ["qty", "commission", "executedQty"])
async def test_lookup_gives_no_fee_when_a_number_is_not_finite(
    field: str, bad: str
) -> None:
    """No comparison with NaN is true, so a NaN size passed both quantity checks. The order is still returned."""
    order, trades = _order("FILLED", "1"), [dict(t) for t in _TRADES]
    (order if field == "executedQty" else trades[1])[field] = bad
    ex = _exchange()
    ex.client.futures_get_order = Mock(return_value=order)
    ex.client.futures_account_trades = Mock(return_value=trades)
    with patch("tradeengine.exchange.binance.logger") as log:
        found = await ex.get_order_by_client_id("BTCUSDT", CID)
    assert found["status"] == "FILLED" and found["order_id"] == 7
    assert "commission" not in found and "trade_id" not in found
    log.warning.assert_called_once()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "sizes,fee",
    [(("1.5", "-0.5"), "0.012"), (("1", "0"), "0.012"), (("0.4", "0.6"), "n/a")],
    ids=["negative-size", "zero-size", "unreadable-fee"],
)
async def test_lookup_gives_no_fee_for_a_bad_size_or_an_unreadable_fee(
    sizes: tuple, fee: str
) -> None:
    ex = _exchange()
    ex.client.futures_get_order = Mock(return_value=_order("FILLED", "1"))
    trades = [
        {**_TRADES[0], "qty": sizes[0]},
        {**_TRADES[1], "qty": sizes[1], "commission": fee},
    ]
    ex.client.futures_account_trades = Mock(return_value=trades)
    found = await ex.get_order_by_client_id("BTCUSDT", CID)
    assert found["status"] == "FILLED" and "commission" not in found


@pytest.mark.asyncio
async def test_lookup_without_trades_gives_no_fee_and_no_drop_warning() -> None:
    ex = _exchange()
    ex.client.futures_get_order = Mock(return_value=_order("FILLED", "1"))
    ex.client.futures_account_trades = Mock(return_value=[])
    with patch("tradeengine.exchange.binance.logger") as log:
        found = await ex.get_order_by_client_id("BTCUSDT", CID)
    assert "commission" not in found
    log.warning.assert_not_called()


@pytest.mark.asyncio
@pytest.mark.parametrize("executed", ["0", "-1e-13"])
async def test_lookup_gives_no_fee_when_nothing_was_filled(executed: str) -> None:
    """The absolute tolerance alone would let a tiny trade match a filled quantity of 0."""
    ex = _exchange()
    ex.client.futures_get_order = Mock(return_value=_order("FILLED", executed))
    tiny = {**_TRADES[0], "qty": "1e-13"}
    ex.client.futures_account_trades = Mock(return_value=[tiny])
    found = await ex.get_order_by_client_id("BTCUSDT", CID)
    assert found["order_id"] == 7 and "commission" not in found


@pytest.mark.asyncio
async def test_lookup_gives_no_fee_when_finite_fees_add_up_to_infinity() -> None:
    ex = _exchange()
    ex.client.futures_get_order = Mock(return_value=_order("FILLED", "1"))
    huge = [{**t, "commission": "1e308"} for t in _TRADES]
    ex.client.futures_account_trades = Mock(return_value=huge)
    found = await ex.get_order_by_client_id("BTCUSDT", CID)
    assert found["order_id"] == 7 and "commission" not in found


@pytest.mark.asyncio
@pytest.mark.parametrize("qty", ["0.995", "1.005"], ids=["below", "above"])
async def test_lookup_gives_no_fee_when_the_trades_are_off_by_half_a_percent(
    qty: str,
) -> None:
    ex = _exchange()
    ex.client.futures_get_order = Mock(return_value=_order("FILLED", "1"))
    ex.client.futures_account_trades = Mock(return_value=[{**_TRADES[0], "qty": qty}])
    found = await ex.get_order_by_client_id("BTCUSDT", CID)
    assert found["order_id"] == 7 and "commission" not in found


@pytest.mark.parametrize(
    "fill,quantity",
    [({"qty": 10**400}, "1"), ({}, 10**400), ({"commission": 10**400}, "1")],
    ids=["size", "filled-quantity", "fee"],
)
def test_a_number_too_big_for_a_float_is_a_fee_problem(
    fill: dict, quantity: str | int
) -> None:
    fills = [{**_TRADES[0], "qty": "1", **fill}]
    assert "readable" in str(fills_fee_problem(fills, quantity))
