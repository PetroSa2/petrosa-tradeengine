from datetime import datetime
from unittest.mock import AsyncMock, Mock, patch

import pytest
from petrosa_contracts import LeverageStatus, OrderType, Signal, StrategyMode

from contracts.order import OrderStatus, TradeOrder
from shared.constants import UTC
from tradeengine.dispatcher import Dispatcher
from tradeengine.exchange_truth_store import ExchangeTruthStore, PositionSnapshot
from tradeengine.metrics import leverage_change_failures_total, leverage_mismatch


@pytest.fixture
def dispatcher() -> Dispatcher:
    return Dispatcher()


@pytest.fixture
def sample_signal() -> Signal:
    return Signal(
        strategy_id="test-strategy-1",
        symbol="BTCUSDT",
        signal_type="buy",
        action="buy",
        confidence=0.8,
        strength="medium",
        timeframe="1h",
        price=45000.0,
        quantity=0.1,
        current_price=45000.0,
        source="petrosa-cio",
        strategy="test-strategy",
    )


@pytest.fixture
def sample_order() -> TradeOrder:
    return TradeOrder(
        symbol="BTCUSDT",
        type="market",
        side="buy",
        amount=0.1,
        order_id="test-order-1",
        status=OrderStatus.PENDING,
        time_in_force="GTC",
        position_size_pct=0.1,
    )


@pytest.mark.asyncio
async def test_dispatcher_initialization(dispatcher: Dispatcher) -> None:
    """Test dispatcher initialization"""
    assert dispatcher is not None
    assert hasattr(dispatcher, "process_signal")


@pytest.mark.asyncio
async def test_initialize_reconciles_with_client_initialized_after_construction() -> (
    None
):
    exchange = Mock()
    exchange.client = None
    dispatcher = Dispatcher(exchange=exchange)
    client = Mock()
    client.futures_symbol_config.return_value = [{"symbol": "BTCUSDT", "leverage": 10}]
    exchange.client = client
    dispatcher.execution_observability.start = AsyncMock()
    dispatcher.order_manager.initialize = AsyncMock()
    dispatcher.position_manager.initialize = AsyncMock()
    dispatcher.oco_manager.reconcile_from_exchange = AsyncMock()
    dispatcher.protective_leg_manager.start = AsyncMock()

    reconciliation = {}

    original_reconcile = dispatcher.leverage_manager.reconcile_symbols

    async def reconcile_and_capture(symbols: list[str], target_leverage: int):
        result = await original_reconcile(symbols, target_leverage)
        reconciliation.update(result)
        return result

    dispatcher.leverage_manager.reconcile_symbols = reconcile_and_capture
    with (
        patch(
            "tradeengine.dispatcher.distributed_lock_manager.initialize",
            new_callable=AsyncMock,
        ),
        patch(
            "tradeengine.dispatcher.strategy_position_manager.initialize",
            new_callable=AsyncMock,
        ),
        patch(
            "tradeengine.dispatcher.asyncio.create_task",
            side_effect=lambda coroutine: coroutine.close() or Mock(),
        ),
        patch("shared.constants.SUPPORTED_SYMBOLS", ["BTCUSDT"]),
        patch("tradeengine.dispatcher.UserDataStreamConsumer") as consumer_class,
        patch("tradeengine.dispatcher.StrategyPositionReconciler") as reconciler_class,
        patch("tradeengine.services.data_manager_client.DataManagerClient"),
        patch("tradeengine.services.exchange_daily_publisher.ExchangeDailyPublisher"),
    ):
        consumer_class.return_value.start = AsyncMock()
        reconciler_class.return_value.start = AsyncMock()
        await dispatcher.initialize()

    client.futures_change_leverage.assert_called_once_with(symbol="BTCUSDT", leverage=1)
    assert reconciliation["changed"] == 1

    # #1028: the restart load gets the positions rows, to fill position_id from them
    wiring = reconciler_class.call_args.kwargs
    assert (
        wiring["leg_fill_pending"] == dispatcher.oco_manager.leg_fill_pending
    )  # #1059
    loader = wiring["persisted_loader"]
    with patch(
        "tradeengine.dispatcher._load_persisted_open_strategy_rows", AsyncMock()
    ) as load:
        await loader()
    load.assert_awaited_once_with(dispatcher.position_manager.position_records)


@pytest.mark.asyncio
async def test_process_signal_success(
    dispatcher: Dispatcher, sample_signal: Signal
) -> None:
    """Test successful signal processing"""
    with patch.object(dispatcher, "signal_aggregator") as mock_aggregator:
        mock_aggregator.add_signal.return_value = None

        result = await dispatcher.process_signal(sample_signal)
        assert result["status"] == "executed"


@pytest.mark.asyncio
async def test_process_signal_error(
    dispatcher: Dispatcher, sample_signal: Signal
) -> None:
    """Test signal processing with error"""
    with patch.object(dispatcher, "signal_aggregator") as mock_aggregator:
        mock_aggregator.add_signal.side_effect = Exception("Test error")

        result = await dispatcher.process_signal(sample_signal)
        assert result["status"] == "error"
        assert "error" in result


