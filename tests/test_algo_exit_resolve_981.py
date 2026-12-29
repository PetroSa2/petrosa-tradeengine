"""#981: an algo exit whose reply has no actualOrderId is found through userTrades, or stays unknown."""

from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from tradeengine.dispatcher import OCOManager

OCO = {
    "sl_order_id": "1000000345210",
    "tp_order_id": "1000000345211",
    "sl_is_algo": True,
}
# Real shape: closePosition leg, quantity 0, actualOrderId empty, trigger time set.
ALGO = {
    "algoId": 1000000345210,
    "symbol": "XRPUSDT",
    "side": "SELL",
    "positionSide": "LONG",
    "quantity": "0.0",
    "algoStatus": "TRIGGERED",
    "orderType": "STOP_MARKET",
    "actualOrderId": "",
    "triggerTime": 1766890000000,
    "updateTime": 1766890000100,
}
ORDER = {
    "orderId": 555,
    "status": "FILLED",
    "closePosition": True,
    "type": "STOP_MARKET",
    "avgPrice": "2.0",
    "executedQty": "10",
}


def _trade(order_id, side="SELL", fee="0.004", asset="USDT", tid=1):
    return {
        "orderId": order_id,
        "side": side,
        "positionSide": "LONG",
        "commission": fee,
        "commissionAsset": asset,
        "id": tid,
    }


def _oco(trades, algo=ALGO, order=ORDER):
    client = Mock()
    client._request_futures_api.return_value = algo
    client.futures_account_trades.return_value = trades
    client.futures_get_order.return_value = dict(order)
    return OCOManager(SimpleNamespace(client=client), Mock()), client


def _fetch(oco):
    return oco._fetch_oco_exit_details("XRPUSDT", "1000000345210", OCO)


def test_one_exit_order_is_resolved_with_summed_fee():
    oco, client = _oco([_trade(555, tid=1), _trade(555, fee="0.002", tid=2)])
    details = _fetch(oco)
    assert details["avgPrice"] == "2.0"
    assert details["commission"] == pytest.approx(0.006)
    assert details["commission_asset"] == "USDT"
    assert details["trade_id"] == 2
    client.futures_get_order.assert_called_once_with(symbol="XRPUSDT", orderId="555")


def test_late_actual_order_id_on_second_read_is_used():
    oco, client = _oco([])
    client._request_futures_api.side_effect = [ALGO, {**ALGO, "actualOrderId": "777"}]
    _fetch(oco)
    client.futures_get_order.assert_called_once_with(symbol="XRPUSDT", orderId="777")
    client.futures_account_trades.assert_not_called()


@pytest.mark.parametrize(
    "trades",
    [
        [],
        [_trade(555), _trade(556)],  # two exit orders: ambiguous
        [_trade(555, side="BUY")],  # wrong side
    ],
)
def test_no_unique_exit_stays_unknown(trades):
    oco, _ = _oco(trades)
    with pytest.raises(LookupError) as excinfo:
        _fetch(oco)
    assert excinfo.type is LookupError


def test_candidate_that_is_not_a_filled_exit_stays_unknown():
    oco, _ = _oco([_trade(555)], order={**ORDER, "closePosition": False})
    with pytest.raises(LookupError) as excinfo:
        _fetch(oco)
    assert excinfo.type is LookupError


def test_no_trigger_time_stays_unknown():
    oco, client = _oco([_trade(555)], algo={**ALGO, "triggerTime": 0, "updateTime": 0})
    with pytest.raises(LookupError):
        _fetch(oco)
    client.futures_account_trades.assert_not_called()


def test_two_fee_assets_leave_fee_unknown_but_price_exact():
    oco, _ = _oco([_trade(555), _trade(555, asset="BNB", tid=2)])
    details = _fetch(oco)
    assert details["avgPrice"] == "2.0"
    assert "commission" not in details


def test_lone_manual_close_of_another_type_stays_unknown():
    oco, _ = _oco(
        [_trade(555)], order={**ORDER, "type": "MARKET", "origType": "MARKET"}
    )
    with pytest.raises(LookupError) as excinfo:
        _fetch(oco)
    assert excinfo.type is LookupError


def test_algo_without_order_type_stays_unknown():
    algo = {k: v for k, v in ALGO.items() if k != "orderType"}
    oco, _ = _oco([_trade(555)], algo=algo, order={**ORDER, "type": "MARKET"})
    with pytest.raises(LookupError) as excinfo:
        _fetch(oco)
    assert excinfo.type is LookupError


def test_algo_that_is_not_triggered_stays_unknown():
    oco, client = _oco([_trade(555)], algo={**ALGO, "algoStatus": "NEW"})
    with pytest.raises(LookupError):
        _fetch(oco)
    client.futures_account_trades.assert_not_called()


def test_trade_window_is_two_seconds_before_and_a_minute_after_the_trigger():
    oco, client = _oco([_trade(555)])
    _fetch(oco)
    client.futures_account_trades.assert_called_once_with(
        symbol="XRPUSDT",
        startTime=ALGO["triggerTime"] - 2000,
        endTime=ALGO["triggerTime"] + 60000,
    )


def test_resolved_exit_order_id_is_noted_for_a_failed_order_read():
    oco_map = dict(OCO)
    oco, _ = _oco([_trade(555)])
    oco._fetch_oco_exit_details("XRPUSDT", "1000000345210", oco_map)
    assert oco_map["exit_actual_order"] == ("1000000345210", "555")
