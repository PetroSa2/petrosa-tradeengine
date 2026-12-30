"""petrosa-tradeengine#1001: exit_now closes only the position the message names."""

from __future__ import annotations

from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from tradeengine.dispatcher import Dispatcher


def _pos(sp_id: str, position_id: str, client_id: str, **kw) -> dict:
    base = {
        "strategy_position_id": sp_id,
        "position_id": position_id,
        "client_order_id": client_id,
        "strategy_id": "spread_liquidity",
        "decision_id": "dec-1",
        "symbol": "BTCUSDT",
        "side": "SHORT",
        "entry_quantity": 1.0,
        "status": "open",
        "exchange_position_key": "BTCUSDT_SHORT",
    }
    base.update(kw)
    return base


@pytest.fixture
def dispatcher() -> Dispatcher:
    d = Dispatcher.__new__(Dispatcher)
    d.logger = MagicMock()
    d.exchange = AsyncMock()
    d.oco_manager = AsyncMock()
    d.close_position_with_cleanup = AsyncMock(
        return_value={
            "position_closed": True,
            "close_result": {"order_id": "o1"},
            "status": "success",
        }
    )
    return d


async def _exit(d: Dispatcher, positions: list[dict], payload: dict) -> dict:
    with (
        patch("tradeengine.dispatcher.strategy_position_manager") as spm,
        patch("tradeengine.dispatcher.execution_event_publisher") as pub,
    ):
        spm.get_strategy_positions_by_strategy.return_value = positions
        pub.publish = AsyncMock(return_value=True)
        return await d.handle_cio_position_lifecycle_action(
            action="exit_now", strategy_id="spread_liquidity", decision_payload=payload
        )


def _closed_ids(d: Dispatcher) -> list[str]:
    return [
        c.kwargs["position_id"] for c in d.close_position_with_cleanup.await_args_list
    ]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "key", ["position_id", "strategy_position_id", "client_order_id"]
)
async def test_closes_only_the_named_position(dispatcher: Dispatcher, key: str) -> None:
    a = _pos("sp-a", "pos-a", "cid-a")
    b = _pos("sp-b", "pos-b", "cid-b")
    wanted = {
        "position_id": "pos-a",
        "strategy_position_id": "sp-a",
        "client_order_id": "cid-a",
    }[key]
    result = await _exit(dispatcher, [a, b], {"position_id": wanted})
    assert _closed_ids(dispatcher) == ["pos-a"]  # sp-b, the sibling, is untouched
    assert result["positions_affected"] == 1


@pytest.mark.asyncio
async def test_unknown_id_is_a_noop_with_a_log_line(dispatcher: Dispatcher) -> None:
    result = await _exit(
        dispatcher, [_pos("sp-a", "pos-a", "cid-a")], {"position_id": "nope"}
    )
    dispatcher.close_position_with_cleanup.assert_not_awaited()
    assert result["positions_affected"] == 0
    assert "unknown_position_id" in dispatcher.logger.info.call_args.args[0]


@pytest.mark.asyncio
async def test_second_exit_for_a_closed_position_is_a_noop(
    dispatcher: Dispatcher,
) -> None:
    closed = _pos("sp-a", "pos-a", "cid-a", status="closed")
    result = await _exit(dispatcher, [closed], {"position_id": "pos-a"})
    dispatcher.close_position_with_cleanup.assert_not_awaited()
    assert result["positions_affected"] == 0


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "payload", [{}, {"position_id": None}, {"position_id": ""}, {"position_id": 7}]
)
async def test_without_an_id_every_open_position_is_closed(
    dispatcher: Dispatcher, payload: dict
) -> None:
    result = await _exit(
        dispatcher,
        [_pos("sp-a", "pos-a", "cid-a"), _pos("sp-b", "pos-b", "cid-b")],
        payload,
    )
    assert sorted(_closed_ids(dispatcher)) == ["pos-a", "pos-b"]
    assert result["positions_affected"] == 2


@pytest.mark.asyncio
async def test_scale_out_ignores_a_position_id(dispatcher: Dispatcher) -> None:
    dispatcher._cio_scale_out = AsyncMock(return_value={"status": "ok"})
    with patch("tradeengine.dispatcher.strategy_position_manager") as spm:
        spm.get_strategy_positions_by_strategy.return_value = [
            _pos("sp-a", "pos-a", "cid-a"),
            _pos("sp-b", "pos-b", "cid-b"),
        ]
        result = await dispatcher.handle_cio_position_lifecycle_action(
            action="scale_out",
            strategy_id="spread_liquidity",
            decision_payload={"position_id": "pos-a"},
        )
    assert result["positions_affected"] == 2