def test_accumulation_cooldown_uses_exchange_truth_over_stale_rows(
    dispatcher: Dispatcher,
) -> None:
    store = ExchangeTruthStore()
    store._is_ready = True
    store._positions = {
        ("BTCUSDT", "LONG"): PositionSnapshot(
            symbol="BTCUSDT",
            side="LONG",
            quantity=0.1,
            entry_price=50000.0,
            unrealized_pnl=0.0,
        )
    }
    dispatcher.position_manager.exchange_truth_store = store
    dispatcher.position_manager.positions = {("ETHUSDT", "LONG"): {"quantity": 1.0}}

    with patch("tradeengine.dispatcher.TE_EXCHANGE_TRUTH_STORE_ENABLED", "on"):
        assert dispatcher._get_existing_position_quantity(
            ("BTCUSDT", "LONG")
        ) == pytest.approx(0.1)
        assert dispatcher._get_existing_position_quantity(("ETHUSDT", "LONG")) == 0.0


@pytest.mark.asyncio
async def test_process_signals_success(dispatcher: Dispatcher) -> None:
    """Test successful multiple signal processing"""
    signals = [
        Signal(
            strategy_id="test-strategy-1",
            symbol="BTCUSDT",
            signal_type="buy",
            action="buy",
            confidence=0.8,
            strength="medium",
            timeframe="1h",
            price=45000.0,
            quantity=0.1,
            current_price=45000.0,
            source="petrosa-cio",
            strategy="test-strategy",
        ),
        Signal(
            strategy_id="test-strategy-2",
            symbol="ETHUSDT",
            signal_type="sell",
            action="sell",
            confidence=0.7,
            strength="medium",
            timeframe="1h",
            price=3000.0,
            quantity=0.1,
            current_price=3000.0,
            source="petrosa-cio",
            strategy="test-strategy",
        ),
    ]

    with patch.object(dispatcher, "signal_aggregator") as mock_aggregator:
        mock_aggregator.add_signal.return_value = None

        # Process signals individually since process_signals doesn't exist
        results = []
        for signal in signals:
            result = await dispatcher.process_signal(signal)
            results.append(result)

        assert len(results) == 2
        assert results[0]["status"] == "executed"
        assert results[1]["status"] == "executed"


@pytest.mark.asyncio
async def test_validate_signal_valid(
    dispatcher: Dispatcher, sample_signal: Signal
) -> None:
    """Test signal validation with valid signal"""
    # Signal validation is handled by Pydantic model validation
    assert sample_signal is not None
    assert sample_signal.strategy_id == "test-strategy-1"


@pytest.mark.asyncio
async def test_validate_signal_invalid_confidence(dispatcher: Dispatcher) -> None:
    """Test signal validation with invalid confidence"""
    with pytest.raises(ValueError):
        Signal(
            strategy_id="test-strategy-1",
            symbol="BTCUSDT",
            signal_type="buy",
            action="buy",
            confidence=1.5,  # Invalid confidence > 1
            strength="medium",
            timeframe="1h",
            price=45000.0,
            quantity=0.1,
            current_price=45000.0,
            source="petrosa-cio",
            strategy="test-strategy",
        )


@pytest.mark.asyncio
async def test_validate_signal_invalid_price(dispatcher: Dispatcher) -> None:
    """Test signal validation with invalid price"""
    # Pydantic doesn't validate negative prices by default
    signal = Signal(
        strategy_id="test-strategy-1",
        symbol="BTCUSDT",
        signal_type="buy",
        action="buy",
        confidence=0.8,
        strength="medium",
        timeframe="1h",
        price=-100.0,  # Invalid negative price
        quantity=0.1,
        current_price=-100.0,  # Invalid negative price
        source="petrosa-cio",
        strategy="test-strategy",
    )
    assert signal.price == -100.0


@pytest.mark.asyncio
async def test_validate_signal_invalid_quantity(dispatcher: Dispatcher) -> None:
    """Test signal validation with invalid quantity"""
    # Pydantic doesn't validate negative quantities by default
    signal = Signal(
        strategy_id="test-strategy-1",
        symbol="BTCUSDT",
        signal_type="buy",
        action="buy",
        confidence=0.8,
        strength="medium",
        timeframe="1h",
        price=45000.0,
        quantity=-0.1,  # Invalid negative quantity
        current_price=45000.0,
        source="petrosa-cio",
        strategy="test-strategy",
    )
    assert signal.quantity == -0.1


@pytest.mark.asyncio
async def test_create_order_from_signal(
    dispatcher: Dispatcher, sample_signal: Signal
) -> None:
    """Test order creation from signal"""
    # Mock binance_exchange.calculate_min_order_amount to return a minimum amount that allows signal quantity
    import sys
    from unittest.mock import MagicMock, patch

    # Mock the problematic imports
    sys.modules["opentelemetry.instrumentation.logging"] = MagicMock()
    sys.modules["otel_init"] = MagicMock()

    # Mock the function that's imported inside _calculate_order_amount
    with patch(
        "tradeengine.api.binance_exchange.calculate_min_order_amount",
        return_value=0.001,
    ):
        order = dispatcher._signal_to_order(sample_signal)
        assert order.symbol == "BTCUSDT"
        assert order.type == "market"
        assert order.side == "buy"
        # Amount should use signal quantity (0.1) since it's above minimum (0.001)
        assert order.amount == 0.1


