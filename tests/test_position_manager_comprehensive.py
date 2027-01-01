"""
Comprehensive tests for PositionManager to achieve 75% coverage.

Tests cover:
- Position tracking (LONG/SHORT hedge mode)
- PnL calculation (realized and unrealized)
- Risk limit checks (position size, daily loss, portfolio exposure)
- Position updates and accumulation
- Position closing and cleanup
"""

from datetime import date, datetime
from decimal import Decimal
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from contracts.order import TradeOrder
from shared.constants import UTC
from shared.mysql_client import DataManagerPositionClient
from shared.retry import PersistResult
from shared.trading_store_client import TradingStoreClient
from tradeengine.metrics import daily_pnl_persist_failures_consecutive
from tradeengine.position_manager import PositionManager


@pytest.fixture
def mock_exchange():
    """Mock exchange for testing"""
    exchange = MagicMock()
    exchange.get_account_info = AsyncMock(
        return_value={"available_balance": 10000.0, "total_wallet_balance": 10000.0}
    )
    # #600: check_algo_order_limits() now fails CLOSED (returns False) if
    # this call errors/isn't awaitable, instead of the old silent fail-open
    # True. Default it to an empty AsyncMock so tests exercising unrelated
    # risk checks (position size, whitelist, exposure) aren't tripped up by
    # this sub-check; tests that specifically exercise algo-order-limit
    # behavior override this per-test.
    exchange.get_open_algo_orders = AsyncMock(return_value=[])
    return exchange


@pytest.fixture
def position_manager(mock_exchange):
    """Create a PositionManager instance for testing"""
    pm = PositionManager(exchange=mock_exchange)
    pm.mongodb_db = None  # Disable MongoDB for unit tests
    pm.total_portfolio_value = 10000.0  # Set portfolio value for risk calculations
    pm.equity = 10000.0
    return pm


@pytest.fixture
def sample_long_order():
    """Create a sample LONG position order"""
    return TradeOrder(
        position_id="test-long-pos-1",
        symbol="BTCUSDT",
        side="buy",
        type="market",
        amount=0.001,
        target_price=50000.0,
        position_side="LONG",
        exchange="binance",
        strategy_metadata={"strategy_id": "test_strategy"},
    )


@pytest.fixture
def sample_short_order():
    """Create a sample SHORT position order"""
    return TradeOrder(
        position_id="test-short-pos-1",
        symbol="BTCUSDT",
        side="sell",
        type="market",
        amount=0.002,
        target_price=50000.0,
        position_side="SHORT",
        exchange="binance",
        strategy_metadata={"strategy_id": "test_strategy"},
    )


@pytest.fixture
def sample_fill_result():
    """Create a sample order fill result"""
    return {
        "status": "filled",
        "order_id": "binance-order-123",
        "fill_price": 50000.0,
        "amount": 0.001,
        "commission": 0.05,
        "commission_asset": "USDT",
    }


# ============================================================================
# Position Creation and Tracking Tests
# ============================================================================


@pytest.mark.asyncio
async def test_create_position_record_long(
    position_manager, sample_long_order, sample_fill_result
):
    """Test creating a LONG position record"""
    with patch(
        "tradeengine.position_manager.position_client.upsert_position",
        new_callable=AsyncMock,
        return_value=PersistResult(ok=True, operation="upsert_position"),
    ) as mock_create:
        await position_manager.create_position_record(
            sample_long_order, sample_fill_result
        )

        # Verify position was created
        assert mock_create.called
        call_args = mock_create.call_args[0][0]
        assert call_args["position_id"] == "test-long-pos-1"
        assert call_args["symbol"] == "BTCUSDT"
        assert call_args["position_side"] == "LONG"
        assert call_args["entry_price"] == 50000.0
        assert call_args["quantity"] == 0.001


@pytest.mark.asyncio
async def test_create_position_record_short(
    position_manager, sample_short_order, sample_fill_result
):
    """Test creating a SHORT position record"""
    with patch(
        "tradeengine.position_manager.position_client.upsert_position",
        new_callable=AsyncMock,
        return_value=PersistResult(ok=True, operation="upsert_position"),
    ) as mock_create:
        await position_manager.create_position_record(
            sample_short_order, sample_fill_result
        )

        # Verify position was created
        assert mock_create.called
        call_args = mock_create.call_args[0][0]
        assert call_args["position_side"] == "SHORT"


@pytest.mark.asyncio
async def test_create_position_record_with_sl_tp(
    position_manager, sample_long_order, sample_fill_result
):
    """Test creating position record with stop loss and take profit"""
    sample_long_order.stop_loss = 48000.0
    sample_long_order.take_profit = 52000.0

    with patch(
        "tradeengine.position_manager.position_client.upsert_position",
        new_callable=AsyncMock,
        return_value=PersistResult(ok=True, operation="upsert_position"),
    ) as mock_create:
        await position_manager.create_position_record(
            sample_long_order, sample_fill_result
        )

        call_args = mock_create.call_args[0][0]
        assert call_args["stop_loss"] == 48000.0
        assert call_args["take_profit"] == 52000.0


@pytest.mark.asyncio
async def test_create_position_record_null_fill_price_does_not_raise(
    position_manager, sample_long_order, caplog
):
    """#548: a MARKET order still status=NEW returns fill_price=None
    explicitly (key present, value null). create_position_record must not
    raise `float() argument must be a string or a real number, not
    'NoneType'` and must fall back to order.target_price.
    """
    unfilled_result = {
        "order_id": "binance-order-123",
        "status": "NEW",
        "fill_price": None,
        "total_value": 0,
        "fees": 0.0,
        "fee_asset": None,
        "pnl": None,
        "timestamp": None,
        "amount": sample_long_order.amount,
    }

    with patch(
        "tradeengine.position_manager.position_client.upsert_position",
        new_callable=AsyncMock,
        return_value=PersistResult(ok=True, operation="upsert_position"),
    ) as mock_create:
        await position_manager.create_position_record(
            sample_long_order, unfilled_result
        )

        assert mock_create.called
        call_args = mock_create.call_args[0][0]
        # Falls back to the order's target_price when fill_price is null.
        assert call_args["entry_price"] == sample_long_order.target_price

    assert "float() argument" not in caplog.text
    assert "not 'NoneType'" not in caplog.text


# ============================================================================
# Position Update and PnL Calculation Tests
# ============================================================================


@pytest.mark.asyncio
async def test_update_position_long_opening(
    position_manager, sample_long_order, sample_fill_result
):
    """Test updating position when opening a LONG position"""
    await position_manager.update_position(sample_long_order, sample_fill_result)

    position = position_manager.get_position("BTCUSDT", "LONG")
    assert position is not None
    assert position["quantity"] == 0.001
    assert position["avg_price"] == 50000.0
    assert position["position_side"] == "LONG"


@pytest.mark.asyncio
async def test_update_position_null_fill_price_does_not_raise(
    position_manager, sample_long_order, caplog
):
    """#548: an execution result with fill_price/total_value/pnl/timestamp
    all explicitly None (Binance MARKET order still status=NEW) must not
    raise `float() argument must be a string or a real number, not
    'NoneType'` inside update_position, and must not trip the
    audit_logger.log_error escalation path with that error.
    """
    unfilled_result = {
        "order_id": "binance-order-123",
        "status": "NEW",
        "side": "BUY",
        "type": "MARKET",
        "amount": sample_long_order.amount,
        "fill_price": None,
        "total_value": 0,
        "fees": 0.0,
        "fee_asset": None,
        "pnl": None,
        "timestamp": None,
    }

    await position_manager.update_position(sample_long_order, unfilled_result)

    position = position_manager.get_position("BTCUSDT", "LONG")
    assert position is not None
    # Falls back to the order's target_price when fill_price is null.
    assert position["avg_price"] == sample_long_order.target_price
    assert "float() argument" not in caplog.text
    assert "not 'NoneType'" not in caplog.text


@pytest.mark.asyncio
async def test_update_position_short_opening(
    position_manager, sample_short_order, sample_fill_result
):
    """Test updating position when opening a SHORT position"""
    short_result = sample_fill_result.copy()
    short_result["amount"] = 0.002
    await position_manager.update_position(sample_short_order, short_result)

    position = position_manager.get_position("BTCUSDT", "SHORT")
    assert position is not None
    assert position["quantity"] == pytest.approx(0.002, rel=0.01)
    assert position["avg_price"] == pytest.approx(50000.0, rel=0.01)
    assert position["position_side"] == "SHORT"


