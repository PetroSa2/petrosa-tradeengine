"""Regression tests for PetroSa2/petrosa-tradeengine#962.

A 2xx open-orders reply that is not a list (an error object, a string, None,
an empty object) used to read as "no orders": the OCO monitor marked a live
SL/TP pair completed and the reconciler reported a false unhedged position.
Only a real empty list means "nothing open"; everything else is UNKNOWN.
"""

from __future__ import annotations

import logging
from types import SimpleNamespace
from typing import Any
from unittest.mock import patch

import pytest

from tests.binance_futures_fake import (
    FakeFuturesClient,
    make_exchange,
    pin_binance_module,
)
from tradeengine.dispatcher import OCOManager
from tradeengine.exchange.binance import _checked_order_list
from tradeengine.metrics import open_orders_bad_reply_total  # noqa
from tradeengine.position_manager import PositionManager
from tradeengine.position_reconciler import (
    PositionReconciler,
    unhedged_check_skipped_total,
)

SYMBOL = "BTCUSDT"
BAD_REPLIES: list[Any] = [
    {"code": -1003, "msg": "Too many requests"},
    "text",
    {},
    None,
    [1],
    # #965: an error object inside the list, alone and beside a real order.
    [{"code": -1003, "msg": "Too many requests"}],
    [{"algoId": 1, "orderId": 1}, {"code": -1003, "msg": "Too many requests"}],
]


@pytest.fixture(autouse=True)
def _pin(monkeypatch: pytest.MonkeyPatch) -> None:
    pin_binance_module(monkeypatch)


def _client_with_replies(std: Any, algo: Any) -> FakeFuturesClient:
    client = FakeFuturesClient()
    client.futures_get_open_orders = lambda symbol=None: std  # type: ignore[method-assign]
    real = client._request_futures_api

    def _req(method: str, path: str, *a: Any, **kw: Any) -> Any:
        if method == "get" and path == "openAlgoOrders":
            return algo
        return real(method, path, *a, **kw)

    client._request_futures_api = _req  # type: ignore[method-assign]
    return client


def _oco(client: FakeFuturesClient) -> OCOManager:
    oco = OCOManager(
        exchange=make_exchange(client),
        logger=logging.getLogger("test-962"),
        dispatcher=SimpleNamespace(
            protective_leg_manager=None,
            position_manager=None,
            strategy_position_to_position={},
        ),
    )
    oco.active_oco_pairs[f"{SYMBOL}_LONG"] = [
        {
            "position_id": "p1",
            "sl_order_id": "111",
            "tp_order_id": "222",
            "sl_is_algo": True,
            "tp_is_algo": True,
            "symbol": SYMBOL,
            "position_side": "LONG",
            "status": "active",
        }
    ]
    return oco


@pytest.mark.asyncio
@pytest.mark.parametrize("bad", BAD_REPLIES)
@pytest.mark.parametrize("endpoint", ["std", "algo"])
async def test_bad_reply_keeps_pair_active(bad: Any, endpoint: str) -> None:
    client = _client_with_replies(
        bad if endpoint == "std" else [], bad if endpoint == "algo" else []
    )
    oco = _oco(client)
    before = open_orders_bad_reply_total.labels(
        endpoint="openOrders" if endpoint == "std" else "openAlgoOrders"
    )._value.get()

    with pytest.raises(ValueError):
        await oco.exchange.get_all_open_orders(symbol=SYMBOL)
    await oco._monitor_iteration()  # must not raise, must not complete the pair

    assert oco.active_oco_pairs[f"{SYMBOL}_LONG"][0]["status"] == "active"
    after = open_orders_bad_reply_total.labels(
        endpoint="openOrders" if endpoint == "std" else "openAlgoOrders"
    )._value.get()
    assert after > before


@pytest.mark.asyncio
async def test_real_empty_lists_still_complete_pair() -> None:
    oco = _oco(_client_with_replies([], []))
    await oco._monitor_iteration()
    assert (
        oco.active_oco_pairs.get(f"{SYMBOL}_LONG", [{"status": "completed"}])[0][
            "status"
        ]
        == "completed"
    )


@pytest.mark.asyncio
async def test_bad_reply_on_first_side_does_not_skip_second_side() -> None:
    oco = _oco(_client_with_replies([], []))
    oco.active_oco_pairs["ETHUSDT_LONG"] = [
        dict(oco.active_oco_pairs[f"{SYMBOL}_LONG"][0], symbol="ETHUSDT")
    ]
    seen: list[str] = []

    async def _fake(key: str) -> None:
        seen.append(key)
        if key == f"{SYMBOL}_LONG":
            raise ValueError("bad reply")

    oco._monitor_position_key = _fake  # type: ignore[method-assign]
    await oco._monitor_iteration()
    assert seen == [f"{SYMBOL}_LONG", "ETHUSDT_LONG"]


@pytest.mark.asyncio
@pytest.mark.parametrize("bad", BAD_REPLIES)
async def test_algo_limit_check_rejects_entry_on_bad_reply(bad: Any) -> None:
    exchange = make_exchange(_client_with_replies([], bad))
    pm = PositionManager(exchange=exchange)
    order = SimpleNamespace(symbol=SYMBOL)
    with patch.object(pm, "rejection_reason", None, create=True):
        assert await pm.check_algo_order_limits(order) is False  # type: ignore[arg-type]


@pytest.mark.asyncio
@pytest.mark.parametrize("bad", BAD_REPLIES)
async def test_reconciler_failed_algo_read_is_not_unhedged(bad: Any) -> None:
    exchange = make_exchange(_client_with_replies([], bad))
    stub = SimpleNamespace(_exchange=exchange)
    positions = {(SYMBOL, "LONG"): {"positionAmt": "1", "positionSide": "LONG"}}
    skipped = unhedged_check_skipped_total.labels(symbol=SYMBOL)
    before = skipped._value.get()

    unhedged, orders = await PositionReconciler._detect_unhedged_for(
        stub,  # type: ignore[arg-type]
        positions,
    )

    assert unhedged == []
    assert SYMBOL not in orders
    assert skipped._value.get() == before + 1


@pytest.mark.asyncio
async def test_reconciler_real_empty_reply_is_still_unhedged() -> None:
    exchange = make_exchange(_client_with_replies([], []))
    stub = SimpleNamespace(_exchange=exchange)
    positions = {(SYMBOL, "LONG"): {"positionAmt": "1", "positionSide": "LONG"}}

    skipped = unhedged_check_skipped_total.labels(symbol=SYMBOL)
    before = skipped._value.get()

    unhedged, _ = await PositionReconciler._detect_unhedged_for(
        stub,  # type: ignore[arg-type]
        positions,
    )

    assert [d["category"] for d in unhedged] == ["unhedged"]
    assert skipped._value.get() == before


def test_error_item_reports_its_own_code_and_message() -> None:
    reply = [{"algoId": 1}, {"code": -1003, "msg": "Too many requests"}]
    with pytest.raises(ValueError) as caught:
        _checked_order_list(reply, "openAlgoOrders")
    assert "code=-1003, msg=Too many requests" in str(caught.value)


def test_order_that_carries_a_code_field_is_still_an_order() -> None:
    reply = [{"orderId": 7, "code": 200}, {"algoId": 8, "code": "200"}]
    assert _checked_order_list(reply, "openOrders") == reply