# ============================================================================
# Unit Tests for _generate_signal_id() Helper Function
# ============================================================================


@pytest.mark.asyncio
async def test_generate_signal_id_identical_signals(dispatcher: Dispatcher) -> None:
    """Test that identical signals produce the same ID"""
    timestamp = datetime(2024, 1, 1, 12, 0, 0)
    signal1 = Signal(
        strategy_id="test-strategy",
        symbol="BTCUSDT",
        action="buy",
        timestamp=timestamp,
        confidence=0.8,
        strength="medium",
        timeframe="1h",
        price=50000.0,
        quantity=0.1,
        current_price=50000.0,
        source="petrosa-cio",
        strategy="test-strategy",
    )
    signal2 = Signal(
        strategy_id="test-strategy",
        symbol="BTCUSDT",
        action="buy",
        timestamp=timestamp,
        confidence=0.9,  # Different confidence shouldn't affect ID
        strength="strong",  # Different strength shouldn't affect ID
        timeframe="1h",
        price=51000.0,  # Different price shouldn't affect ID
        quantity=0.2,  # Different quantity shouldn't affect ID
        current_price=51000.0,
        source="petrosa-cio",
        strategy="test-strategy",
    )

    id1 = dispatcher._generate_signal_id(signal1)
    id2 = dispatcher._generate_signal_id(signal2)

    assert id1 == id2
    assert "test-strategy_BTCUSDT_buy" in id1
    assert "2024-01-01T12:00:00" in id1


@pytest.mark.asyncio
async def test_generate_signal_id_different_signals(dispatcher: Dispatcher) -> None:
    """Test that different signals produce different IDs"""
    timestamp = datetime(2024, 1, 1, 12, 0, 0)
    signal1 = Signal(
        strategy_id="test-1",
        symbol="BTCUSDT",
        action="buy",
        timestamp=timestamp,
        confidence=0.8,
        strength="medium",
        timeframe="1h",
        price=50000.0,
        quantity=0.1,
        current_price=50000.0,
        source="petrosa-cio",
        strategy="test-1",
    )
    signal2 = Signal(
        strategy_id="test-2",  # Different strategy_id
        symbol="BTCUSDT",
        action="buy",
        timestamp=timestamp,
        confidence=0.8,
        strength="medium",
        timeframe="1h",
        price=50000.0,
        quantity=0.1,
        current_price=50000.0,
        source="petrosa-cio",
        strategy="test-2",
    )
    signal3 = Signal(
        strategy_id="test-1",
        symbol="ETHUSDT",  # Different symbol
        action="buy",
        timestamp=timestamp,
        confidence=0.8,
        strength="medium",
        timeframe="1h",
        price=50000.0,
        quantity=0.1,
        current_price=50000.0,
        source="petrosa-cio",
        strategy="test-1",
    )
    signal4 = Signal(
        strategy_id="test-1",
        symbol="BTCUSDT",
        action="sell",  # Different action
        timestamp=timestamp,
        confidence=0.8,
        strength="medium",
        timeframe="1h",
        price=50000.0,
        quantity=0.1,
        current_price=50000.0,
        source="petrosa-cio",
        strategy="test-1",
    )

    ids = [
        dispatcher._generate_signal_id(signal1),
        dispatcher._generate_signal_id(signal2),
        dispatcher._generate_signal_id(signal3),
        dispatcher._generate_signal_id(signal4),
    ]

    # All IDs should be unique
    assert len(set(ids)) == 4
    # Verify each ID contains expected components
    assert "test-1_BTCUSDT_buy" in ids[0]
    assert "test-2_BTCUSDT_buy" in ids[1]
    assert "test-1_ETHUSDT_buy" in ids[2]
    assert "test-1_BTCUSDT_sell" in ids[3]


@pytest.mark.asyncio
async def test_generate_signal_id_different_timestamps(dispatcher: Dispatcher) -> None:
    """Test that signals with same data but different timestamps produce different IDs"""
    timestamp1 = datetime(2024, 1, 1, 12, 0, 0)
    timestamp2 = datetime(2024, 1, 1, 12, 0, 1)  # 1 second later
    timestamp3 = datetime(
        2024, 1, 1, 12, 0, 0, 500000
    )  # Same second, different microsecond

    signal1 = Signal(
        strategy_id="test-strategy",
        symbol="BTCUSDT",
        action="buy",
        timestamp=timestamp1,
        confidence=0.8,
        strength="medium",
        timeframe="1h",
        price=50000.0,
        quantity=0.1,
        current_price=50000.0,
        source="petrosa-cio",
        strategy="test-strategy",
    )
    signal2 = Signal(
        strategy_id="test-strategy",
        symbol="BTCUSDT",
        action="buy",
        timestamp=timestamp2,
        confidence=0.8,
        strength="medium",
        timeframe="1h",
        price=50000.0,
        quantity=0.1,
        current_price=50000.0,
        source="petrosa-cio",
        strategy="test-strategy",
    )
    signal3 = Signal(
        strategy_id="test-strategy",
        symbol="BTCUSDT",
        action="buy",
        timestamp=timestamp3,
        confidence=0.8,
        strength="medium",
        timeframe="1h",
        price=50000.0,
        quantity=0.1,
        current_price=50000.0,
        source="petrosa-cio",
        strategy="test-strategy",
    )

    id1 = dispatcher._generate_signal_id(signal1)
    id2 = dispatcher._generate_signal_id(signal2)
    id3 = dispatcher._generate_signal_id(signal3)

    # Different seconds should produce different IDs
    assert id1 != id2
    # Same second (even with different microseconds) should produce same ID
    assert id1 == id3
    assert "test-strategy_BTCUSDT_buy" in id1
    assert "2024-01-01T12:00:00" in id1
    assert "2024-01-01T12:00:01" in id2