@pytest.mark.asyncio
async def test_update_position_long_accumulation(
    position_manager, sample_long_order, sample_fill_result
):
    """Test accumulating to an existing LONG position"""
    # Open initial position
    await position_manager.update_position(sample_long_order, sample_fill_result)

    # Add more to the position
    accumulate_order = TradeOrder(
        position_id="test-long-pos-1",
        symbol="BTCUSDT",
        side="buy",
        type="market",
        amount=0.001,
        target_price=51000.0,
        position_side="LONG",
        exchange="binance",
    )
    accumulate_result = {
        "status": "filled",
        "fill_price": 51000.0,
        "amount": 0.001,
    }

    await position_manager.update_position(accumulate_order, accumulate_result)

    position = position_manager.get_position("BTCUSDT", "LONG")
    assert position["quantity"] == 0.002  # 0.001 + 0.001
    # Average price should be weighted: (50000 * 0.001 + 51000 * 0.001) / 0.002 = 50500
    assert position["avg_price"] == 50500.0
    assert position["accumulation_count"] == 1


@pytest.mark.asyncio
async def test_update_position_long_partial_close(
    position_manager, sample_long_order, sample_fill_result
):
    """Test partially closing a LONG position"""
    # Today's total is loaded; until then a close is held, not added (#1045).
    position_manager._fill_ledger[datetime.now(UTC).date().isoformat()] = Decimal("0")
    # Open position
    await position_manager.update_position(sample_long_order, sample_fill_result)

    # Partially close (sell half)
    close_order = TradeOrder(
        position_id="test-long-pos-1",
        symbol="BTCUSDT",
        side="sell",
        type="market",
        amount=0.0005,
        target_price=52000.0,
        position_side="LONG",
        exchange="binance",
    )
    close_result = {
        "status": "filled",
        "fill_price": 52000.0,
        "amount": 0.0005,
    }

    initial_daily_pnl = position_manager.daily_pnl
    await position_manager.update_position(close_order, close_result)

    position = position_manager.get_position("BTCUSDT", "LONG")
    assert position is not None
    assert position["quantity"] == pytest.approx(0.0005, rel=0.01)  # 0.001 - 0.0005

    # Realized PnL: (52000 - 50000) * 0.0005 = 2000 * 0.0005 = 1.0
    assert position["realized_pnl"] == pytest.approx(1.0, rel=0.01)
    assert position_manager.daily_pnl == pytest.approx(
        initial_daily_pnl + 1.0, rel=0.01
    )


@pytest.mark.asyncio
async def test_update_position_long_full_close(
    position_manager, sample_long_order, sample_fill_result
):
    """Test fully closing a LONG position"""
    # Open position
    await position_manager.update_position(sample_long_order, sample_fill_result)

    # Fully close
    close_order = TradeOrder(
        position_id="test-long-pos-1",
        symbol="BTCUSDT",
        side="sell",
        type="market",
        amount=0.001,
        target_price=52000.0,
        position_side="LONG",
        exchange="binance",
    )
    close_result = {
        "status": "filled",
        "fill_price": 52000.0,
        "amount": 0.001,
    }

    with patch(
        "shared.mysql_client.position_client.close_position", new_callable=AsyncMock
    ) as mock_close:
        await position_manager.update_position(close_order, close_result)

        # Position should be removed
        position = position_manager.get_position("BTCUSDT", "LONG")
        assert position is None

        # Verify close was called in Data Manager
        assert mock_close.called


@pytest.mark.asyncio
async def test_update_position_short_profit_calculation(
    position_manager, sample_short_order, sample_fill_result
):
    """Test PnL calculation for SHORT position (profit when price goes down)"""
    # Today's total is loaded; until then a close is held, not added (#1045).
    position_manager._fill_ledger[datetime.now(UTC).date().isoformat()] = Decimal("0")
    # Open SHORT position at 50000
    short_result = sample_fill_result.copy()
    short_result["amount"] = 0.002
    await position_manager.update_position(sample_short_order, short_result)

    # Close SHORT position at 48000 (profit for SHORT)
    close_order = TradeOrder(
        position_id="test-short-pos-1",
        symbol="BTCUSDT",
        side="buy",
        type="market",
        amount=0.002,
        target_price=48000.0,
        position_side="SHORT",
        exchange="binance",
    )
    close_result = {
        "status": "filled",
        "fill_price": 48000.0,
        "amount": 0.002,
    }

    with patch(
        "shared.mysql_client.position_client.close_position", new_callable=AsyncMock
    ):
        await position_manager.update_position(close_order, close_result)

    # For SHORT: profit = (entry_price - exit_price) * quantity
    # (50000 - 48000) * 0.002 = 2000 * 0.002 = 4.0
    # Position should be closed, so check daily_pnl
    assert position_manager.daily_pnl == pytest.approx(4.0, rel=0.01)


@pytest.mark.asyncio
async def test_unrealized_pnl_long_profit(
    position_manager, sample_long_order, sample_fill_result
):
    """Test unrealized PnL calculation for LONG position in profit"""
    # Open LONG position at 50000
    await position_manager.update_position(sample_long_order, sample_fill_result)

    # Update with higher price (profit) - need to add more to trigger recalculation
    # Actually, unrealized PnL is calculated based on fill_price in update_position
    # Let's add more quantity at higher price to see unrealized PnL
    accumulate_order = TradeOrder(
        position_id="test-long-pos-1",
        symbol="BTCUSDT",
        side="buy",
        type="market",
        amount=0.0,  # No quantity change
        target_price=51000.0,
        position_side="LONG",
        exchange="binance",
    )
    update_result = {
        "status": "filled",
        "fill_price": 51000.0,  # Higher price = profit for LONG
        "amount": 0.0,  # No quantity change
    }

    # Note: update_position calculates unrealized PnL based on fill_price
    # For LONG: unrealized_pnl = (fill_price - avg_price) * quantity
    # Since we're not changing quantity, we need to check the position after update
    await position_manager.update_position(accumulate_order, update_result)

    position = position_manager.get_position("BTCUSDT", "LONG")
    # Unrealized PnL: (51000 - 50000) * 0.001 = 1000 * 0.001 = 1.0
    assert position["unrealized_pnl"] == pytest.approx(1.0, rel=0.01)


@pytest.mark.asyncio
async def test_unrealized_pnl_short_profit(
    position_manager, sample_short_order, sample_fill_result
):
    """Test unrealized PnL calculation for SHORT position in profit"""
    # Open SHORT position at 50000
    short_result = sample_fill_result.copy()
    short_result["amount"] = 0.002
    await position_manager.update_position(sample_short_order, short_result)

    # Update with lower price (profit for SHORT)
    update_order = TradeOrder(
        position_id="test-short-pos-1",
        symbol="BTCUSDT",
        side="sell",
        type="market",
        amount=0.0,
        target_price=49000.0,
        position_side="SHORT",
        exchange="binance",
    )
    update_result = {
        "status": "filled",
        "fill_price": 49000.0,  # Lower price = profit for SHORT
        "amount": 0.0,
    }

    await position_manager.update_position(update_order, update_result)

    position = position_manager.get_position("BTCUSDT", "SHORT")
    # Unrealized PnL: (50000 - 49000) * 0.002 = 1000 * 0.002 = 2.0
    assert position["unrealized_pnl"] == pytest.approx(2.0, rel=0.01)


# ============================================================================
# Risk Management Tests
# ============================================================================


@pytest.mark.asyncio
async def test_check_position_limits_within_limit(position_manager, sample_long_order):
    """Test position limit check when within limits"""
    position_manager.total_portfolio_value = 10000.0
    position_manager.max_position_size_pct = 0.1  # 10% max

    # Order value: 0.001 * 50000 = $50 (0.5% of portfolio, well within 10%)
    with patch(
        "shared.mysql_client.position_client.get_open_positions",
        new_callable=AsyncMock,
        return_value=[],
    ):
        with patch("tradeengine.position_manager.RISK_MANAGEMENT_ENABLED", True):
            result = await position_manager.check_position_limits(sample_long_order)
            assert result is True


@pytest.mark.asyncio
async def test_check_position_limits_exceeded(position_manager, sample_long_order):
    """Test position limit check when limit is exceeded via position_size_pct"""
    position_manager.total_portfolio_value = 10000.0
    position_manager.max_position_size_pct = 0.01  # 1% max

    # Set order position_size_pct to exceed limit
    large_order = TradeOrder(
        position_id="test-large-pos",
        symbol="BTCUSDT",
        side="buy",
        type="market",
        amount=0.01,
        target_price=50000.0,
        position_side="LONG",
        exchange="binance",
        position_size_pct=0.05,  # 5% (exceeds 1% limit)
    )

    with patch(
        "shared.mysql_client.position_client.get_open_positions",
        new_callable=AsyncMock,
        return_value=[],
    ):
        with patch("tradeengine.position_manager.RISK_MANAGEMENT_ENABLED", True):
            result = await position_manager.check_position_limits(large_order)
            assert result is False


