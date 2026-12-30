"""petrosa-tradeengine#1001: a retried CIO exit close never becomes a second order."""

from unittest.mock import Mock, patch

import pytest

import tests.test_binance_exchange_comprehensive as _shared_mocks  # noqa: F401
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