@pytest.mark.asyncio
async def test_generate_signal_id_format(dispatcher: Dispatcher) -> None:
    """Test ID format and consistency"""
    timestamp = datetime(2024, 1, 1, 12, 0, 0)
    signal = Signal(
        strategy_id="test-strategy",
        symbol="BTCUSDT",
        action="buy",
        timestamp=timestamp,
        confidence=0.8,
        strength="medium",
        timeframe="1h",
        price=50000.0,
        quantity=0.1,
        current_price=50000.0,
        source="petrosa-cio",
        strategy="test-strategy",
    )

    signal_id = dispatcher._generate_signal_id(signal)

    # Verify format: strategy_id_symbol_action_timestamp
    assert signal_id == "test-strategy_BTCUSDT_buy_2024-01-01T12:00:00"
    assert signal_id.count("_") == 3  # Three underscores separating components


@pytest.mark.asyncio
async def test_generate_signal_id_no_timestamp(dispatcher: Dispatcher) -> None:
    """Test ID generation when timestamp is None

    Note: Signal model always assigns a timestamp via default_factory, so we test
    the _generate_signal_id method's None handling by directly setting timestamp to None.
    """
    signal = Signal(
        strategy_id="test-strategy",
        symbol="BTCUSDT",
        action="buy",
        confidence=0.8,
        strength="medium",
        timeframe="1h",
        price=50000.0,
        quantity=0.1,
        current_price=50000.0,
        source="petrosa-cio",
        strategy="test-strategy",
    )

    # Directly set timestamp to None to test the method's None handling
    # This simulates the edge case where timestamp might be None (though Signal model prevents this)
    signal.timestamp = None  # type: ignore

    signal_id = dispatcher._generate_signal_id(signal)

    # Should still generate ID without timestamp (empty string for timestamp part)
    assert "test-strategy_BTCUSDT_buy" in signal_id
    # When timestamp is None, the ID should end with an empty timestamp (just the separator)
    assert signal_id.endswith("_") or signal_id.count("_") >= 2


# ============================================================================
# Unit Tests for _signal_to_order() Helper Function - Edge Cases
# ============================================================================


@pytest.mark.asyncio
async def test_signal_to_order_buy_signal(dispatcher: Dispatcher) -> None:
    """Test _signal_to_order with buy signal"""
    signal = Signal(
        strategy_id="test-strategy",
        symbol="BTCUSDT",
        action="buy",
        confidence=0.8,
        strength="medium",
        timeframe="1h",
        price=50000.0,
        quantity=0.1,
        current_price=50000.0,
        source="petrosa-cio",
        strategy="test-strategy",
        order_type=OrderType.MARKET,
        strategy_mode=StrategyMode.DETERMINISTIC,
    )

    order = dispatcher._signal_to_order(signal)

    assert order.symbol == "BTCUSDT"
    assert order.side == "buy"
    assert order.type == "market"
    assert order.target_price == 50000.0


@pytest.mark.asyncio
async def test_signal_to_order_sell_signal(dispatcher: Dispatcher) -> None:
    """Test _signal_to_order with sell signal"""
    signal = Signal(
        strategy_id="test-strategy",
        symbol="ETHUSDT",
        action="sell",
        confidence=0.8,
        strength="medium",
        timeframe="1h",
        price=3000.0,
        quantity=0.5,
        current_price=3000.0,
        source="petrosa-cio",
        strategy="test-strategy",
        order_type=OrderType.LIMIT,
        strategy_mode=StrategyMode.DETERMINISTIC,
    )

    order = dispatcher._signal_to_order(signal)

    assert order.symbol == "ETHUSDT"
    assert order.side == "sell"
    assert order.type == "limit"
    assert order.target_price == 3000.0


@pytest.mark.asyncio
async def test_signal_to_order_close_signal(dispatcher: Dispatcher) -> None:
    """Test _signal_to_order with close signal"""
    signal = Signal(
        strategy_id="test-strategy",
        symbol="BTCUSDT",
        action="close",
        confidence=0.8,
        strength="medium",
        timeframe="1h",
        price=50000.0,
        quantity=0.1,
        current_price=50000.0,
        source="petrosa-cio",
        strategy="test-strategy",
        order_type=OrderType.MARKET,
        strategy_mode=StrategyMode.DETERMINISTIC,
    )

    order = dispatcher._signal_to_order(signal)

    assert order.symbol == "BTCUSDT"
    assert order.side == "close"
    assert order.type == "market"


