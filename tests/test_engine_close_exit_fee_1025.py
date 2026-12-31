"""An engine close books the exit fee of the exchange reply on the position row and the day total (#1025)."""

from __future__ import annotations

from typing import Any
from unittest.mock import AsyncMock, patch

import pytest

from contracts.order import TradeOrder
from tests.test_binance_fill_audit_enrichment import _exchange_with_trades
from tests.test_cio_exit_now_by_position_1001 import _real_dispatcher
from tests.test_position_close_631 import _manager


def _trade(qty: str, commission: str) -> dict[str, Any]:
    return {
        "id": 1,
        "price": "90",
        "qty": qty,
        "commission": commission,
        "commissionAsset": "USDT",
    }


async def _close(
    trades: list[dict[str, Any]], status: str = "FILLED", executed: str = "1.0"
) -> tuple[dict[str, Any], float, dict[str, Any]]:
    """Close SHORT 1.0 (entry 100, exit 90). Gives the stored row, the day total and the event."""
    binance = _exchange_with_trades(trades)

    async def execute(order: TradeOrder) -> dict[str, Any]:
        raw = {
            "orderId": 77,
            "symbol": "BTCUSDT",
            "status": status,
            "type": "MARKET",
            "executedQty": executed,
            "avgPrice": "90",
        }
        await binance._enrich_fill_audit(raw, order)
        return binance._format_execution_result(raw, order)

    dispatcher, exchange = _real_dispatcher()
    exchange.execute = AsyncMock(side_effect=execute)
    manager = _manager(quantity=1.0, side="SHORT")
    dispatcher.position_manager = manager
    with (
        patch(
            "shared.mysql_client.position_client.update_position",
            new_callable=AsyncMock,
        ) as update,
        patch(
            "tradeengine.position_manager.trading_store.update_daily_pnl",
            new_callable=AsyncMock,
        ),
        patch(
            "tradeengine.position_manager.execution_event_publisher.publish",
            new_callable=AsyncMock,
        ) as publish,
    ):
        closed = await dispatcher.close_position_with_cleanup(
            "P", "BTCUSDT", "SHORT", 1.0, reason="cio_exit_now"
        )
    assert closed["status"] == "success"
    exchange.execute.assert_awaited_once()
    assert exchange.execute.await_args.args[0].amount == 1.0
    return (
        update.await_args.args[1],
        manager.daily_pnl,
        publish.await_args.kwargs["extra"],
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("fee", [0.045, 0.0], ids=["fee", "real-zero"])
async def test_a_covered_close_books_the_exit_fee(fee: float) -> None:
    row, day_total, event = await _close([_trade("1.0", str(fee))])

    assert row["fee_status"] == "known"
    assert row["final_commission"] == pytest.approx(fee)
    assert row["fee_asset"] == "USDT"
    assert row["pnl"] == pytest.approx(10.0)
    assert row["pnl_after_fees"] == pytest.approx(10.0 - fee)
    assert day_total == pytest.approx(10.0 - fee)
    assert event["fee"] == pytest.approx(fee)


@pytest.mark.asyncio
async def test_a_partial_close_books_the_fee_of_all_its_trades() -> None:
    row, day_total, _ = await _close(
        [_trade("0.1", "0.004"), _trade("0.3", "0.014")], "PARTIALLY_FILLED", "0.4"
    )

    assert row["status"] == "open" and row["quantity"] == pytest.approx(0.6)
    assert row["fee_status"] == "known"
    assert row["final_commission"] == pytest.approx(0.018)
    assert day_total == pytest.approx(4.0 - 0.018)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("trades", "gross"),
    [([], 10.0), ([_trade("0.4", "0.018")], 4.0)],
    ids=["no-trades", "trades-below"],
)
async def test_a_close_without_all_its_trades_keeps_the_fee_unknown(
    trades: list[dict[str, Any]], gross: float
) -> None:
    row, day_total, event = await _close(trades)

    assert row["fee_status"] == "unknown"
    assert row["final_commission"] == 0.0
    assert row["fee_asset"] is None
    assert day_total == pytest.approx(gross)
    assert event["fee"] is None
