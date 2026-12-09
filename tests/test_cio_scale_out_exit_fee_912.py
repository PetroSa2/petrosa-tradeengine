"""The CIO scale-out close books the exchange exit fee in strategy P&L (petrosa-tradeengine#912)."""

from __future__ import annotations

import logging
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from tradeengine.dispatcher import Dispatcher
from tradeengine.strategy_position_manager import StrategyPositionManager


def _position() -> dict:
    return {
        "strategy_position_id": "sp-1",
        "strategy_id": "s1",
        "decision_id": "d",
        "symbol": "BTCUSDT",
        "side": "LONG",
        "entry_quantity": 2.0,
        "entry_price": 50000.0,
        "status": "open",
        "client_order_id": "cid",
    }


async def _scale_out(fees, fee_asset) -> dict:
    d = Dispatcher.__new__(Dispatcher)
    d.logger = MagicMock()
    d.exchange = AsyncMock()
    d.oco_manager = AsyncMock()
    d.exchange.execute = AsyncMock(
        return_value={
            "status": "FILLED",
            "order_id": "s1",
            "fill_price": 51000.0,
            "fees": fees,
            "fee_asset": fee_asset,
        }
    )
    spm = StrategyPositionManager()
    spm.strategy_positions["sp-1"] = _position()
    with (
        patch("tradeengine.dispatcher.strategy_position_manager", spm),
        patch("tradeengine.dispatcher.execution_event_publisher") as pub,
        patch("shared.mysql_client.position_client") as client,
        patch.dict("os.environ", {"CIO_SCALE_OUT_DEFAULT_FRACTION": "0.5"}),
    ):
        client.update_position = AsyncMock()
        pub.publish = AsyncMock(return_value=True)
        await d.handle_cio_position_lifecycle_action(
            action="scale_out",
            strategy_id="s1",
            decision_payload={"action": "SCALE_OUT"},
        )
    return spm.strategy_positions["sp-1"]


@pytest.mark.asyncio
async def test_scale_out_usdt_fee_lowers_realized_pnl_by_exactly_the_fee():
    gross = (await _scale_out(None, None))["realized_pnl"]
    net = (await _scale_out(0.05, "USDT"))["realized_pnl"]
    assert float(gross) - float(net) == pytest.approx(0.05)


@pytest.mark.asyncio
async def test_scale_out_non_usdt_fee_is_skipped_with_a_warning(caplog):
    gross = (await _scale_out(None, None))["realized_pnl"]
    with caplog.at_level(logging.WARNING, logger="shared.fees"):
        net = (await _scale_out(0.0004, "BNB"))["realized_pnl"]
    assert net == gross
    assert "Skipping non-USDT fee" in caplog.text