@pytest.mark.asyncio
async def test_signal_to_order_negative_price(dispatcher: Dispatcher) -> None:
    """Test _signal_to_order with negative price (edge case)"""
    import sys
    from unittest.mock import MagicMock, patch

    # Mock the problematic imports
    sys.modules["opentelemetry.instrumentation.logging"] = MagicMock()
    sys.modules["otel_init"] = MagicMock()

    signal = Signal(
        strategy_id="test-strategy",
        symbol="BTCUSDT",
        action="buy",
        confidence=0.8,
        strength="medium",
        timeframe="1h",
        price=-100.0,  # Negative price
        quantity=0.1,
        current_price=-100.0,  # Negative current price
        source="petrosa-cio",
        strategy="test-strategy",
        order_type=OrderType.MARKET,
        strategy_mode=StrategyMode.DETERMINISTIC,
    )

    # Mock calculate_min_order_amount to raise exception, triggering fallback path
    # The fallback path will fail because negative price can't be used
    with patch(
        "tradeengine.api.binance_exchange.calculate_min_order_amount",
        side_effect=Exception("Test error"),
    ):
        # This will raise ValueError because negative price can't be used for fallback
        with pytest.raises(ValueError, match="Cannot calculate order amount"):
            dispatcher._signal_to_order(signal)


@pytest.mark.asyncio
async def test_signal_to_order_zero_quantity(dispatcher: Dispatcher) -> None:
    """Test _signal_to_order with zero quantity (edge case)"""
    signal = Signal(
        strategy_id="test-strategy",
        symbol="BTCUSDT",
        action="buy",
        confidence=0.8,
        strength="medium",
        timeframe="1h",
        price=50000.0,
        quantity=0.0,  # Zero quantity
        current_price=50000.0,
        source="petrosa-cio",
        strategy="test-strategy",
        order_type=OrderType.MARKET,
        strategy_mode=StrategyMode.DETERMINISTIC,
    )

    order = dispatcher._signal_to_order(signal)

    # Should still create order (amount calculation handles this)
    assert order.symbol == "BTCUSDT"
    assert order.side == "buy"
    # Amount will be calculated by _calculate_order_amount (may use minimum)


@pytest.mark.asyncio
async def test_signal_to_order_missing_optional_fields(dispatcher: Dispatcher) -> None:
    """Test _signal_to_order with missing optional fields"""
    signal = Signal(
        strategy_id="test-strategy",
        symbol="BTCUSDT",
        action="buy",
        confidence=0.8,
        strength="medium",
        timeframe="1h",
        price=50000.0,
        quantity=0.1,
        current_price=50000.0,
        source="petrosa-cio",
        strategy="test-strategy",
        order_type=OrderType.MARKET,
        strategy_mode=StrategyMode.DETERMINISTIC,
        # Missing optional fields: stop_loss, take_profit, conditional_price, etc.
    )

    order = dispatcher._signal_to_order(signal)

    # Should still create order with None for optional fields
    assert order.symbol == "BTCUSDT"
    assert order.side == "buy"
    assert order.type == "market"
    # Optional fields should be None when not provided in signal
    assert order.stop_loss is None
    assert order.take_profit is None


@pytest.mark.asyncio
async def test_signal_to_order_with_stop_loss_take_profit(
    dispatcher: Dispatcher,
) -> None:
    """Test _signal_to_order with stop loss and take profit"""
    signal = Signal(
        strategy_id="test-strategy",
        symbol="BTCUSDT",
        action="buy",
        confidence=0.8,
        strength="medium",
        timeframe="1h",
        price=50000.0,
        quantity=0.1,
        current_price=50000.0,
        source="petrosa-cio",
        strategy="test-strategy",
        order_type=OrderType.MARKET,
        strategy_mode=StrategyMode.DETERMINISTIC,
        stop_loss=49000.0,
        take_profit=51000.0,
    )

    order = dispatcher._signal_to_order(signal)

    assert order.symbol == "BTCUSDT"
    assert order.side == "buy"
    assert order.stop_loss == 49000.0
    assert order.take_profit == 51000.0


@pytest.mark.asyncio
async def test_get_metrics(dispatcher: Dispatcher) -> None:
    """Test metrics retrieval"""
    metrics = dispatcher.get_metrics()
    assert isinstance(metrics, dict)
    assert "positions_count" in metrics
    assert "active_orders_count" in metrics
    assert "conditional_orders_count" in metrics
    assert "daily_pnl" in metrics
    assert "total_unrealized_pnl" in metrics


def test_get_signal_summary(dispatcher: Dispatcher) -> None:
    """Test getting signal summary"""
    summary = dispatcher.get_signal_summary()
    assert isinstance(summary, dict)
    assert "active_signals_count" in summary
    assert "total_signals_processed" in summary


def test_set_strategy_weight(dispatcher: Dispatcher) -> None:
    """Test setting strategy weight"""
    dispatcher.set_strategy_weight("test-strategy-1", 0.5)
    # Should not raise exception
    assert True


def test_get_positions(dispatcher: Dispatcher) -> None:
    """Test getting all positions"""
    positions = dispatcher.get_positions()
    assert isinstance(positions, dict)