@pytest.mark.asyncio
async def test_check_daily_loss_limits_within_limit(position_manager):
    """Test daily loss limit check when within limits"""
    position_manager.total_portfolio_value = 10000.0
    position_manager.max_daily_loss_pct = 0.05  # 5% max daily loss
    position_manager.daily_pnl = -400.0  # -4% loss (within 5% limit)

    with patch(
        "tradeengine.position_manager.trading_store.get_daily_pnl_record",
        new_callable=AsyncMock,
        return_value={"daily_pnl": -400.0},
    ):
        result = await position_manager.check_daily_loss_limits()
        assert result is True


@pytest.mark.asyncio
async def test_check_daily_loss_limits_exceeded(position_manager):
    """Test daily loss limit check when limit is exceeded"""
    position_manager.total_portfolio_value = 10000.0
    position_manager.max_daily_loss_pct = 0.05  # 5% max daily loss = $500
    position_manager.daily_pnl = -600.0  # -6% loss (exceeds 5% limit)

    with patch(
        "tradeengine.position_manager.trading_store.get_daily_pnl_record",
        new_callable=AsyncMock,
        return_value={"daily_pnl": -600.0},
    ):
        result = await position_manager.check_daily_loss_limits()
        assert result is False


@pytest.mark.asyncio
async def test_check_daily_loss_limits_fails_closed_on_refresh_error(
    position_manager,
):
    """#600: a Data Manager outage during the daily-P&L refresh must fail
    CLOSED (reject new entries), not silently evaluate the kill-switch
    against a stale/zero daily_pnl. Previously get_daily_pnl swallowed its
    own exception into None, which the `if daily_pnl is not None:` guard
    left as self.daily_pnl's stale/initial 0.0 — always passing the check."""
    position_manager.total_portfolio_value = 10000.0
    position_manager.max_daily_loss_pct = 0.05
    position_manager.daily_pnl = 0.0  # stale/initial value

    with patch(
        "tradeengine.position_manager.trading_store.get_daily_pnl_record",
        new_callable=AsyncMock,
        side_effect=Exception("Data Manager unreachable"),
    ):
        result = await position_manager.check_daily_loss_limits()
        assert result is False
        assert position_manager._daily_pnl_refresh_stale is True


@pytest.mark.asyncio
async def test_check_daily_loss_limits_recovers_after_refresh_error(
    position_manager,
):
    """#600: once the refresh succeeds again, the stale flag clears and the
    kill-switch resumes evaluating the real daily_pnl."""
    position_manager.total_portfolio_value = 10000.0
    position_manager.max_daily_loss_pct = 0.05
    position_manager._daily_pnl_refresh_stale = True

    with patch(
        "tradeengine.position_manager.trading_store.get_daily_pnl_record",
        new_callable=AsyncMock,
        return_value={"daily_pnl": -100.0},
    ):
        result = await position_manager.check_daily_loss_limits()
        assert result is True
        assert position_manager._daily_pnl_refresh_stale is False


@pytest.mark.asyncio
async def test_empty_daily_pnl_refresh_stays_stale(position_manager):
    position_manager.daily_pnl = -125.0
    position_manager._daily_pnl_refresh_stale = False

    with patch(
        "tradeengine.position_manager.trading_store.get_daily_pnl_record",
        new_callable=AsyncMock,
        return_value=None,
    ):
        await position_manager._refresh_daily_pnl_from_store()

    assert position_manager.daily_pnl == -125.0
    assert position_manager._daily_pnl_refresh_stale is True


@pytest.mark.asyncio
async def test_populated_daily_pnl_restores_after_restart(position_manager):
    with patch(
        "tradeengine.position_manager.trading_store.get_daily_pnl_record",
        new_callable=AsyncMock,
        return_value={"daily_pnl": -321.5},
    ):
        await position_manager._load_daily_pnl_from_store()

    assert position_manager.daily_pnl == pytest.approx(-321.5)
    assert position_manager._daily_pnl_refresh_stale is False


@pytest.mark.asyncio
async def test_missing_daily_pnl_blocks_daily_loss_check(position_manager):
    position_manager._daily_pnl_refresh_stale = False

    with patch(
        "tradeengine.position_manager.trading_store.get_daily_pnl_record",
        new_callable=AsyncMock,
        return_value=None,
    ):
        result = await position_manager.check_daily_loss_limits()

    assert result is False
    assert position_manager._daily_pnl_refresh_stale is True


@pytest.mark.asyncio
async def test_daily_pnl_persist_failure_is_logged_and_counted(
    position_manager, caplog
):
    daily_pnl_persist_failures_consecutive.set(0)
    failure = PersistResult(
        ok=False,
        error="database unavailable",
        operation="update_daily_pnl",
    )

    with (
        patch(
            "tradeengine.position_manager.trading_store.get_daily_pnl_record",
            new_callable=AsyncMock,
            return_value=None,
        ),
        patch(
            "tradeengine.position_manager.trading_store.update_daily_pnl",
            new_callable=AsyncMock,
            return_value=failure,
        ),
        caplog.at_level("ERROR"),
    ):
        await position_manager._sync_positions_to_data_manager()

    assert "database unavailable" in caplog.text
    assert daily_pnl_persist_failures_consecutive._value.get() == 1


@pytest.mark.asyncio
async def test_daily_pnl_rollover_closes_previous_day_before_zero_baseline(
    position_manager,
):
    position_manager._daily_pnl_date = date(2026, 9, 25)
    position_manager._fill_ledger["2026-09-25"] = Decimal("-250")
    position_manager.daily_pnl = -250.0
    current_day = datetime(2026, 9, 26, tzinfo=UTC)

    with (
        patch("tradeengine.position_manager.datetime") as mock_datetime,
        patch(
            "tradeengine.position_manager.trading_store.update_daily_pnl",
            new_callable=AsyncMock,
        ) as mock_update,
    ):
        mock_datetime.now.return_value = current_day
        mock_update.side_effect = [MagicMock(ok=True), MagicMock(ok=True)]

        await position_manager._roll_daily_pnl_if_new_day()

    assert position_manager.daily_pnl == 0.0
    assert position_manager._daily_pnl_date == date(2026, 9, 26)
    assert mock_update.call_args_list[0].args == ("2026-09-25", -250.0)
    assert mock_update.call_args_list[1].args == ("2026-09-26", 0.0)


@pytest.mark.asyncio
async def test_daily_pnl_rollover_sync_does_not_carry_previous_value(
    position_manager,
):
    position_manager._daily_pnl_date = date(2026, 9, 25)
    position_manager._fill_ledger["2026-09-25"] = Decimal("-250")
    position_manager.daily_pnl = -250.0
    current_day = datetime(2026, 9, 26, tzinfo=UTC)

    with (
        patch("tradeengine.position_manager.datetime") as mock_datetime,
        patch(
            "tradeengine.position_manager.trading_store.update_daily_pnl",
            new_callable=AsyncMock,
        ) as mock_update,
    ):
        mock_datetime.now.return_value = current_day
        mock_update.side_effect = [MagicMock(ok=True), MagicMock(ok=True)]

        await position_manager._sync_positions_to_data_manager()

    assert mock_update.call_args_list == [
        (("2026-09-25", -250.0),),
        (("2026-09-26", 0.0),),
    ]


@pytest.mark.asyncio
async def test_daily_pnl_rollover_fill_counts_against_new_day(
    position_manager,
):
    position_manager._daily_pnl_date = date(2026, 9, 25)
    position_manager.daily_pnl = 500.0
    current_day = datetime(2026, 9, 25, tzinfo=UTC)
    position_manager.positions[("BTCUSDT", "LONG")] = {
        "symbol": "BTCUSDT",
        "position_side": "LONG",
        "quantity": 1.0,
        "avg_price": 500.0,
        "unrealized_pnl": 0.0,
        "realized_pnl": 0.0,
        "total_cost": 500.0,
        "total_value": 500.0,
        "entry_time": current_day,
        "last_update": current_day,
    }
    close_order = TradeOrder(
        position_id="test-long-pos-1",
        symbol="BTCUSDT",
        side="sell",
        type="market",
        amount=1.0,
        target_price=200.0,
        position_side="LONG",
        exchange="binance",
    )

    with (
        patch("tradeengine.position_manager.datetime") as mock_datetime,
        patch(
            "tradeengine.position_manager.trading_store.update_daily_pnl",
            new_callable=AsyncMock,
        ) as mock_update,
        patch(
            "shared.mysql_client.position_client.close_position",
            new_callable=AsyncMock,
        ),
    ):
        mock_datetime.now.return_value = datetime(2026, 9, 26, tzinfo=UTC)
        mock_update.side_effect = [MagicMock(ok=True), MagicMock(ok=True)]

        await position_manager.update_position(
            close_order, {"fill_price": 200.0, "amount": 1.0}
        )

    assert position_manager.daily_pnl == -300.0