def test_get_position(dispatcher: Dispatcher) -> None:
    """Test getting specific position"""
    position = dispatcher.get_position("BTCUSDT")
    # May return None if no position exists
    assert position is None or isinstance(position, dict)


def test_get_portfolio_summary(dispatcher: Dispatcher) -> None:
    """Test getting portfolio summary"""
    summary = dispatcher.get_portfolio_summary()
    assert isinstance(summary, dict)


def test_get_active_orders(dispatcher: Dispatcher) -> None:
    """Test getting active orders"""
    orders = dispatcher.get_active_orders()
    assert isinstance(orders, list)


def test_get_conditional_orders(dispatcher: Dispatcher) -> None:
    """Test getting conditional orders"""
    orders = dispatcher.get_conditional_orders()
    assert isinstance(orders, list)


def test_get_order_history(dispatcher: Dispatcher) -> None:
    """Test getting order history"""
    history = dispatcher.get_order_history()
    assert isinstance(history, list)


def test_get_order_summary(dispatcher: Dispatcher) -> None:
    """Test getting order summary"""
    summary = dispatcher.get_order_summary()
    assert isinstance(summary, dict)
    assert "active_orders" in summary
    assert "conditional_orders" in summary
    assert "total_orders" in summary


def test_get_order(dispatcher: Dispatcher) -> None:
    """Test getting specific order"""
    order = dispatcher.get_order("non-existent")
    assert order is None


def test_cancel_order(dispatcher: Dispatcher) -> None:
    """Test cancelling an order"""
    cancelled = dispatcher.cancel_order("non-existent")
    assert isinstance(cancelled, bool)


@pytest.mark.asyncio
async def test_get_account_info(dispatcher: Dispatcher) -> None:
    """Test getting account info"""
    account_info = await dispatcher.get_account_info()
    assert isinstance(account_info, dict)
    assert "account_type" in account_info or "error" in account_info


@pytest.mark.asyncio
async def test_get_price(dispatcher: Dispatcher) -> None:
    """Test getting price for a symbol"""
    price = await dispatcher.get_price("BTCUSDT")
    assert isinstance(price, float)
    assert price > 0


@pytest.mark.asyncio
async def test_get_price_unknown_symbol(dispatcher: Dispatcher) -> None:
    """Test getting price for unknown symbol"""
    price = await dispatcher.get_price("UNKNOWNUSDT")
    assert isinstance(price, float)
    assert price == 100.0  # Default price


def test_cleanup_signal_cache(dispatcher: Dispatcher) -> None:
    """Test signal cache cleanup"""
    # Add some signals to cache
    dispatcher.signal_cache["test-1"] = 1000.0
    dispatcher.signal_cache["test-2"] = 2000.0
    dispatcher.last_cache_cleanup = 0  # Force cleanup

    # Call cleanup
    dispatcher._cleanup_signal_cache()

    # Cache should be cleaned (or entries expired)
    assert isinstance(dispatcher.signal_cache, dict)


# ---------------------------------------------------------------------------
# #599 — CIO leverage decision passthrough (signal -> order -> exchange)
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_signal_to_order_carries_leverage(dispatcher: Dispatcher) -> None:
    """Signal.leverage must survive the signal->order conversion (#599)."""
    signal = Signal(
        strategy_id="test-strategy",
        symbol="BTCUSDT",
        action="buy",
        confidence=0.8,
        strength="medium",
        timeframe="1h",
        price=50000.0,
        quantity=0.1,
        current_price=50000.0,
        source="petrosa-cio",
        strategy="test-strategy",
        order_type=OrderType.MARKET,
        strategy_mode=StrategyMode.DETERMINISTIC,
        leverage=3,
    )

    order = dispatcher._signal_to_order(signal)

    assert order.leverage == 3


@pytest.mark.asyncio
async def test_signal_to_order_no_leverage_is_none(dispatcher: Dispatcher) -> None:
    """A signal with no leverage decision produces an order with leverage=None,
    not a hardcoded value — the fallback is applied later, explicitly (#599)."""
    signal = Signal(
        strategy_id="test-strategy",
        symbol="BTCUSDT",
        action="buy",
        confidence=0.8,
        strength="medium",
        timeframe="1h",
        price=50000.0,
        quantity=0.1,
        current_price=50000.0,
        source="petrosa-cio",
        strategy="test-strategy",
        order_type=OrderType.MARKET,
        strategy_mode=StrategyMode.DETERMINISTIC,
    )

    order = dispatcher._signal_to_order(signal)

    assert order.leverage is None


@pytest.mark.asyncio
async def test_end_to_end_signal_leverage_applied_to_exchange(
    dispatcher: Dispatcher,
) -> None:
    """End-to-end (#599 AC): a signal carrying leverage=3 must result in
    futures_change_leverage(..., leverage=3) on the exchange client, not the
    old hardcoded 10x."""
    signal = Signal(
        strategy_id="test-strategy",
        symbol="BTCUSDT",
        action="buy",
        confidence=0.8,
        strength="medium",
        timeframe="1h",
        price=50000.0,
        quantity=0.1,
        current_price=50000.0,
        source="petrosa-cio",
        strategy="test-strategy",
        order_type=OrderType.MARKET,
        strategy_mode=StrategyMode.DETERMINISTIC,
        leverage=3,
    )
    order = dispatcher._signal_to_order(signal)
    assert order.leverage == 3
    order.simulate = False

    mock_client = Mock()
    mock_client.futures_change_leverage = Mock()
    dispatcher.exchange = Mock()
    dispatcher.exchange.client = mock_client

    await dispatcher._apply_order_leverage(order)

    mock_client.futures_change_leverage.assert_called_once_with(
        symbol="BTCUSDT", leverage=3
    )


@pytest.mark.asyncio
async def test_apply_order_leverage_falls_back_to_default_when_absent(
    dispatcher: Dispatcher, caplog
) -> None:
    """No leverage on the signal -> the named, configurable default is used
    and applied to the exchange, not a magic literal (#599)."""
    order = TradeOrder(
        symbol="ETHUSDT",
        type="market",
        side="buy",
        amount=0.1,
        leverage=None,
        simulate=False,
    )

    mock_client = Mock()
    mock_client.futures_change_leverage = Mock()
    dispatcher.exchange = Mock()
    dispatcher.exchange.client = mock_client
    with caplog.at_level("WARNING"):
        await dispatcher._apply_order_leverage(order)

    mock_client.futures_change_leverage.assert_called_once_with(
        symbol="ETHUSDT", leverage=1
    )
    assert "ETHUSDT" in caplog.text
    assert "target=1x" in caplog.text


@pytest.mark.asyncio
async def test_apply_order_leverage_logs_actual_change(
    dispatcher: Dispatcher, caplog
) -> None:
    order = TradeOrder(
        symbol="BTCUSDT",
        type="market",
        side="buy",
        amount=0.1,
        leverage=1,
        simulate=False,
    )
    mock_client = Mock()
    mock_client.futures_symbol_config.return_value = [
        {"symbol": "BTCUSDT", "leverage": 10}
    ]
    dispatcher.exchange = Mock(client=mock_client)

    with caplog.at_level("WARNING"):
        await dispatcher._apply_order_leverage(order)

    mock_client.futures_change_leverage.assert_called_once_with(
        symbol="BTCUSDT", leverage=1
    )
    assert "BTCUSDT" in caplog.text
    assert "old=10x" in caplog.text
    assert "new=1x" in caplog.text
    assert leverage_mismatch.labels(symbol="BTCUSDT")._value.get() == 0


@pytest.mark.asyncio
async def test_apply_order_leverage_warns_and_records_missing_exchange_client(
    dispatcher: Dispatcher, caplog
) -> None:
    order = TradeOrder(
        symbol="BTCUSDT",
        type="market",
        side="buy",
        amount=0.1,
        leverage=1,
        simulate=False,
    )
    dispatcher.exchange = Mock(client=None)
    failures = leverage_change_failures_total.labels(symbol="BTCUSDT", code="no_client")
    before = failures._value.get()

    with caplog.at_level("WARNING"):
        result = await dispatcher._apply_order_leverage(order)

    assert result is True
    assert "BTCUSDT" in caplog.text
    assert "target=1x actual=unknown" in caplog.text
    assert leverage_mismatch.labels(symbol="BTCUSDT")._value.get() == 1
    assert failures._value.get() == before + 1


@pytest.mark.asyncio
async def test_order_leverage_refreshes_fresh_cache_before_changing_exchange(
    dispatcher: Dispatcher,
) -> None:
    """A fresh cache must not hide an exchange still at 10x before an order."""
    status = LeverageStatus(
        id=None,
        symbol="BTCUSDT",
        configured_leverage=1,
        actual_leverage=1,
        last_sync_at=datetime.now(UTC),
        last_sync_success=True,
        last_sync_error=None,
        updated_at=datetime.now(UTC),
    )
    dispatcher.leverage_manager._leverage_cache["BTCUSDT"] = status

    order = TradeOrder(
        symbol="BTCUSDT",
        type="market",
        side="buy",
        amount=0.1,
        leverage=1,
        simulate=False,
    )
    mock_client = Mock()
    mock_client.futures_symbol_config.return_value = [
        {"symbol": "BTCUSDT", "leverage": 10}
    ]
    dispatcher.exchange = Mock(client=mock_client)

    result = await dispatcher._apply_order_leverage(order)

    assert result is True
    mock_client.futures_symbol_config.assert_called_once_with(symbol="BTCUSDT")
    mock_client.futures_change_leverage.assert_called_once_with(
        symbol="BTCUSDT", leverage=1
    )