@pytest.mark.asyncio
async def test_daily_pnl_rollover_is_idempotent(position_manager):
    position_manager._daily_pnl_date = date(2026, 9, 25)
    position_manager._fill_ledger["2026-09-25"] = Decimal("-250")
    position_manager.daily_pnl = -250.0
    current_day = datetime(2026, 9, 26, tzinfo=UTC)

    with (
        patch("tradeengine.position_manager.datetime") as mock_datetime,
        patch(
            "tradeengine.position_manager.trading_store.update_daily_pnl",
            new_callable=AsyncMock,
        ) as mock_update,
    ):
        mock_datetime.now.return_value = current_day
        mock_update.side_effect = [MagicMock(ok=True), MagicMock(ok=True)]

        assert await position_manager._roll_daily_pnl_if_new_day() is True
        assert await position_manager._roll_daily_pnl_if_new_day() is False

    assert mock_update.call_count == 2


@pytest.mark.asyncio
async def test_update_daily_pnl_returns_failure_and_logs_exception(caplog):
    client = TradingStoreClient()
    client.data_manager_client._client.request = AsyncMock(
        side_effect=RuntimeError("database unavailable")
    )

    with caplog.at_level("ERROR"):
        result = await client.update_daily_pnl("2026-09-24", -5.0)

    assert result.ok is False
    assert result.error == "database unavailable"
    assert "database unavailable" in caplog.text


@pytest.mark.asyncio
async def test_check_algo_order_limits_fails_closed_on_exchange_error(
    position_manager, sample_long_order
):
    """#600: was 'return True  # Fail-safe to allow trades if API check
    fails' — actually fail-OPEN. An algo-order-limit API failure must now
    reject the entry rather than risk placing it with no room for its
    SL/TP OCO (Binance -4045), which previously left the position naked."""
    position_manager.exchange.get_open_algo_orders = AsyncMock(
        side_effect=Exception("Binance API unreachable")
    )

    result = await position_manager.check_algo_order_limits(sample_long_order)
    assert result is False


@pytest.mark.asyncio
async def test_check_position_limits_includes_portfolio_exposure(
    position_manager, sample_long_order
):
    """Test that check_position_limits includes portfolio exposure check"""
    position_manager.total_portfolio_value = 10000.0
    position_manager.max_portfolio_exposure_pct = 0.8  # 80% max exposure

    # No existing positions, so exposure is 0%
    with patch(
        "shared.mysql_client.position_client.get_open_positions",
        new_callable=AsyncMock,
        return_value=[],
    ):
        result = await position_manager.check_position_limits(sample_long_order)
        assert result is True


@pytest.mark.asyncio
async def test_check_position_limits_portfolio_exposure_exceeded(
    position_manager, sample_long_order
):
    """Test that check_position_limits rejects when portfolio exposure is exceeded"""
    position_manager.total_portfolio_value = 10000.0
    position_manager.max_portfolio_exposure_pct = 0.5  # 50% max exposure

    # Add existing positions totaling 60% exposure
    # Note: check_position_limits checks current exposure, not including the new order
    position_manager.positions = {
        ("BTCUSDT", "LONG"): {
            "symbol": "BTCUSDT",
            "position_side": "LONG",
            "quantity": 0.1,
            "avg_price": 50000.0,
            "total_value": 5000.0,  # 50% of portfolio
        },
        ("ETHUSDT", "LONG"): {
            "symbol": "ETHUSDT",
            "position_side": "LONG",
            "quantity": 0.33,
            "avg_price": 3000.0,
            "total_value": 1000.0,  # 10% of portfolio
        },
    }
    # Total current exposure: 60% (exceeds 50% limit)
    # check_position_limits checks current_exposure > max_portfolio_exposure_pct
    # Note: _refresh_positions_from_data_manager will be called, so we need to mock it
    # to return the positions we set, otherwise it will clear them

    mock_positions_data = [
        {
            "symbol": "BTCUSDT",
            "position_side": "LONG",
            "quantity": 0.1,
            "avg_price": 50000.0,
            "total_value": 5000.0,
        },
        {
            "symbol": "ETHUSDT",
            "position_side": "LONG",
            "quantity": 0.33,
            "avg_price": 3000.0,
            "total_value": 1000.0,
        },
    ]

    with patch(
        "shared.mysql_client.position_client.get_open_positions",
        new_callable=AsyncMock,
        return_value=mock_positions_data,
    ):
        with patch("tradeengine.position_manager.RISK_MANAGEMENT_ENABLED", True):
            result = await position_manager.check_position_limits(sample_long_order)
            assert result is False


@pytest.mark.asyncio
async def test_exchange_truth_notional_enforces_portfolio_exposure(
    position_manager, sample_long_order
):
    from tradeengine.exchange_truth_store import ExchangeTruthStore

    store = ExchangeTruthStore()
    await store.seed_from_rest(
        [
            {
                "symbol": "BTCUSDT",
                "positionSide": "LONG",
                "positionAmt": "0.02",
                "entryPrice": "50000",
                "markPrice": "50000",
                "notional": "1000",
            }
        ],
        [],
    )
    position_manager.exchange_truth_store = store
    position_manager.total_portfolio_value = 1000.0
    position_manager.equity = 1000.0
    position_manager.max_portfolio_exposure_pct = 0.5

    with (
        patch("tradeengine.position_manager.TE_EXCHANGE_TRUTH_STORE_ENABLED", "on"),
        patch.object(
            position_manager,
            "_get_allowed_symbols",
            new_callable=AsyncMock,
            return_value=[],
        ),
        patch.object(
            position_manager,
            "_refresh_portfolio_value",
            new_callable=AsyncMock,
            return_value=True,
        ),
        patch.object(
            position_manager,
            "get_position_size_limit",
            new_callable=AsyncMock,
            return_value=100.0,
        ),
    ):
        result = await position_manager.check_position_limits(sample_long_order)

    assert result is False
    assert position_manager.rejection_reason == "portfolio_exposure"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("entry_price", "failed_closed"),
    [
        (
            "0",
            True,
        ),  # no mark, no notional and no entry price: nothing to value the position at
        ("50000", False),  # a fresh snapshot is valued at its entry price (#755)
    ],
)
async def test_exchange_truth_missing_price_fails_closed_only_when_nothing_prices_it(
    position_manager, sample_long_order, entry_price, failed_closed
):
    from tradeengine.exchange_truth_store import ExchangeTruthStore

    store = ExchangeTruthStore()
    await store.seed_from_rest(
        [
            {
                "symbol": "BTCUSDT",
                "positionSide": "LONG",
                "positionAmt": "0.02",
                "entryPrice": entry_price,
                "markPrice": "0",
                "notional": "0",
            }
        ],
        [],
    )
    position_manager.exchange_truth_store = store

    with (
        patch("tradeengine.position_manager.TE_EXCHANGE_TRUTH_STORE_ENABLED", "on"),
        patch.object(
            position_manager,
            "_get_allowed_symbols",
            new_callable=AsyncMock,
            return_value=[],
        ),
        patch.object(
            position_manager,
            "_refresh_portfolio_value",
            new_callable=AsyncMock,
            return_value=True,
        ),
        patch.object(
            position_manager,
            "get_position_size_limit",
            new_callable=AsyncMock,
            return_value=100.0,
        ),
    ):
        result = await position_manager.check_position_limits(sample_long_order)

    assert (position_manager.rejection_reason == "refresh_failure") is failed_closed
    if failed_closed:
        assert result is False


@pytest.mark.asyncio
async def test_exchange_truth_empty_store_ignores_stale_local_rows(
    position_manager, sample_long_order
):
    from tradeengine.exchange_truth_store import ExchangeTruthStore

    store = ExchangeTruthStore()
    await store.seed_from_rest([], [])
    position_manager.exchange_truth_store = store
    position_manager.positions = {
        ("BTCUSDT", "LONG"): {
            "quantity": 0.1,
            "avg_price": 50000.0,
        }
    }

    with (
        patch("tradeengine.position_manager.TE_EXCHANGE_TRUTH_STORE_ENABLED", "on"),
        patch.object(
            position_manager,
            "_get_allowed_symbols",
            new_callable=AsyncMock,
            return_value=[],
        ),
        patch.object(
            position_manager,
            "_refresh_portfolio_value",
            new_callable=AsyncMock,
            return_value=True,
        ),
        patch.object(
            position_manager,
            "get_position_size_limit",
            new_callable=AsyncMock,
            return_value=100.0,
        ),
    ):
        result = await position_manager.check_position_limits(sample_long_order)

    assert result is True
    assert position_manager.rejection_reason is None
    assert position_manager._calculate_portfolio_exposure() == 0.0


@pytest.mark.asyncio
async def test_calculate_portfolio_exposure(position_manager):
    """Test portfolio exposure calculation"""
    position_manager.total_portfolio_value = 10000.0
    position_manager.equity = 10000.0

    # Add positions
    position_manager.positions = {
        ("BTCUSDT", "LONG"): {
            "quantity": 0.1,
            "avg_price": 50000.0,
        },
        ("ETHUSDT", "LONG"): {
            "quantity": 0.33,
            "avg_price": 3000.0,
        },
    }

    exposure = position_manager._calculate_portfolio_exposure()
    # BTC: 0.1 * 50000 = $5000 (50%)
    # ETH: 0.33 * 3000 = $1000 (10%)
    # Total: 60%
    assert exposure == pytest.approx(0.6, rel=0.01)


def test_exposure_uses_equity_and_reports_available_comparison(position_manager):
    position_manager.equity = 10000.0
    position_manager.total_portfolio_value = 4700.0
    position_manager.positions = {
        ("BTCUSDT", "LONG"): {
            "quantity": 0.11,
            "mark_price": 50000.0,
        }
    }

    assert position_manager._calculate_portfolio_exposure() == pytest.approx(0.55)
    summary = position_manager.get_portfolio_summary()
    assert summary["exposure_base"] == "equity"
    assert summary["equity_exposure"] == pytest.approx(0.55)
    assert summary["available_exposure"] == pytest.approx(5500 / 4700)


@pytest.mark.asyncio
async def test_increasing_order_uses_projected_equity_exposure(
    position_manager, sample_long_order
):
    position_manager.equity = 10000.0
    position_manager.total_portfolio_value = 4700.0
    position_manager.max_portfolio_exposure_pct = 0.8
    position_manager.positions = {
        ("BTCUSDT", "LONG"): {
            "quantity": 0.158,
            "mark_price": 50000.0,
        }
    }
    sample_long_order.amount = 0.006

    with (
        patch.object(
            position_manager,
            "_get_allowed_symbols",
            new_callable=AsyncMock,
            return_value=[],
        ),
        patch.object(
            position_manager,
            "_refresh_portfolio_value",
            new_callable=AsyncMock,
            return_value=True,
        ),
        patch.object(
            position_manager,
            "_refresh_positions_from_data_manager",
            new_callable=AsyncMock,
        ),
        patch.object(
            position_manager,
            "get_position_size_limit",
            new_callable=AsyncMock,
            return_value=1.0,
        ),
    ):
        result = await position_manager.check_position_limits(sample_long_order)

    assert result is False
    assert position_manager.rejection_reason == "portfolio_exposure"


@pytest.mark.asyncio
async def test_reduce_only_order_passes_exposure_gate_above_cap(
    position_manager, sample_long_order
):
    position_manager.equity = 10000.0
    position_manager.total_portfolio_value = 4700.0
    position_manager.max_portfolio_exposure_pct = 0.5
    position_manager.positions = {
        ("BTCUSDT", "LONG"): {
            "quantity": 0.11,
            "mark_price": 50000.0,
        }
    }
    sample_long_order.side = "sell"
    sample_long_order.position_side = "LONG"
    sample_long_order.reduce_only = True
    sample_long_order.amount = 0.01

    with (
        patch.object(
            position_manager,
            "_get_allowed_symbols",
            new_callable=AsyncMock,
            return_value=[],
        ),
        patch.object(
            position_manager,
            "_refresh_portfolio_value",
            new_callable=AsyncMock,
            return_value=True,
        ),
        patch.object(
            position_manager,
            "_refresh_positions_from_data_manager",
            new_callable=AsyncMock,
        ),
        patch.object(
            position_manager,
            "get_position_size_limit",
            new_callable=AsyncMock,
            return_value=1.0,
        ),
    ):
        result = await position_manager.check_position_limits(sample_long_order)

    assert result is True
    assert position_manager.rejection_reason is None


def _reduce_only_over_cap(position_manager, order):
    """A reduce-only sell of an open long while exposure is above the cap."""
    position_manager.equity = 10000.0
    position_manager.total_portfolio_value = 4700.0
    position_manager.max_portfolio_exposure_pct = 0.5
    position_manager.positions = {
        ("BTCUSDT", "LONG"): {"quantity": 0.11, "mark_price": 50000.0}
    }
    order.side = "sell"
    order.position_side = "LONG"
    order.reduce_only = True
    order.amount = 0.01


def _risk_patches(position_manager, allowed=()):
    return (
        patch.object(
            position_manager,
            "_get_allowed_symbols",
            new_callable=AsyncMock,
            return_value=list(allowed),
        ),
        patch.object(
            position_manager,
            "_refresh_portfolio_value",
            new_callable=AsyncMock,
            return_value=True,
        ),
        patch.object(
            position_manager,
            "_refresh_positions_from_data_manager",
            new_callable=AsyncMock,
        ),
        patch.object(
            position_manager,
            "get_position_size_limit",
            new_callable=AsyncMock,
            return_value=1.0,
        ),
    )


@pytest.mark.asyncio
async def test_reduce_only_order_still_hits_the_algo_order_limit(
    position_manager, sample_long_order, mock_exchange
):
    """The reduce-only pass-through skips only the exposure gate (#721)."""
    _reduce_only_over_cap(position_manager, sample_long_order)
    mock_exchange.get_open_algo_orders = AsyncMock(
        return_value=[{"algoId": i} for i in range(9)]
    )

    patches = _risk_patches(position_manager)
    with patches[0], patches[1], patches[2], patches[3]:
        result = await position_manager.check_position_limits(sample_long_order)

    assert result is False
    assert position_manager.rejection_reason == "algo_order_limits"


@pytest.mark.asyncio
async def test_reduce_only_order_still_hits_the_per_order_size_limit(
    position_manager, sample_long_order
):
    _reduce_only_over_cap(position_manager, sample_long_order)
    position_manager.max_position_size_pct = 0.1
    sample_long_order.position_size_pct = 0.5

    patches = _risk_patches(position_manager)
    with patches[0], patches[1], patches[2], patches[3]:
        result = await position_manager.check_position_limits(sample_long_order)

    assert result is False
    assert position_manager.rejection_reason == "position_size_pct"


@pytest.mark.asyncio
async def test_reduce_only_order_still_hits_the_symbol_whitelist(
    position_manager, sample_long_order
):
    _reduce_only_over_cap(position_manager, sample_long_order)

    patches = _risk_patches(position_manager, allowed=["ETHUSDT"])
    with patches[0], patches[1], patches[2], patches[3]:
        result = await position_manager.check_position_limits(sample_long_order)

    assert result is False
    assert position_manager.rejection_reason == "symbol_not_allowed"


@pytest.mark.asyncio
async def test_algo_limit_is_checked_before_the_exposure_gate(
    position_manager, sample_long_order, mock_exchange
):
    """An increasing order over the cap that also hits the algo limit reports the algo limit."""
    position_manager.equity = 10000.0
    position_manager.total_portfolio_value = 4700.0
    position_manager.max_portfolio_exposure_pct = 0.1
    position_manager.positions = {
        ("BTCUSDT", "LONG"): {"quantity": 0.158, "mark_price": 50000.0}
    }
    sample_long_order.amount = 0.006
    mock_exchange.get_open_algo_orders = AsyncMock(
        return_value=[{"algoId": i} for i in range(9)]
    )

    patches = _risk_patches(position_manager)
    with patches[0], patches[1], patches[2], patches[3]:
        result = await position_manager.check_position_limits(sample_long_order)

    assert result is False
    assert position_manager.rejection_reason == "algo_order_limits"