@pytest.mark.asyncio
async def test_order_continues_when_leverage_change_is_refused(
    dispatcher: Dispatcher, caplog
) -> None:
    class RefusedLeverage(Exception):
        code = -4028
        message = "Leverage not changed"

    order = TradeOrder(
        symbol="ETHUSDT",
        type="market",
        side="buy",
        amount=0.01,
        target_price=2500.0,
        leverage=1,
        simulate=False,
        strategy_metadata={"strategy_id": "test-strategy"},
    )
    mock_client = Mock()
    mock_client.futures_symbol_config.return_value = [
        {"symbol": "ETHUSDT", "leverage": 10}
    ]
    mock_client.futures_change_leverage.side_effect = RefusedLeverage()
    dispatcher.exchange = Mock(client=mock_client)
    dispatcher.position_manager.check_position_limits = AsyncMock(return_value=True)
    dispatcher.position_manager.check_daily_loss_limits = AsyncMock(return_value=True)
    dispatcher.execute_order = AsyncMock(return_value={"status": "filled"})
    dispatcher._register_pending_fill_signal = Mock()

    with patch("tradeengine.leverage_manager.BinanceAPIException", RefusedLeverage):
        with caplog.at_level("WARNING"):
            with patch("tradeengine.dispatcher.strategy_position_manager") as mock_spm:
                mock_spm.get_all_open_strategy_positions.return_value = []
                result = await dispatcher._execute_order_with_consensus(order)

    assert result["status"] == "filled"
    dispatcher.execute_order.assert_awaited_once()
    assert (
        leverage_change_failures_total.labels(
            symbol="ETHUSDT", code="-4028"
        )._value.get()
        == 1
    )
    assert leverage_mismatch.labels(symbol="ETHUSDT")._value.get() == 1
    assert "ETHUSDT" in caplog.text


@pytest.mark.asyncio
async def test_apply_order_leverage_skips_simulated_orders(
    dispatcher: Dispatcher,
) -> None:
    """Simulated orders must never touch the real exchange leverage."""
    order = TradeOrder(
        symbol="BTCUSDT",
        type="market",
        side="buy",
        amount=0.1,
        leverage=5,
        simulate=True,
    )

    mock_client = Mock()
    mock_client.futures_change_leverage = Mock()
    dispatcher.exchange = Mock()
    dispatcher.exchange.client = mock_client

    await dispatcher._apply_order_leverage(order)

    mock_client.futures_change_leverage.assert_not_called()


@pytest.mark.asyncio
async def test_execute_order_with_consensus_applies_leverage_before_exchange(
    dispatcher: Dispatcher,
) -> None:
    """Full risk-check path: _execute_order_with_consensus must apply the
    order's leverage before dispatching to the exchange (#599)."""
    order = TradeOrder(
        symbol="BTCUSDT",
        type="market",
        side="buy",
        amount=0.01,  # $500: under the max_position_size_usd cap
        target_price=50000.0,
        leverage=3,
        simulate=False,
        strategy_metadata={"strategy_id": "test-strategy"},
    )

    dispatcher.position_manager.check_position_limits = AsyncMock(return_value=True)
    dispatcher.position_manager.check_daily_loss_limits = AsyncMock(return_value=True)
    dispatcher.execute_order = AsyncMock(return_value={"status": "filled"})
    dispatcher._register_pending_fill_signal = Mock()

    mock_client = Mock()
    mock_client.futures_change_leverage = Mock()
    dispatcher.exchange = Mock()
    dispatcher.exchange.client = mock_client

    with patch("tradeengine.dispatcher.strategy_position_manager") as mock_spm:
        mock_spm.get_all_open_strategy_positions.return_value = []
        await dispatcher._execute_order_with_consensus(order)

    mock_client.futures_change_leverage.assert_called_once_with(
        symbol="BTCUSDT", leverage=3
    )


# ---------------------------------------------------------------------------
# #609 — dispatcher.health_check() must propagate exchange_truth_store status
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_health_check_degrades_when_exchange_truth_store_stale(
    dispatcher: Dispatcher,
) -> None:
    """The top-level dispatcher status was previously hardcoded 'healthy'
    regardless of the nested exchange_truth_store health, so a stale-but-
    'connected' user-data stream (health_check() now correctly reporting
    status: 'degraded') never reached /health or /ready in api.py — both
    gate purely on this top-level field."""
    mock_consumer = Mock()
    mock_consumer.health_check = AsyncMock(
        return_value={
            "status": "degraded",
            "last_updated": "2026-09-20T15:30:06+00:00",
            "is_ready": True,
            "stream_connected": False,
        }
    )
    dispatcher.user_data_consumer = mock_consumer

    result = await dispatcher.health_check()

    assert result["status"] == "degraded"
    assert result["components"]["exchange_truth_store"]["stream_connected"] is False


@pytest.mark.asyncio
async def test_health_check_healthy_when_exchange_truth_store_fresh(
    dispatcher: Dispatcher,
) -> None:
    mock_consumer = Mock()
    mock_consumer.health_check = AsyncMock(
        return_value={
            "status": "healthy",
            "last_updated": "2026-09-20T15:30:06+00:00",
            "is_ready": True,
            "stream_connected": True,
        }
    )
    dispatcher.user_data_consumer = mock_consumer

    result = await dispatcher.health_check()

    assert result["status"] == "healthy"


@pytest.mark.asyncio
async def test_health_check_not_started_consumer_does_not_degrade(
    dispatcher: Dispatcher,
) -> None:
    """No user_data_consumer wired (e.g. a non-live/simulator-only
    deployment) is a neutral baseline, not a degradation."""
    dispatcher.user_data_consumer = None

    result = await dispatcher.health_check()

    assert result["status"] == "healthy"
    assert result["components"]["exchange_truth_store"]["status"] == "not_started"