@pytest.mark.asyncio
async def test_zero_equity_rejects_an_increasing_order_as_insufficient_margin(
    position_manager, sample_long_order
):
    """The cap is measured on equity, so an increasing order cannot be projected without it."""
    position_manager.equity = 0.0
    position_manager.total_portfolio_value = 4700.0

    patches = _risk_patches(position_manager)
    with patches[0], patches[1], patches[2], patches[3]:
        result = await position_manager.check_position_limits(sample_long_order)

    assert result is False
    assert position_manager.rejection_reason == "insufficient_margin"


@pytest.mark.asyncio
async def test_zero_available_margin_still_rejects_as_insufficient_margin(
    position_manager, sample_long_order
):
    """The guard on free margin is separate from the equity cap and stays (#721)."""
    position_manager.equity = 10000.0
    position_manager.total_portfolio_value = 0.0

    patches = _risk_patches(position_manager)
    with patches[0], patches[1], patches[2], patches[3]:
        result = await position_manager.check_position_limits(sample_long_order)

    assert result is False
    assert position_manager.rejection_reason == "insufficient_margin"


# ============================================================================
# Zero-Balance / Insufficient Margin Tests (#352)
# ============================================================================


@pytest.mark.asyncio
async def test_check_position_limits_zero_portfolio_value(
    position_manager, sample_long_order, caplog
):
    """AC-1 (#352): zero portfolio value returns distinct insufficient-margin rejection"""
    position_manager.total_portfolio_value = 0.0
    position_manager.equity = 0.0
    position_manager.max_portfolio_exposure_pct = 0.5
    caplog.set_level("ERROR")

    with patch.object(
        position_manager,
        "_refresh_portfolio_value",
        new_callable=AsyncMock,
        return_value=True,
    ):
        with patch(
            "shared.mysql_client.position_client.get_open_positions",
            new_callable=AsyncMock,
            return_value=[],
        ):
            with patch("tradeengine.position_manager.RISK_MANAGEMENT_ENABLED", True):
                result = await position_manager.check_position_limits(sample_long_order)
                assert result is False
                assert position_manager.rejection_reason == "insufficient_margin"
                assert any("Insufficient margin" in msg for msg in caplog.messages), (
                    "expected distinct insufficient-margin log message"
                )


@pytest.mark.asyncio
async def test_check_position_limits_negative_portfolio_value(
    position_manager, sample_long_order, caplog
):
    """AC-1 (#352): negative portfolio value also returns insufficient-margin rejection"""
    position_manager.total_portfolio_value = -500.0
    position_manager.equity = -500.0
    position_manager.max_portfolio_exposure_pct = 0.5
    caplog.set_level("ERROR")

    with patch.object(
        position_manager,
        "_refresh_portfolio_value",
        new_callable=AsyncMock,
        return_value=True,
    ):
        with patch(
            "shared.mysql_client.position_client.get_open_positions",
            new_callable=AsyncMock,
            return_value=[],
        ):
            with patch("tradeengine.position_manager.RISK_MANAGEMENT_ENABLED", True):
                result = await position_manager.check_position_limits(sample_long_order)
                assert result is False
                assert position_manager.rejection_reason == "insufficient_margin"
                assert any("Insufficient margin" in msg for msg in caplog.messages), (
                    "expected distinct insufficient-margin log message"
                )


@pytest.mark.asyncio
async def test_check_position_limits_small_positive_balance(
    position_manager, sample_long_order
):
    """A small positive equity balance rejects an order that exceeds the cap."""
    position_manager.total_portfolio_value = 1.0
    position_manager.equity = 1.0
    position_manager.max_portfolio_exposure_pct = 0.8

    with patch.object(
        position_manager,
        "_refresh_portfolio_value",
        new_callable=AsyncMock,
        return_value=True,
    ):
        with patch(
            "shared.mysql_client.position_client.get_open_positions",
            new_callable=AsyncMock,
            return_value=[],
        ):
            with patch("tradeengine.position_manager.RISK_MANAGEMENT_ENABLED", True):
                result = await position_manager.check_position_limits(sample_long_order)
                assert result is False
                assert position_manager.rejection_reason == "portfolio_exposure"


@pytest.mark.asyncio
async def test_check_position_limits_refresh_failure(
    position_manager, sample_long_order
):
    """AC-3 (#352): refresh failure is rejected without exposure-calculation side effects"""
    with patch.object(
        position_manager,
        "_refresh_portfolio_value",
        new_callable=AsyncMock,
        return_value=False,
    ):
        with patch("tradeengine.position_manager.RISK_MANAGEMENT_ENABLED", True):
            result = await position_manager.check_position_limits(sample_long_order)
            assert result is False
            assert position_manager.rejection_reason == "refresh_failure"


@pytest.mark.asyncio
async def test_calculate_portfolio_exposure_zero_value(position_manager):
    """AC-2 (#352): _calculate_portfolio_exposure returns 1.0 for zero/negative capital"""
    position_manager.total_portfolio_value = 0.0
    position_manager.equity = 0.0

    exposure = position_manager._calculate_portfolio_exposure()
    assert exposure == 1.0

    position_manager.total_portfolio_value = -100.0
    position_manager.equity = -100.0
    exposure = position_manager._calculate_portfolio_exposure()
    assert exposure == 1.0


# ============================================================================
# Position Query Tests
# ============================================================================


@pytest.mark.asyncio
async def test_get_position_exists(
    position_manager, sample_long_order, sample_fill_result
):
    """Test getting an existing position"""
    await position_manager.update_position(sample_long_order, sample_fill_result)

    position = position_manager.get_position("BTCUSDT", "LONG")
    assert position is not None
    assert position["symbol"] == "BTCUSDT"
    assert position["position_side"] == "LONG"


@pytest.mark.asyncio
async def test_get_position_not_exists(position_manager):
    """Test getting a non-existent position"""
    position = position_manager.get_position("BTCUSDT", "LONG")
    assert position is None


@pytest.mark.asyncio
async def test_get_positions_by_symbol(
    position_manager, sample_long_order, sample_short_order, sample_fill_result
):
    """Test getting all positions for a symbol (hedge mode)"""
    # Create both LONG and SHORT positions for same symbol
    await position_manager.update_position(sample_long_order, sample_fill_result)

    short_result = sample_fill_result.copy()
    short_result["amount"] = 0.002
    await position_manager.update_position(sample_short_order, short_result)

    positions = position_manager.get_positions_by_symbol("BTCUSDT")
    assert len(positions) == 2

    # Verify both LONG and SHORT exist
    position_sides = {pos["position_side"] for pos in positions}
    assert "LONG" in position_sides
    assert "SHORT" in position_sides


@pytest.mark.asyncio
async def test_get_all_positions(
    position_manager, sample_long_order, sample_fill_result
):
    """Test getting all positions"""
    await position_manager.update_position(sample_long_order, sample_fill_result)

    # Add another position
    eth_order = TradeOrder(
        position_id="test-eth-pos",
        symbol="ETHUSDT",
        side="buy",
        type="market",
        amount=0.1,
        target_price=3000.0,
        position_side="LONG",
        exchange="binance",
    )
    eth_result = {
        "status": "filled",
        "fill_price": 3000.0,
        "amount": 0.1,
    }
    await position_manager.update_position(eth_order, eth_result)

    all_positions = position_manager.get_positions()
    assert len(all_positions) == 2
    assert ("BTCUSDT", "LONG") in all_positions
    assert ("ETHUSDT", "LONG") in all_positions


# ============================================================================
# Position Risk Order Updates
# ============================================================================


@pytest.mark.asyncio
async def test_update_position_risk_orders_stop_loss(
    position_manager, sample_long_order, sample_fill_result
):
    """Test updating position with stop loss order ID"""
    await position_manager.update_position(sample_long_order, sample_fill_result)

    with patch(
        "shared.mysql_client.position_client.update_position_risk_orders",
        new_callable=AsyncMock,
    ) as mock_update:
        await position_manager.update_position_risk_orders(
            "test-long-pos-1", stop_loss_order_id="sl-order-123"
        )

        assert mock_update.called
        call_args = mock_update.call_args
        assert call_args[0][0] == "test-long-pos-1"  # position_id
        assert "stop_loss_order_id" in call_args[0][1]
        assert call_args[0][1]["stop_loss_order_id"] == "sl-order-123"


@pytest.mark.asyncio
async def test_update_position_risk_orders_take_profit(
    position_manager, sample_long_order, sample_fill_result
):
    """Test updating position with take profit order ID"""
    await position_manager.update_position(sample_long_order, sample_fill_result)

    with patch(
        "shared.mysql_client.position_client.update_position_risk_orders",
        new_callable=AsyncMock,
    ) as mock_update:
        await position_manager.update_position_risk_orders(
            "test-long-pos-1", take_profit_order_id="tp-order-456"
        )

        assert mock_update.called
        call_args = mock_update.call_args
        assert call_args[0][0] == "test-long-pos-1"  # position_id
        assert "take_profit_order_id" in call_args[0][1]
        assert call_args[0][1]["take_profit_order_id"] == "tp-order-456"


@pytest.mark.asyncio
async def test_update_position_risk_orders_both(
    position_manager, sample_long_order, sample_fill_result
):
    """Test updating position with both SL and TP order IDs"""
    await position_manager.update_position(sample_long_order, sample_fill_result)

    with patch(
        "shared.mysql_client.position_client.update_position_risk_orders",
        new_callable=AsyncMock,
    ) as mock_update:
        await position_manager.update_position_risk_orders(
            "test-long-pos-1",
            stop_loss_order_id="sl-order-123",
            take_profit_order_id="tp-order-456",
        )

        assert mock_update.called
        call_args = mock_update.call_args[0][1]  # Second arg is the update_data dict
        assert call_args["stop_loss_order_id"] == "sl-order-123"
        assert call_args["take_profit_order_id"] == "tp-order-456"


# ============================================================================
# Position Closing Tests
# ============================================================================


@pytest.mark.asyncio
async def test_close_position_record_long(position_manager):
    """Test closing a LONG position record"""
    exit_result = {
        "position_id": "test-long-pos-1",
        "strategy_id": "test_strategy",
        "symbol": "BTCUSDT",
        "position_side": "LONG",
        "exchange": "binance",
        "entry_price": 50000.0,
        "exit_price": 52000.0,
        "quantity": 0.001,
        "entry_time": datetime.now(UTC),
        "entry_commission": 0.05,
        "exit_commission": 0.052,
        "order_id": "exit-order-123",
        "close_reason": "take_profit",
    }

    with patch(
        "shared.mysql_client.position_client.update_position", new_callable=AsyncMock
    ) as mock_update:
        await position_manager.close_position_record("test-long-pos-1", exit_result)

        assert mock_update.called
        # update_position(position_id, update_data) - second arg is update_data
        call_args = mock_update.call_args[0][1]
        assert call_args["status"] == "closed"
        assert "exit_price" in call_args
        assert "pnl" in call_args


@pytest.mark.asyncio
async def test_close_position_record_short(position_manager):
    """Test closing a SHORT position record"""
    exit_result = {
        "position_id": "test-short-pos-1",
        "strategy_id": "test_strategy",
        "symbol": "BTCUSDT",
        "position_side": "SHORT",
        "exchange": "binance",
        "entry_price": 50000.0,
        "exit_price": 48000.0,
        "quantity": 0.002,
        "entry_time": datetime.now(UTC),
        "entry_commission": 0.1,
        "exit_commission": 0.096,
        "order_id": "exit-order-456",
        "close_reason": "stop_loss",
    }

    with patch(
        "shared.mysql_client.position_client.update_position", new_callable=AsyncMock
    ) as mock_update:
        await position_manager.close_position_record("test-short-pos-1", exit_result)

        assert mock_update.called
        # update_position(position_id, update_data) - second arg is update_data
        call_args = mock_update.call_args[0][1]
        assert call_args["status"] == "closed"
        assert "exit_price" in call_args
        assert "pnl" in call_args


# ============================================================================
# Risk Limit Configuration Tests
# ============================================================================


def test_set_risk_limits(position_manager):
    """Test setting risk management limits"""
    position_manager.set_risk_limits(
        max_position_size_pct=0.15,
        max_daily_loss_pct=0.08,
        max_portfolio_exposure_pct=0.9,
    )

    assert position_manager.max_position_size_pct == 0.15
    assert position_manager.max_daily_loss_pct == 0.08
    assert position_manager.max_portfolio_exposure_pct == 0.9


def test_set_portfolio_value(position_manager):
    """Test setting portfolio value"""
    position_manager.set_portfolio_value(20000.0)
    assert position_manager.total_portfolio_value == 20000.0


# ============================================================================
# Edge Cases and Error Handling
# ============================================================================


@pytest.mark.asyncio
async def test_update_position_with_string_prices(position_manager, sample_long_order):
    """Test updating position with string prices (from API responses)"""
    result = {
        "status": "filled",
        "fill_price": "50000.0",  # String price
        "amount": "0.001",  # String amount
    }

    await position_manager.update_position(sample_long_order, result)

    position = position_manager.get_position("BTCUSDT", "LONG")
    assert position is not None
    assert isinstance(position["avg_price"], float)
    assert position["avg_price"] == 50000.0


@pytest.mark.asyncio
async def test_update_position_zero_quantity_close(
    position_manager, sample_long_order, sample_fill_result
):
    """Test closing position with exact quantity match"""
    # Open position
    await position_manager.update_position(sample_long_order, sample_fill_result)

    # Close with exact quantity
    close_order = TradeOrder(
        position_id="test-long-pos-1",
        symbol="BTCUSDT",
        side="sell",
        type="market",
        amount=0.001,  # Exact match
        target_price=52000.0,
        position_side="LONG",
        exchange="binance",
    )
    close_result = {
        "status": "filled",
        "fill_price": 52000.0,
        "amount": 0.001,
    }

    with patch(
        "shared.mysql_client.position_client.close_position", new_callable=AsyncMock
    ):
        await position_manager.update_position(close_order, close_result)

        # Position should be removed
        position = position_manager.get_position("BTCUSDT", "LONG")
        assert position is None


@pytest.mark.asyncio
async def test_update_position_over_close(
    position_manager, sample_long_order, sample_fill_result
):
    """Test closing more than position quantity (edge case)"""
    # Open position with 0.001
    await position_manager.update_position(sample_long_order, sample_fill_result)

    # Try to close more than we have
    close_order = TradeOrder(
        position_id="test-long-pos-1",
        symbol="BTCUSDT",
        side="sell",
        type="market",
        amount=0.002,  # More than position quantity
        target_price=52000.0,
        position_side="LONG",
        exchange="binance",
    )
    close_result = {
        "status": "filled",
        "fill_price": 52000.0,
        "amount": 0.002,
    }

    with patch(
        "shared.mysql_client.position_client.close_position", new_callable=AsyncMock
    ):
        await position_manager.update_position(close_order, close_result)

        # Position should be closed (quantity becomes 0 or negative)
        position = position_manager.get_position("BTCUSDT", "LONG")
        assert position is None  # Position removed when quantity <= 0


class TestPositionManagerHelperMethods:
    """Test position manager helper methods for coverage"""

    def test_get_portfolio_summary_helper(self, position_manager):
        """Test getting portfolio summary"""
        summary = position_manager.get_portfolio_summary()
        assert isinstance(summary, dict)
        assert "total_positions" in summary or "positions" in summary

    def test_get_daily_pnl_helper(self, position_manager):
        """Test getting daily PnL"""
        pnl = position_manager.get_daily_pnl()
        assert isinstance(pnl, int | float)

    def test_get_total_unrealized_pnl_helper(self, position_manager):
        """Test getting total unrealized PnL"""
        pnl = position_manager.get_total_unrealized_pnl()
        assert isinstance(pnl, int | float)

    @pytest.mark.asyncio
    async def test_reset_daily_pnl_helper(self, position_manager):
        """Test resetting daily PnL"""
        position_manager.daily_pnl = 100.0
        with patch(
            "tradeengine.position_manager.trading_store.update_daily_pnl",
            new_callable=AsyncMock,
        ):
            await position_manager.reset_daily_pnl()
            assert position_manager.daily_pnl == 0.0


class TestSymbolWhitelist:
    """Tests for P6.3 symbol whitelist pre-trade risk check (petrosa_k8s#609)."""

    @pytest.mark.asyncio
    async def test_symbol_not_in_whitelist_is_rejected(
        self, position_manager, sample_long_order
    ):
        """Order for a symbol not in the whitelist must be rejected."""
        with patch.object(
            position_manager,
            "_get_allowed_symbols",
            new_callable=AsyncMock,
            return_value=["ETHUSDT", "BNBUSDT"],
        ):
            with patch("tradeengine.position_manager.RISK_MANAGEMENT_ENABLED", True):
                result = await position_manager.check_position_limits(sample_long_order)

        assert result is False
        assert position_manager.rejection_reason == "symbol_not_allowed"

    @pytest.mark.asyncio
    async def test_symbol_in_whitelist_proceeds(
        self, position_manager, sample_long_order
    ):
        """Order for a symbol on the whitelist must not be rejected by the whitelist check."""
        position_manager.total_portfolio_value = 10000.0
        position_manager.equity = 10000.0
        with patch.object(
            position_manager,
            "_get_allowed_symbols",
            new_callable=AsyncMock,
            return_value=["BTCUSDT", "ETHUSDT"],
        ):
            with patch("tradeengine.position_manager.RISK_MANAGEMENT_ENABLED", True):
                with patch.object(
                    position_manager,
                    "_refresh_portfolio_value",
                    new_callable=AsyncMock,
                    return_value=True,
                ):
                    with patch.object(
                        position_manager,
                        "_refresh_positions_from_data_manager",
                        new_callable=AsyncMock,
                    ):
                        result = await position_manager.check_position_limits(
                            sample_long_order
                        )

        assert result is True
        assert position_manager.rejection_reason is None

    @pytest.mark.asyncio
    async def test_empty_whitelist_allows_all_symbols(
        self, position_manager, sample_long_order
    ):
        """Empty allowed_symbols list means all symbols are permitted (safe default)."""
        position_manager.total_portfolio_value = 10000.0
        position_manager.equity = 10000.0
        with patch.object(
            position_manager,
            "_get_allowed_symbols",
            new_callable=AsyncMock,
            return_value=[],
        ):
            with patch("tradeengine.position_manager.RISK_MANAGEMENT_ENABLED", True):
                with patch.object(
                    position_manager,
                    "_refresh_portfolio_value",
                    new_callable=AsyncMock,
                    return_value=True,
                ):
                    with patch.object(
                        position_manager,
                        "_refresh_positions_from_data_manager",
                        new_callable=AsyncMock,
                    ):
                        result = await position_manager.check_position_limits(
                            sample_long_order
                        )

        assert result is True

    @pytest.mark.asyncio
    async def test_get_allowed_symbols_falls_back_to_defaults(self, position_manager):
        """_get_allowed_symbols returns DEFAULT_TRADING_PARAMETERS['allowed_symbols'] when config unavailable."""
        with patch(
            "tradeengine.position_manager.PositionManager._get_allowed_symbols",
            wraps=position_manager._get_allowed_symbols,
        ):
            with patch(
                "tradeengine.api_filter_routes.get_config_manager",
                side_effect=Exception("no config manager"),
            ):
                with patch(
                    "tradeengine.defaults.DEFAULT_TRADING_PARAMETERS",
                    {"allowed_symbols": ["BTCUSDT"]},
                ):
                    result = await position_manager._get_allowed_symbols()

        assert result == ["BTCUSDT"]

    @pytest.mark.asyncio
    async def test_get_allowed_symbols_uses_live_config(self, position_manager):
        """_get_allowed_symbols prefers live config over defaults."""
        mock_mgr = AsyncMock()
        mock_mgr.get_config = AsyncMock(
            return_value={"allowed_symbols": ["ETHUSDT", "SOLUSDT"]}
        )
        with patch(
            "tradeengine.api_filter_routes.get_config_manager",
            return_value=mock_mgr,
        ):
            result = await position_manager._get_allowed_symbols()

        assert result == ["ETHUSDT", "SOLUSDT"]

    @pytest.mark.asyncio
    async def test_risk_disabled_bypasses_whitelist(
        self, position_manager, sample_long_order
    ):
        """When RISK_MANAGEMENT_ENABLED is False the whitelist check is skipped."""
        with patch("tradeengine.position_manager.RISK_MANAGEMENT_ENABLED", False):
            result = await position_manager.check_position_limits(sample_long_order)

        assert result is True


# ============================================================================
# Portfolio Value Refresh — #404 regression
# ============================================================================


@pytest.mark.asyncio
async def test_refresh_portfolio_value_available_balance_present(position_manager):
    """Normal path: available_balance in response sets total_portfolio_value."""
    position_manager.exchange.get_account_info = AsyncMock(
        return_value={"available_balance": 3957.93, "total_wallet_balance": 3593.72}
    )
    result = await position_manager._refresh_portfolio_value()
    assert result is True
    assert position_manager.total_portfolio_value == pytest.approx(3957.93)


@pytest.mark.asyncio
async def test_refresh_portfolio_value_fallback_to_wallet_balance(position_manager):
    """Fallback path (#404): available_balance absent, total_wallet_balance used.

    Reproduces the production incident where availableBalance was missing from
    the Binance Futures account response while the account was fully funded but
    all margin committed to open positions, causing total_portfolio_value to
    stay at 0.0 and every order to be rejected with source=balance.
    """
    position_manager.exchange.get_account_info = AsyncMock(
        return_value={"total_wallet_balance": 3593.72, "maker_commission": 2}
    )
    result = await position_manager._refresh_portfolio_value()
    assert result is True
    assert position_manager.total_portfolio_value == pytest.approx(3593.72)


@pytest.mark.asyncio
async def test_refresh_portfolio_value_both_absent_returns_false(position_manager):
    """Error path: neither available_balance nor total_wallet_balance returns False."""
    position_manager.exchange.get_account_info = AsyncMock(
        return_value={"maker_commission": 2, "can_trade": True}
    )
    result = await position_manager._refresh_portfolio_value()
    assert result is False


@pytest.mark.asyncio
async def test_sync_positions_uses_position_id_for_each_journal_record(
    position_manager,
):
    now = datetime.now(UTC)
    position_manager.position_records = {
        "position-a": {
            "position_id": "position-a",
            "symbol": "BTCUSDT",
            "position_side": "LONG",
            "quantity": 0.1,
            "entry_price": 50000.0,
            "entry_time": now,
        },
        "position-b": {
            "position_id": "position-b",
            "symbol": "BTCUSDT",
            "position_side": "LONG",
            "quantity": 0.2,
            "entry_price": 50100.0,
            "entry_time": now,
        },
    }

    with (
        patch(
            "shared.mysql_client.position_client.data_manager_client._client.upsert_one",
            new_callable=AsyncMock,
        ) as mock_upsert,
        patch(
            "tradeengine.position_manager.trading_store.update_daily_pnl",
            new_callable=AsyncMock,
            return_value=PersistResult(ok=True, operation="update_daily_pnl"),
        ),
    ):
        await position_manager._sync_positions_to_data_manager()

    filters = [call.kwargs["filter"] for call in mock_upsert.call_args_list]
    assert filters == [{"position_id": "position-a"}, {"position_id": "position-b"}]


@pytest.mark.asyncio
async def test_exchange_truth_store_replaces_stale_startup_rows(position_manager):
    from tradeengine.exchange_truth_store import ExchangeTruthStore, PositionSnapshot

    store = ExchangeTruthStore()
    store._is_ready = True
    store._positions = {
        ("BTCUSDT", "LONG"): PositionSnapshot(
            symbol="BTCUSDT",
            side="LONG",
            quantity=0.5,
            entry_price=50000.0,
            unrealized_pnl=0.0,
        )
    }
    position_manager.exchange_truth_store = store

    stale_rows = [
        {
            "position_id": f"stale-{index}",
            "symbol": "ETHUSDT",
            "position_side": "LONG",
            "quantity": 1.0,
            "entry_price": 3000.0,
        }
        for index in range(5)
    ]
    with (
        patch(
            "shared.mysql_client.position_client.get_open_positions",
            new_callable=AsyncMock,
            return_value=stale_rows,
        ),
        patch("tradeengine.position_manager.TE_EXCHANGE_TRUTH_STORE_ENABLED", "on"),
    ):
        await position_manager._load_positions_from_data_manager()

    assert list(position_manager.positions) == [("BTCUSDT", "LONG")]
    assert position_manager.positions[("BTCUSDT", "LONG")]["quantity"] == 0.5


@pytest.mark.asyncio
async def test_exchange_truth_store_refresh_failure_rejects_entry(
    position_manager, sample_long_order
):
    with (
        patch("tradeengine.position_manager.TE_EXCHANGE_TRUTH_STORE_ENABLED", "on"),
        patch.object(
            position_manager,
            "_refresh_portfolio_value",
            new_callable=AsyncMock,
            return_value=True,
        ),
        patch.object(
            position_manager,
            "_get_allowed_symbols",
            new_callable=AsyncMock,
            return_value=[],
        ),
    ):
        result = await position_manager.check_position_limits(sample_long_order)

    assert result is False
    assert position_manager.rejection_reason == "refresh_failure"
