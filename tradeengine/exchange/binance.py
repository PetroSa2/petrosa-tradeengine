"""
Binance Futures Exchange Client - Petrosa Trading Engine

This module provides a comprehensive interface to Binance Futures API for executing
all types of trading orders including market, limit, stop, and take-profit orders.
"""

import asyncio
import functools
import logging
import math
import os
import time
from decimal import ROUND_CEILING, ROUND_DOWN, ROUND_FLOOR, Decimal, InvalidOperation
from typing import Any, cast

from binance.enums import (
    FUTURE_ORDER_TYPE_LIMIT,
    FUTURE_ORDER_TYPE_MARKET,
    FUTURE_ORDER_TYPE_STOP,
    FUTURE_ORDER_TYPE_STOP_MARKET,
    FUTURE_ORDER_TYPE_TAKE_PROFIT,
    FUTURE_ORDER_TYPE_TAKE_PROFIT_MARKET,
    SIDE_BUY,
    SIDE_SELL,
    TIME_IN_FORCE_GTC,
)
from binance.exceptions import BinanceAPIException

from contracts.order import TradeOrder
from shared.constants import MAX_RETRY_ATTEMPTS, RETRY_BACKOFF_MULTIPLIER, RETRY_DELAY
from tradeengine.exchange.binance_client import BinanceRestClient as Client
from tradeengine.metrics import open_orders_bad_reply_total
from tradeengine.minimum_order import FALLBACK_MARGIN, minimum_quantity
from tradeengine.protective_leg_mode import CLOSE_POSITION, protective_leg_mode
from tradeengine.services.rate_monitor import RateLimitMonitor

logger = logging.getLogger(__name__)

# #831/#833: Binance USD-M userTrades/allOrders API limits, from the exchange's documentation
# (not tunables): one query spans at most 7 days and returns at most 1000 rows,
# and trade history is kept for 6 months.
_USER_TRADES_WINDOW_MS = 7 * 24 * 60 * 60 * 1000
_USER_TRADES_PAGE_LIMIT = 1000
_USER_TRADES_RETENTION_MS = 180 * 24 * 60 * 60 * 1000

# #543: Binance rejects closePosition=true conditional (STOP_MARKET /
# TAKE_PROFIT_MARKET / STOP / TAKE_PROFIT) orders whose TIF resolves to the
# bare "GTE" server default with APIError -4509 ("TIF GTE can only be used with
# open positions"). The valid value for close-all protective legs is GTE_GTC,
# which also makes Binance auto-cancel the sibling leg when the position closes
# (preventing the -4130 duplicate-closePosition storm). python-binance's enums
# do not expose this value, so it is defined here.
TIME_IN_FORCE_GTE_GTC = "GTE_GTC"


_BAD_REPLY_SEEN: set[tuple[str, str]] = set()


def _checked_order_list(reply: Any, endpoint: str) -> list[dict[str, Any]]:
    """Return an open-orders reply only if it is a list of objects.

    An empty list is the only "nothing open" answer. Anything else (an error
    object, a string, None, an empty object) is UNKNOWN and raises, so callers
    keep their state and retry instead of treating it as "no orders". The same
    holds for an error object inside the list: an item with a ``code`` and
    neither ``orderId`` nor ``algoId`` is not an order (#965).
    """
    error_item: dict[str, Any] | None = None
    if isinstance(reply, list) and all(isinstance(o, dict) for o in reply):
        error_item = next(
            (
                o
                for o in reply
                if "code" in o and "orderId" not in o and "algoId" not in o
            ),
            None,
        )
        if error_item is None:
            return reply
    open_orders_bad_reply_total.labels(endpoint=endpoint).inc()
    kind = type(reply).__name__ if error_item is None else "list with error item"
    source = reply if error_item is None else error_item
    code = msg = None
    if isinstance(source, dict):
        code = source.get("code")
        msg = str(source.get("msg"))[:200] if source.get("msg") is not None else None
    detail = f"{endpoint}: unexpected reply type {kind} (code={code}, msg={msg})"
    log = logger.debug if (endpoint, kind) in _BAD_REPLY_SEEN else logger.warning
    _BAD_REPLY_SEEN.add((endpoint, kind))
    log(detail)
    raise ValueError(detail)


class BinanceFuturesExchange:
    """Binance Futures exchange client for executing trades"""

    _PING_TTL: float = 30.0  # consider healthy if pinged within this window

    def __init__(self) -> None:
        self.client: Client | None = None
        self.exchange_info: dict[str, Any] = {}
        self.symbol_info: dict[str, Any] = {}
        self.initialized = False
        self.rate_monitor: RateLimitMonitor | None = None
        self._last_ping_ok: bool = True
        self._last_ping_time: float = 0.0
        self._ping_task: asyncio.Task | None = None  # type: ignore[type-arg]

    async def initialize(self) -> None:
        """Initialize Binance Futures exchange connection"""
        try:
            # Import constants here to avoid circular imports
            from shared.constants import (
                BINANCE_API_KEY,
                BINANCE_API_SECRET,
                BINANCE_FUTURES_BASE_URL,
                BINANCE_TESTNET,
            )

            # Debug logging
            logger.info(
                f"Binance Futures initialization - API_KEY present: {bool(BINANCE_API_KEY)}"
            )
            logger.info(
                f"Binance Futures initialization - API_SECRET present: "
                f"{bool(BINANCE_API_SECRET)}"
            )
            logger.info(f"Binance Futures initialization - TESTNET: {BINANCE_TESTNET}")

            # Create Binance Futures client
            if BINANCE_API_KEY and BINANCE_API_SECRET:
                logger.info("Creating Binance Futures UMFutures client...")
                self.client = Client(
                    api_key=BINANCE_API_KEY,
                    api_secret=BINANCE_API_SECRET,
                    testnet=BINANCE_TESTNET,
                )

                # Explicitly override Futures URL using BINANCE_FUTURES_BASE_URL
                # This fixes the issue where testnet=True only affects Spot API in some versions
                if BINANCE_FUTURES_BASE_URL:
                    # python-binance uses FUTURES_URL for futures endpoints
                    # Ensure we have the correct suffix (/fapi) if not already present
                    fapi_url = (
                        BINANCE_FUTURES_BASE_URL
                        if BINANCE_FUTURES_BASE_URL.endswith("/fapi")
                        else f"{BINANCE_FUTURES_BASE_URL}/fapi"
                    )
                    logger.info(f"Overriding Binance Futures URL to: {fapi_url}")
                    self.client.FUTURES_URL = fapi_url

                # Use getattr to prevent AttributeError in tests with mock clients
                effective_url = getattr(self.client, "FUTURES_URL", "unknown")
                logger.info(
                    f"Binance Futures client created (testnet: {BINANCE_TESTNET}, url: {effective_url})"
                )

                # Test connection
                logger.info("Testing Binance Futures connection...")
                # #564: offload sync REST call to a thread so a slow/retrying
                # ping during startup cannot itself contribute to the
                # event-loop starvation this init sequence is meant to avoid.
                await asyncio.to_thread(self.client.futures_ping)
                logger.info("Binance Futures connection test successful")

                # Load exchange info
                logger.info("Loading futures exchange info...")
                await self._load_exchange_info()

                # Initialize and start rate limit monitor if enabled
                from shared.constants import NATS_ENABLED, NATS_URL

                if NATS_ENABLED:
                    logger.info(f"Starting RateLimitMonitor (NATS: {NATS_URL})...")
                    self.rate_monitor = RateLimitMonitor(nats_url=NATS_URL)
                    await self.rate_monitor.start()
                else:
                    logger.info("RateLimitMonitor disabled (NATS_ENABLED=false)")

                self.initialized = True
                logger.info("Binance Futures exchange initialized successfully")
            else:
                logger.warning(
                    "Binance API credentials not provided, client not initialized"
                )
                self.client = None
                self.initialized = False
        except Exception as e:
            logger.error(f"Binance Futures initialization error: {e}")
            self.client = None
            self.initialized = False
            raise

    async def start_ping_loop(self) -> None:
        """Start background ping loop to keep health sentinel fresh.

        Cancels any previously running ping loop before starting a new one
        to prevent orphaned tasks on re-initialization.
        """
        await self.stop_ping_loop()
        self._ping_task = asyncio.create_task(self._ping_loop())

    async def stop_ping_loop(self) -> None:
        """Cancel the background ping loop and wait for it to finish."""
        if self._ping_task and not self._ping_task.done():
            self._ping_task.cancel()
            try:
                await self._ping_task
            except asyncio.CancelledError:
                pass
        self._ping_task = None

    async def _ping_loop(self) -> None:
        """Background coroutine that pings Binance every 20s via executor (non-blocking).

        Note: asyncio.wait_for timeout bounds the await but does not interrupt the
        underlying executor thread. If futures_ping hangs beyond 5s the thread will
        continue running until the OS-level socket times out. This is acceptable
        because the sentinel is still updated and the event loop is never blocked.
        """
        while True:
            try:
                if self.client is not None:
                    loop = asyncio.get_event_loop()
                    await asyncio.wait_for(
                        loop.run_in_executor(None, self.client.futures_ping),
                        timeout=5.0,
                    )
                    self._last_ping_ok = True
                    logger.debug("Binance ping OK")
                else:
                    self._last_ping_ok = False
            except Exception:
                self._last_ping_ok = False
                logger.exception("Binance ping FAIL")
            self._last_ping_time = time.monotonic()
            await asyncio.sleep(20)

    async def health_check(self) -> dict[str, Any]:
        """Check Binance Futures exchange health using cached ping sentinel (non-blocking)."""
        if self.client is None:
            return {
                "status": "degraded",
                "type": "binance_futures",
                "error": "Client not initialized",
            }
        age = time.monotonic() - self._last_ping_time
        if age < self._PING_TTL:
            status = "healthy" if self._last_ping_ok else "unhealthy"
            return {"status": status, "type": "binance_futures", "cached": True}
        # Sentinel expired — report degraded (background loop may not have started yet)
        return {
            "status": "degraded",
            "type": "binance_futures",
            "error": f"ping sentinel expired ({age:.0f}s ago)",
        }

    async def _load_exchange_info(self) -> None:
        """Load futures exchange information and symbol details"""
        try:
            # Get futures exchange information
            if self.client is None:
                raise RuntimeError("Binance Futures client not initialized")
            # #564: offload sync REST call to a thread — see get_position_info
            # for rationale.
            self.exchange_info = await asyncio.to_thread(
                self.client.futures_exchange_info
            )

            # Create symbol info lookup
            for symbol_data in self.exchange_info["symbols"]:
                symbol = symbol_data["symbol"]
                self.symbol_info[symbol] = {
                    "baseAsset": symbol_data["baseAsset"],
                    "quoteAsset": symbol_data["quoteAsset"],
                    "status": symbol_data["status"],
                    "filters": symbol_data["filters"],
                }

            logger.info(
                f"Loaded futures exchange info for {len(self.symbol_info)} symbols"
            )

        except Exception as e:
            logger.error(f"Failed to load futures exchange info: {e}")
            raise

    async def execute(self, order: TradeOrder) -> dict[str, Any]:
        """Execute a trade order on Binance Futures"""
        if not self.initialized:
            await self.initialize()

        try:
            logger.info(
                f"Executing {order.type} {order.side} order for "
                f"{order.amount} {order.symbol} "
                f"(reduce_only={order.reduce_only})"
            )

            # Validate order
            await self._validate_order(order)

            # Execute based on order type
            if order.type == "market":
                result = await self._execute_market_order(order)
            elif order.type == "limit":
                result = await self._execute_limit_order(order)
            elif order.type == "stop":
                result = await self._execute_stop_order(order)
            elif order.type == "stop_limit":
                result = await self._execute_stop_limit_order(order)
            elif order.type == "take_profit":
                result = await self._execute_take_profit_order(order)
            elif order.type == "take_profit_limit":
                result = await self._execute_take_profit_limit_order(order)
            else:
                raise ValueError(f"Unsupported order type: {order.type}")

            # #529: backfill exchange-sourced fill audit (fee/fee_asset/pnl) for
            # FILLED Futures orders whose create_order response omits fills[].
            from shared.config import settings

            if settings.te_fill_audit_enrichment_enabled:
                await self._enrich_fill_audit(result, order)

            # Format and return result
            return self._format_execution_result(result, order)

        except BinanceAPIException as e:
            logger.error(f"Binance Futures API error: {e}")
            return self._format_error_result(str(e), order)
        except Exception as e:
            logger.error(f"Order execution error: {e}")
            return self._format_error_result(str(e), order)

    async def _get_current_price(self, symbol: str) -> float:
        """Get current market price for a symbol"""
        if self.client is None:
            raise RuntimeError("Binance Futures client not initialized")
        # #564: offload sync REST call to a thread — see get_position_info
        # for rationale. Called on every order's notional validation, so a
        # slow round-trip here can stack up during a remediation cycle.
        ticker = await asyncio.to_thread(
            self.client.futures_symbol_ticker, symbol=symbol
        )
        return float(ticker["price"])

    async def _validate_notional(self, order: TradeOrder, price: float) -> None:
        """Validate order meets minimum notional value requirement"""
        # Reduce-only orders are exempt from MIN_NOTIONAL
        if order.reduce_only:
            logger.debug(
                f"Skipping notional validation for reduce_only order: {order.symbol}"
            )
            return

        # Get minimum notional for symbol
        min_info = self.get_min_order_amount(order.symbol)
        min_notional = float(min_info["min_notional"])

        # Calculate order notional value
        notional_value = price * order.amount

        # Calculate minimum quantity needed
        min_qty_needed = min_notional / price

        # Log detailed validation info
        logger.info(
            f"Notional validation for {order.symbol}: "
            f"Order=${notional_value:.2f} (qty={order.amount:.6f} × ${price:.2f}), "
            f"Required=${min_notional:.2f} (min_qty={min_qty_needed:.6f})"
        )

        # Validate
        if notional_value < min_notional:
            raise ValueError(
                f"Order notional ${notional_value:.2f} is below minimum ${min_notional:.2f} "
                f"for {order.symbol}. Need quantity >= {min_qty_needed:.6f} at ${price:.2f}. "
                f"Current quantity: {order.amount:.6f}. Use reduce_only flag if closing position."
            )

        logger.info(f"✓ Notional validation passed for {order.symbol}")

    async def _validate_order(self, order: TradeOrder) -> None:
        """Validate order parameters"""
        # Validate symbol parameter exists and is a string
        if (
            not order.symbol
            or not isinstance(order.symbol, str)
            or len(order.symbol.strip()) == 0
        ):
            raise ValueError(
                "Symbol parameter is required and must be a non-empty string"
            )

        # Check if symbol is supported
        if order.symbol not in self.symbol_info:
            raise ValueError(f"Symbol {order.symbol} not supported")

        symbol_data = self.symbol_info[order.symbol]
        if symbol_data["status"] != "TRADING":
            raise ValueError(f"Symbol {order.symbol} is not trading")

        # Validate order type
        if order.type not in [
            "market",
            "limit",
            "stop",
            "stop_limit",
            "take_profit",
            "take_profit_limit",
        ]:
            raise ValueError(f"Invalid order type: {order.type}")

        # Validate side
        if order.side not in ["buy", "sell"]:
            raise ValueError(f"Invalid order side: {order.side}")

        # Validate amount
        if order.amount <= 0:
            raise ValueError("Order amount must be positive")

        # Validate price for limit orders
        if order.type in ["limit", "stop_limit", "take_profit_limit"]:
            if order.target_price is None:
                raise ValueError("Target price required for limit orders")

        # Validate stop price for stop orders
        if order.type in ["stop", "stop_limit"]:
            if order.stop_loss is None:
                raise ValueError("Stop loss price required for stop orders")

        # Validate minimum notional value
        # For limit orders, use target_price
        if order.type in ["limit", "stop_limit", "take_profit_limit"]:
            if order.target_price is None:
                raise ValueError("Target price required for limit orders")
            await self._validate_notional(order, order.target_price)
        # For market orders, fetch current price
        elif order.type in ["market", "stop", "take_profit"]:
            current_price = await self._get_current_price(order.symbol)
            await self._validate_notional(order, current_price)

    async def _execute_market_order(self, order: TradeOrder) -> dict[str, Any]:
        """Execute a market order"""
        if self.client is None:
            raise RuntimeError("Binance Futures client not initialized")

        params: dict[str, Any] = {
            "symbol": order.symbol,
            "side": SIDE_BUY if order.side == "buy" else SIDE_SELL,
            "type": FUTURE_ORDER_TYPE_MARKET,
            "quantity": self._format_quantity(order.symbol, order.amount),
        }
        if order.client_order_id:
            params["newClientOrderId"] = order.client_order_id
        if order.reduce_only:
            # tradeengine#915: the rollback decides from the fill of a closing order, so ask for it; the default
            # futures reply (ACK) carries no executedQty or avgPrice.
            params["newOrderRespType"] = "RESULT"

        # Add positionSide for hedge mode
        if order.position_side:
            params["positionSide"] = order.position_side
            # In hedge mode, Binance automatically handles reduceOnly
            # Do NOT manually set reduceOnly when positionSide is specified
        else:
            # Only include reduceOnly when True and NOT in hedge mode
            if order.reduce_only:
                params["reduceOnly"] = True

        # Note: quote_quantity is not supported in the current TradeOrder model
        # This feature can be added if needed in the future

        result = await self._execute_with_retry(
            self.client.futures_create_order, **params
        )
        if not isinstance(result, dict):
            raise RuntimeError(
                "Binance Futures API did not return a dict for market order"
            )
        return result

    async def _execute_limit_order(self, order: TradeOrder) -> dict[str, Any]:
        """Execute a limit order"""
        if self.client is None:
            raise RuntimeError("Binance Futures client not initialized")

        if order.target_price is None:
            raise ValueError("Target price required for limit orders")

        # Validate price against PERCENT_PRICE filter
        is_valid, error_msg = await self.validate_price_within_percent_filter(
            order.symbol, order.target_price, "LIMIT"
        )
        if not is_valid:
            raise ValueError(error_msg)

        params: dict[str, Any] = {
            "symbol": order.symbol,
            "side": SIDE_BUY if order.side == "buy" else SIDE_SELL,
            "type": FUTURE_ORDER_TYPE_LIMIT,
            "timeInForce": order.time_in_force or TIME_IN_FORCE_GTC,
            "quantity": self._format_quantity(order.symbol, order.amount),
            "price": self._format_price(order.symbol, order.target_price),
        }
        if order.client_order_id:
            params["newClientOrderId"] = order.client_order_id

        # Add positionSide for hedge mode
        if order.position_side:
            params["positionSide"] = order.position_side
            # In hedge mode, Binance automatically handles reduceOnly
            # Do NOT manually set reduceOnly when positionSide is specified
        else:
            # Only include reduceOnly when True and NOT in hedge mode
            if order.reduce_only:
                params["reduceOnly"] = True

        result = await self._execute_with_retry(
            self.client.futures_create_order, **params
        )
        if not isinstance(result, dict):
            raise RuntimeError(
                "Binance Futures API did not return a dict for limit order"
            )
        return result

    async def _execute_stop_order(self, order: TradeOrder) -> dict[str, Any]:
        """Execute a stop market order"""
        if self.client is None:
            raise RuntimeError("Binance Futures client not initialized")

        if order.stop_loss is None:
            raise ValueError("Stop loss price required for stop orders")

        # #503: the OCO STOP_MARKET leg previously shipped triggerPrice verbatim
        # with NO PERCENT_PRICE validation (only the stop-LIMIT sibling clamped).
        # An out-of-band SL (e.g. XLM 14.8% away when the filter allows ±5%) was
        # rejected by Binance with -2021 and contributed to naked positions. Run
        # the trigger through the same validate/adjust path used elsewhere: an
        # adjustable price is clamped into the band; an infeasible one is refused
        # cleanly (never shipped) so partial-OCO handling can take over.
        trigger_price = order.stop_loss
        (
            is_adjusted,
            adjusted_price,
            adjust_msg,
        ) = await self.validate_and_adjust_price_for_percent_filter(
            order.symbol, trigger_price, "STOP_MARKET"
        )
        if adjusted_price is None:
            raise ValueError(
                f"oco_stop_percent_filter_reject: {adjust_msg or 'trigger price out of band'}"
            )
        if is_adjusted:
            logger.warning(
                f"#503 OCO STOP clamp: {order.symbol} trigger "
                f"{trigger_price} -> {adjusted_price} to satisfy PERCENT_PRICE. "
                f"{adjust_msg}"
            )
        trigger_price = adjusted_price

        params: dict[str, Any]
        if protective_leg_mode() == CLOSE_POSITION:
            # AC-3 (#352): use closePosition=true so Binance auto-sweeps the order when the
            # position closes. quantity + reduceOnly=true do NOT auto-cancel CONDITIONAL algo
            # orders — they accumulate indefinitely as orphans.
            params = {
                "symbol": order.symbol,
                "side": SIDE_BUY if order.side == "buy" else SIDE_SELL,
                "type": FUTURE_ORDER_TYPE_STOP_MARKET,
                "algoType": "CONDITIONAL",  # Required for Binance Algo Order API
                # #543: closePosition legs MUST send GTE_GTC. Omitting TIF lets the
                # server default to bare GTE, which Binance rejects with -4509.
                "timeInForce": TIME_IN_FORCE_GTE_GTC,
                "closePosition": True,
                "triggerPrice": self._format_price(
                    order.symbol, trigger_price
                ),  # Note: triggerPrice, not stopPrice
                "workingType": "MARK_PRICE",  # Default to MARK_PRICE for Algo compatibility
                "priceProtect": True,  # Enable price protection for stop orders
            }

            # Add positionSide for hedge mode
            if order.position_side:
                params["positionSide"] = order.position_side
        else:
            # #651: explicit-quantity leg (quantity == live side position). The
            # leg lifecycle manager resizes/cancels it as the side changes.
            params = await self._build_explicit_leg_params(
                order,
                order_type=FUTURE_ORDER_TYPE_STOP_MARKET,
                trigger_price=trigger_price,
            )

        self._stamp_client_algo_id(params, order)
        result = await self._execute_with_retry(self._call_algo_order_api, **params)
        if not isinstance(result, dict):
            raise RuntimeError(
                "Binance Futures API did not return a dict for stop order"
            )
        return result

    async def _execute_stop_limit_order(self, order: TradeOrder) -> dict[str, Any]:
        """Execute a stop limit order"""
        if self.client is None:
            raise RuntimeError("Binance Futures client not initialized")

        if order.target_price is None:
            raise ValueError("Target price required for stop limit orders")
        if order.stop_loss is None:
            raise ValueError("Stop loss price required for stop limit orders")

        # Validate limit price against PERCENT_PRICE filter
        is_valid, error_msg = await self.validate_price_within_percent_filter(
            order.symbol, order.target_price, "STOP_LIMIT"
        )
        if not is_valid:
            raise ValueError(error_msg)

        params: dict[str, Any]
        if protective_leg_mode() == CLOSE_POSITION:
            # AC-3 (#352): closePosition=true; omit quantity/reduceOnly so Binance auto-sweeps.
            params = {
                "symbol": order.symbol,
                "side": SIDE_BUY if order.side == "buy" else SIDE_SELL,
                "type": FUTURE_ORDER_TYPE_STOP,
                "algoType": "CONDITIONAL",  # Required for Binance Algo Order API
                # #543: closePosition legs MUST send GTE_GTC (not GTC) — a bare/GTC
                # TIF resolves to server-side GTE and is rejected with -4509.
                "timeInForce": TIME_IN_FORCE_GTE_GTC,
                "closePosition": True,
                "price": self._format_price(order.symbol, order.target_price),
                "triggerPrice": self._format_price(
                    order.symbol, order.stop_loss
                ),  # Note: triggerPrice, not stopPrice
                "workingType": "MARK_PRICE",  # Default to MARK_PRICE for Algo compatibility
                "priceProtect": True,  # Enable price protection for stop orders
            }

            # Add positionSide for hedge mode
            if order.position_side:
                params["positionSide"] = order.position_side
        else:
            # #651: explicit-quantity leg.
            params = await self._build_explicit_leg_params(
                order,
                order_type=FUTURE_ORDER_TYPE_STOP,
                trigger_price=order.stop_loss,
                limit_price=order.target_price,
            )

        self._stamp_client_algo_id(params, order)
        result = await self._execute_with_retry(self._call_algo_order_api, **params)
        if not isinstance(result, dict):
            raise RuntimeError(
                "Binance Futures API did not return a dict for stop limit order"
            )
        return result

    async def _execute_take_profit_order(self, order: TradeOrder) -> dict[str, Any]:
        """Execute a take profit market order"""
        if self.client is None:
            raise RuntimeError("Binance Futures client not initialized")

        if order.take_profit is None:
            raise ValueError("Take profit price required for take profit orders")
        params: dict[str, Any]
        if protective_leg_mode() == CLOSE_POSITION:
            # AC-3 (#352): closePosition=true; omit quantity/reduceOnly so Binance auto-sweeps.
            params = {
                "symbol": order.symbol,
                "side": SIDE_BUY if order.side == "buy" else SIDE_SELL,
                "type": FUTURE_ORDER_TYPE_TAKE_PROFIT_MARKET,
                "algoType": "CONDITIONAL",  # Required for Binance Algo Order API
                # #543: closePosition legs MUST send GTE_GTC. Omitting TIF lets the
                # server default to bare GTE, which Binance rejects with -4509.
                "timeInForce": TIME_IN_FORCE_GTE_GTC,
                "closePosition": True,
                "triggerPrice": self._format_price(
                    order.symbol, order.take_profit
                ),  # Note: triggerPrice, not stopPrice
                "workingType": "MARK_PRICE",  # Default to MARK_PRICE for Algo compatibility
                "priceProtect": True,  # Enable price protection for take profit orders
            }

            # Add positionSide for hedge mode
            if order.position_side:
                params["positionSide"] = order.position_side
        else:
            # #651: explicit-quantity leg.
            params = await self._build_explicit_leg_params(
                order,
                order_type=FUTURE_ORDER_TYPE_TAKE_PROFIT_MARKET,
                trigger_price=order.take_profit,
            )

        self._stamp_client_algo_id(params, order)
        result = await self._execute_with_retry(self._call_algo_order_api, **params)
        if not isinstance(result, dict):
            raise RuntimeError(
                "Binance Futures API did not return a dict for take profit order"
            )
        return result

    async def _execute_take_profit_limit_order(
        self, order: TradeOrder
    ) -> dict[str, Any]:
        """Execute a take profit limit order"""
        if self.client is None:
            raise RuntimeError("Binance Futures client not initialized")

        if order.target_price is None:
            raise ValueError("Target price required for take profit limit orders")
        if order.take_profit is None:
            raise ValueError("Take profit price required for take profit limit orders")

        # Validate limit price against PERCENT_PRICE filter
        is_valid, error_msg = await self.validate_price_within_percent_filter(
            order.symbol, order.target_price, "TAKE_PROFIT_LIMIT"
        )
        if not is_valid:
            raise ValueError(error_msg)

        params: dict[str, Any]
        if protective_leg_mode() == CLOSE_POSITION:
            # AC-3 (#352): closePosition=true; omit quantity/reduceOnly so Binance auto-sweeps.
            params = {
                "symbol": order.symbol,
                "side": SIDE_BUY if order.side == "buy" else SIDE_SELL,
                "type": FUTURE_ORDER_TYPE_TAKE_PROFIT,
                "algoType": "CONDITIONAL",  # Required for Binance Algo Order API
                # #543: closePosition legs MUST send GTE_GTC (not GTC) — a bare/GTC
                # TIF resolves to server-side GTE and is rejected with -4509.
                "timeInForce": TIME_IN_FORCE_GTE_GTC,
                "closePosition": True,
                "price": self._format_price(order.symbol, order.target_price),
                "triggerPrice": self._format_price(
                    order.symbol, order.take_profit
                ),  # Note: triggerPrice, not stopPrice
                "workingType": "MARK_PRICE",  # Default to MARK_PRICE for Algo compatibility
                "priceProtect": True,  # Enable price protection for take profit orders
            }

            # Add positionSide for hedge mode
            if order.position_side:
                params["positionSide"] = order.position_side
        else:
            # #651: explicit-quantity leg.
            params = await self._build_explicit_leg_params(
                order,
                order_type=FUTURE_ORDER_TYPE_TAKE_PROFIT,
                trigger_price=order.take_profit,
                limit_price=order.target_price,
            )

        self._stamp_client_algo_id(params, order)
        result = await self._execute_with_retry(self._call_algo_order_api, **params)
        if not isinstance(result, dict):
            raise RuntimeError(
                "Binance Futures API did not return a dict for take profit limit order"
            )
        return result

    @staticmethod
    def _stamp_client_algo_id(params: dict[str, Any], order: TradeOrder) -> None:
        """tradeengine#915: a leg that carries a stable client id is idempotent: Binance refuses a second open
        algo order with the same id, so a retry or a recovery after a crash cannot place a second pair."""
        if order.client_order_id:
            params["clientAlgoId"] = order.client_order_id

    def _call_algo_order_api(self, **p: Any) -> dict[str, Any]:
        """Call the Binance Algo Order API endpoint.

        This is a shared method used by all conditional order types
        (stop, stop limit, take profit, take profit limit).

        Args:
            **p: Parameters to pass to the Algo Order API

        Returns:
            Response from the Binance Algo Order API
        """
        if self.client is None:
            raise RuntimeError("Client not initialized")
        result = self.client._request_futures_api(
            "post", "algoOrder", signed=True, data=p
        )
        return cast(dict[str, Any], result)

    # ------------------------------------------------------------------
    # #651: explicit-quantity protective legs
    # ------------------------------------------------------------------

    def _lot_size_limits(self, symbol: str) -> tuple[Decimal, Decimal] | None:
        """Return ``(step_size, min_qty)`` from the LOT_SIZE filter, if known."""
        info = (getattr(self, "symbol_info", None) or {}).get(symbol)
        if not info:
            return None
        lot = next(
            (f for f in info.get("filters", []) if f.get("filterType") == "LOT_SIZE"),
            None,
        )
        if not lot:
            return None
        try:
            return Decimal(str(lot["stepSize"])), Decimal(str(lot["minQty"]))
        except (KeyError, InvalidOperation):
            return None

    def _floor_quantity_to_step(self, symbol: str, quantity: float) -> float:
        """Round ``quantity`` DOWN to the symbol's LOT_SIZE step.

        A protective leg must never close more than the side holds, so the
        rounding is always towards zero (``_format_quantity`` rounds to
        nearest and could round a quantity up past the position).
        """
        limits = self._lot_size_limits(symbol)
        if limits is None:
            return float(quantity)
        step, _ = limits
        if step <= 0:
            return float(quantity)
        try:
            q = Decimal(str(quantity))
        except InvalidOperation:
            return 0.0
        floored = (q / step).to_integral_value(rounding=ROUND_DOWN) * step
        return float(floored)

    def _check_min_leg_quantity(self, symbol: str, quantity: float) -> None:
        """Refuse a protective leg below LOT_SIZE minQty (Binance would reject it)."""
        if quantity <= 0:
            raise ValueError(
                f"protective_leg_quantity_below_min: {symbol} quantity={quantity} "
                "(rounds down to zero at the LOT_SIZE step)"
            )
        limits = self._lot_size_limits(symbol)
        if limits is not None and Decimal(str(quantity)) < limits[1]:
            raise ValueError(
                f"protective_leg_quantity_below_min: {symbol} quantity={quantity} "
                f"< minQty={limits[1]}"
            )

    async def _fetch_side_position_amt(
        self, symbol: str, position_side: str | None
    ) -> float | None:
        """Signed ``positionAmt`` of one symbol side from positionRisk.

        Returns ``None`` when the lookup failed (unknown), ``0.0`` when the
        side holds nothing, otherwise the signed amount. One-way accounts use
        the ``BOTH`` row.
        """
        if self.client is None:
            return None
        try:
            rows = await asyncio.to_thread(
                self.client.futures_position_information, symbol=symbol
            )
        except Exception as exc:
            logger.warning(
                "#651: positionRisk lookup failed for %s %s: %s",
                symbol,
                position_side,
                exc,
            )
            return None
        if not isinstance(rows, list):
            return None
        target = str(position_side or "BOTH").upper()
        for row in rows:
            if not isinstance(row, dict):
                continue
            if str(row.get("symbol", "")).upper() != symbol.upper():
                continue
            if str(row.get("positionSide", "BOTH")).upper() != target:
                continue
            try:
                return float(row.get("positionAmt", 0) or 0)
            except (TypeError, ValueError):
                return None
        return 0.0

    async def _resolve_protective_leg_quantity(self, order: TradeOrder) -> float:
        """Quantity for an explicit-quantity protective leg (#651).

        The leg covers the WHOLE live side (every strategy contribution on
        ``symbol``/``positionSide``), mirroring what ``closePosition`` meant
        but without the testnet residual over-close. When positionRisk is
        unreadable, flat (the entry fill has not propagated yet — the #445
        race) or inverted, fall back to the caller's quantity; the leg
        lifecycle manager converges the leg to the side on its next sync.
        The result is floored to the LOT_SIZE step so the leg never exceeds
        the position.
        """
        requested = float(order.amount or 0.0)
        live_amt = await self._fetch_side_position_amt(
            order.symbol, order.position_side
        )
        quantity = requested
        if live_amt is not None and live_amt != 0:
            position_side = str(order.position_side or "").upper()
            if position_side == "LONG":
                healthy = live_amt > 0
            elif position_side == "SHORT":
                healthy = live_amt < 0
            else:
                # One-way mode: a SELL leg protects a long, a BUY leg a short.
                healthy = live_amt > 0 if order.side == "sell" else live_amt < 0
            if healthy:
                quantity = abs(live_amt)
            else:
                logger.warning(
                    "#651: %s %s positionAmt=%s is sign-inverted; sizing the "
                    "protective leg from the requested quantity %s instead",
                    order.symbol,
                    order.position_side,
                    live_amt,
                    requested,
                )
        quantity = self._floor_quantity_to_step(order.symbol, quantity)
        self._check_min_leg_quantity(order.symbol, quantity)
        if abs(quantity - requested) > 1e-12:
            logger.info(
                "#651: protective leg for %s %s sized to side quantity %s "
                "(requested %s, live positionAmt %s)",
                order.symbol,
                order.position_side,
                quantity,
                requested,
                live_amt,
            )
        return quantity

    def _explicit_leg_params(
        self,
        *,
        symbol: str,
        side: str,
        position_side: str | None,
        order_type: str,
        quantity: float,
        trigger_price: float,
        limit_price: float | None = None,
    ) -> dict[str, Any]:
        """Algo-order params for an explicit-quantity protective leg (#651).

        No ``closePosition``. In hedge mode ``positionSide`` + the closing
        ``side`` make the order reduce-only by construction (Binance rejects
        ``reduceOnly`` together with ``positionSide``); in one-way mode
        ``reduceOnly`` is sent so the leg can never open a reverse position.
        ``timeInForce`` is GTC — GTE_GTC is only valid with closePosition.
        """
        params: dict[str, Any] = {
            "symbol": symbol,
            "side": side,
            "type": order_type,
            "algoType": "CONDITIONAL",
            "timeInForce": TIME_IN_FORCE_GTC,
            "quantity": self._format_quantity(symbol, quantity),
        }
        if limit_price is not None:
            params["price"] = self._format_price(symbol, limit_price)
        params["triggerPrice"] = self._format_price(symbol, trigger_price)
        params["workingType"] = "MARK_PRICE"
        params["priceProtect"] = True
        if position_side:
            params["positionSide"] = position_side
        else:
            params["reduceOnly"] = True
        return params

    async def _build_explicit_leg_params(
        self,
        order: TradeOrder,
        *,
        order_type: str,
        trigger_price: float | None,
        limit_price: float | None = None,
    ) -> dict[str, Any]:
        if trigger_price is None:
            raise ValueError("Trigger price required for protective leg")
        quantity = await self._resolve_protective_leg_quantity(order)
        return self._explicit_leg_params(
            symbol=order.symbol,
            side=SIDE_BUY if order.side == "buy" else SIDE_SELL,
            position_side=order.position_side,
            order_type=order_type,
            quantity=quantity,
            trigger_price=trigger_price,
            limit_price=limit_price,
        )

    async def place_protective_leg(
        self,
        *,
        symbol: str,
        position_side: str | None,
        side: str,
        order_type: str,
        quantity: float,
        trigger_price: float,
        limit_price: float | None = None,
    ) -> dict[str, Any]:
        """Place one explicit-quantity protective leg at an EXACT trigger (#651).

        Used by the leg lifecycle manager to resize or migrate an existing
        leg. Unlike ``execute()``, no engine-side price policy (#503 clamp,
        #424 safety floor) is applied: the trigger of a live leg was already
        accepted by Binance, and re-running the floor on a resize would refuse
        a stop the market has drifted towards and leave the side naked.
        ``side`` is the Binance side (``BUY``/``SELL``). Returns the raw algo
        order response (``algoId`` ...). Raises on failure.
        """
        if not self.initialized:
            await self.initialize()
        if self.client is None:
            raise RuntimeError("Binance Futures client not initialized")
        qty = self._floor_quantity_to_step(symbol, quantity)
        self._check_min_leg_quantity(symbol, qty)
        params = self._explicit_leg_params(
            symbol=symbol,
            side=str(side).upper(),
            position_side=position_side,
            order_type=str(order_type).upper(),
            quantity=qty,
            trigger_price=trigger_price,
            limit_price=limit_price,
        )
        result = await self._execute_with_retry(self._call_algo_order_api, **params)
        if not isinstance(result, dict):
            raise RuntimeError(
                "Binance Futures API did not return a dict for protective leg"
            )
        return result

    async def _find_matching_open_explicit_leg(
        self, params: dict[str, Any]
    ) -> dict[str, Any] | None:
        """#651: after an ambiguous placement failure (timeout, -1007 ...),
        look for the leg we tried to place among the open algo orders.

        An explicit-quantity leg is NOT deduplicated by Binance the way a
        closePosition leg is (-4130), so blindly retrying a placement that
        actually landed would stack two full-size legs on the side — if both
        triggered, the side would be over-closed into a sign inversion.
        """
        symbol = str(params.get("symbol") or "")
        try:
            open_orders = await self.get_open_algo_orders(symbol=symbol)
        except Exception as exc:
            logger.warning(
                "#651: could not verify placement for %s before retry: %s",
                symbol,
                exc,
            )
            return None
        want_side = str(params.get("side") or "").upper()
        want_ps = str(params.get("positionSide") or "BOTH").upper()
        want_type = str(params.get("type") or "").upper()
        try:
            want_qty = float(params.get("quantity") or 0)
            want_trigger = float(params.get("triggerPrice") or 0)
        except (TypeError, ValueError):
            return None
        for o in open_orders or []:
            if not isinstance(o, dict):
                continue
            try:
                if str(o.get("symbol", "")).upper() != symbol.upper():
                    continue
                if str(o.get("side", "")).upper() != want_side:
                    continue
                if str(o.get("positionSide", "BOTH")).upper() != want_ps:
                    continue
                if str(o.get("orderType") or o.get("type") or "").upper() != want_type:
                    continue
                if o.get("closePosition") in (True, "true", "True"):
                    continue
                if abs(float(o.get("quantity") or 0) - want_qty) > 1e-12:
                    continue
                if abs(float(o.get("triggerPrice") or 0) - want_trigger) > 1e-12:
                    continue
            except (TypeError, ValueError):
                continue
            logger.warning(
                "#651: placement of %s %s %s %s leg errored but an identical leg "
                "(algoId=%s) is live — treating it as the placement result instead "
                "of retrying (prevents a duplicate full-size leg)",
                symbol,
                want_ps,
                want_type,
                want_qty,
                o.get("algoId"),
            )
            return {**o, "reconciled": True}
        return None

    async def _reconcile_4130_against_truth(
        self,
        symbol: str,
        side: str,
        position_side: Any,
        order_type: str,
    ) -> tuple[str, dict[str, Any] | None]:
        """Reconcile a -4130 'already existing' error against exchange truth.

        Per #483, before retrying a -4130 the exchange layer asks Binance whether the
        protective order it complained about actually exists. AC1 reads
        ``GET /fapi/v1/openOrders`` and AC3 also reads ``GET /openAlgoOrders`` because
        CONDITIONAL closePosition algo orders do not appear in the standard
        ``/openOrders`` list and are the most likely source of the "phantom existing"
        order observed in the 2026-06-18 testnet evidence.

        Outcomes:

        - ``already_protected``: a closePosition order of the same kind (stop vs TP)
          on the same ``(symbol, side, positionSide)`` already exists. The new
          placement is redundant; the caller should treat the existing order as the
          resolution.
        - ``conflicting_order_detected``: a different protective order is in the slot
          Binance is guarding (wrong kind, wrong ``positionSide``, or
          ``closePosition=False`` partial close on the same side). The caller should
          log the conflicting ``clientOrderId`` and fall through to backoff retry.
        - ``none_found``: no protective order is present. The -4130 was phantom (most
          likely eventual-consistency lag against a fill/cancel). The caller should
          retry with the existing backoff.
        """

        def _classify_kind(t: Any) -> str:
            tu = str(t or "").upper()
            if tu in ("STOP_MARKET", "STOP"):
                return "stop"
            if tu in ("TAKE_PROFIT_MARKET", "TAKE_PROFIT"):
                return "tp"
            return "other"

        placement_kind = _classify_kind(order_type)

        def _is_close_position(o: dict[str, Any]) -> bool:
            v = o.get("closePosition")
            return v in (True, "true", "True")

        side_upper = str(side or "").upper()

        def _matches_direction(o: dict[str, Any]) -> bool:
            if str(o.get("side", "")).upper() != side_upper:
                return False
            # Hedge mode: positionSide is set on both placement and the response.
            if position_side is not None:
                return (
                    str(o.get("positionSide", "")).upper() == str(position_side).upper()
                )
            # One-way mode: response uses "BOTH" (or is empty).
            ps = str(o.get("positionSide", "")).upper()
            return ps in ("", "BOTH")

        matches: list[dict[str, Any]] = []
        conflicts: list[dict[str, Any]] = []

        if self.client is None:
            return "none_found", None

        # AC1: standard open orders.
        try:
            # #564: offload sync REST call to a thread — see get_position_info
            # for rationale. Invoked from the -4130 retry path, which fires
            # per divergent position during naked-position remediation.
            std_orders = (
                await asyncio.to_thread(
                    self.client.futures_get_open_orders, symbol=symbol
                )
                or []
            )
        except Exception as exc:
            logger.warning(f"4130 reconcile: futures_get_open_orders failed: {exc}")
            std_orders = []

        # AC3: algo orders (CONDITIONAL closePosition stops/TPs live here).
        try:
            algo_orders = await self.get_open_algo_orders(symbol=symbol) or []
        except Exception as exc:
            logger.warning(f"4130 reconcile: get_open_algo_orders failed: {exc}")
            algo_orders = []

        symbol_upper = str(symbol or "").upper()

        for o in list(std_orders) + list(algo_orders):
            if str(o.get("symbol", "")).upper() != symbol_upper:
                continue
            # Per #562: Binance's /openAlgoOrders response has no "type" key —
            # the conditional-order kind lives in "orderType" instead. Standard
            # /openOrders entries use "type". Without this fallback, every algo
            # order silently classifies as "other" and both already_protected
            # (#483) and conflicting_order_detected-cancel (#560) become dead
            # code for algo orders — confirmed live in production.
            kind = _classify_kind(o.get("type") or o.get("orderType"))
            if kind == "other":
                continue
            if not _is_close_position(o):
                # Same kind on same direction but reduceOnly partial — still
                # occupies the slot from Binance's perspective.
                if kind == placement_kind and _matches_direction(o):
                    conflicts.append(o)
                continue
            if kind == placement_kind and _matches_direction(o):
                matches.append(o)
            else:
                conflicts.append(o)

        if matches:
            return "already_protected", matches[0]
        if conflicts:
            return "conflicting_order_detected", conflicts[0]
        return "none_found", None

    async def _execute_with_retry(self, func: Any, **kwargs: Any) -> Any:
        """Execute function with retry logic.

        Per #483: when the underlying ``func`` is the algo-order placement endpoint
        (identified by the ``closePosition=True`` parameter) and Binance reports
        ``-4130`` ('already existing'), reconcile against exchange truth
        (``/openOrders`` + ``/openAlgoOrders``) BEFORE retrying. If a matching
        ``closePosition`` stop/TP already exists, treat the call as success —
        skipping a naive retry that would just hit the same conflict.
        """
        last_exception: Exception | None = None
        # Per #483: track -4130 across attempts so the terminal counter can tag
        # retry_succeeded vs retry_failed.
        saw_4130 = False
        is_algo_order = kwargs.get("closePosition") in (True, "true", "True")
        # #651: an explicit-quantity protective leg (algo endpoint, quantity,
        # no closePosition) is verified against open algo orders after an
        # ambiguous failure instead of being blindly retried.
        is_explicit_leg = (
            not is_algo_order
            and kwargs.get("algoType") == "CONDITIONAL"
            and kwargs.get("quantity") is not None
        )
        symbol_for_metric = str(kwargs.get("symbol") or "unknown")

        for attempt in range(MAX_RETRY_ATTEMPTS):
            try:
                # #565: python-binance's futures Client is synchronous. Calling it
                # directly on the event loop blocks ALL coroutines (including the
                # /live and /ready HTTP handlers) for the full REST round-trip.
                # Offload to a thread so the loop stays responsive — same pattern
                # already established at binance.py's _ping_loop and dispatcher.py
                # (#465).
                result = await asyncio.to_thread(func, **kwargs)

                # Capture and broadcast rate limit info
                if (
                    self.rate_monitor
                    and self.client
                    and hasattr(self.client, "response")
                ):
                    headers = getattr(self.client.response, "headers", {})
                    await self.rate_monitor.update_from_headers(headers)

                if saw_4130:
                    try:
                        from tradeengine.metrics import (
                            binance_4130_resolution_total,
                        )

                        binance_4130_resolution_total.labels(
                            outcome="retry_succeeded",
                            symbol=symbol_for_metric,
                        ).inc()
                    except Exception:  # pragma: no cover - metrics never crash hot path
                        pass

                return result
            except BinanceAPIException as e:
                # Don't retry on certain errors that won't be fixed by retrying
                if (
                    e.code
                    in [
                        -2010,  # Insufficient balance
                        -2011,  # Invalid symbol
                        -2013,  # Invalid order type
                        -2014,  # Invalid price
                        -2015,  # Invalid quantity
                        -4131,  # PERCENT_PRICE filter violation - price too far from market
                        -4164,  # MIN_NOTIONAL validation error
                        -1102,  # Mandatory parameter 'symbol' was not sent, was empty/null, or malformed
                        -2021,  # Immediate trigger; re-anchor/clamp upstream
                    ]
                ):
                    # Log the non-retryable error with details
                    logger.error(
                        f"Non-retryable Binance API error (code {e.code}): {e}. "
                        f"This error cannot be fixed by retrying."
                    )
                    raise

                # Per #483: -4130 on an algo-order placement -> reconcile against
                # truth (/openOrders + /openAlgoOrders) BEFORE retrying.
                if e.code == -4130 and is_algo_order:
                    saw_4130 = True
                    try:
                        outcome, payload = await self._reconcile_4130_against_truth(
                            symbol=str(kwargs.get("symbol", "")),
                            side=str(kwargs.get("side", "")),
                            position_side=kwargs.get("positionSide"),
                            order_type=str(kwargs.get("type", "")),
                        )
                    except Exception as reconcile_exc:
                        logger.warning(
                            "-4130 reconciliation failed (continuing with normal "
                            f"retry): {reconcile_exc}"
                        )
                        outcome, payload = "none_found", None

                    if outcome == "already_protected" and payload is not None:
                        existing_id = (
                            payload.get("algoId")
                            or payload.get("orderId")
                            or payload.get("clientOrderId")
                        )
                        logger.info(
                            "4130_already_protected: matching closePosition order "
                            f"already exists for {kwargs.get('symbol')} "
                            f"{kwargs.get('positionSide') or kwargs.get('side')} "
                            f"(id={existing_id}); skipping retry."
                        )
                        try:
                            from tradeengine.metrics import (
                                binance_4130_resolution_total,
                            )

                            binance_4130_resolution_total.labels(
                                outcome="already_protected",
                                symbol=symbol_for_metric,
                            ).inc()
                        except Exception:  # pragma: no cover
                            pass
                        # Mirror the algo-order POST response shape so downstream
                        # isinstance(result, dict) + id extraction continue to work.
                        return {
                            "algoId": existing_id,
                            "orderId": existing_id,
                            "status": "ALREADY_EXISTS",
                            "algoStatus": "ALREADY_EXISTS",
                            "reconciled": True,
                            "matched_order": payload,
                            # #650: the match may come from /openOrders (a
                            # standard order) — record the real leg kind so
                            # the OCO cancel path routes to the right endpoint.
                            "_is_algo_order": payload.get("algoId") is not None,
                        }

                    if outcome == "conflicting_order_detected" and payload is not None:
                        conflicting_client_id = payload.get(
                            "clientOrderId"
                        ) or payload.get("clientAlgoId")
                        conflicting_id = payload.get("algoId") or payload.get("orderId")
                        logger.warning(
                            "conflicting_order_detected: -4130 received but truth "
                            "shows a non-matching order on "
                            f"{kwargs.get('symbol')} "
                            f"{kwargs.get('positionSide') or kwargs.get('side')}; "
                            f"conflicting_clientOrderId={conflicting_client_id}."
                        )
                        try:
                            from tradeengine.metrics import (
                                binance_4130_resolution_total,
                            )

                            binance_4130_resolution_total.labels(
                                outcome="conflicting_order",
                                symbol=symbol_for_metric,
                            ).inc()
                        except Exception:  # pragma: no cover
                            pass

                        # Per #560: a "conflicting_order_detected" verdict means
                        # Binance is holding a stale closePosition order — most
                        # often the remediator's OWN prior-cycle placement at a
                        # since-re-anchored price (#551) — that occupies the
                        # exact (symbol, side, kind) slot the fresh placement
                        # needs. Blindly retrying the identical call is
                        # guaranteed to hit -4130 again, which is precisely the
                        # infinite-retry-loop symptom this ticket reports.
                        # Cancel the stale order so the retry below can
                        # actually land; if the cancel itself fails, fall
                        # through unchanged to the pre-existing backoff retry.
                        if conflicting_id is not None:
                            try:
                                if payload.get("algoId") is not None:
                                    await self.cancel_algo_order(
                                        symbol=str(kwargs.get("symbol", "")),
                                        algo_id=conflicting_id,
                                    )
                                else:
                                    await self.cancel_order(
                                        symbol=str(kwargs.get("symbol", "")),
                                        order_id=conflicting_id,
                                    )
                                logger.warning(
                                    "conflicting_order_cancelled: cancelled stale "
                                    f"closePosition order id={conflicting_id} on "
                                    f"{kwargs.get('symbol')} "
                                    f"{kwargs.get('positionSide') or kwargs.get('side')} "
                                    "to clear the -4130 conflict before retrying "
                                    "(#560)"
                                )
                                try:
                                    from tradeengine.metrics import (
                                        binance_4130_resolution_total as _b4130,
                                    )

                                    _b4130.labels(
                                        outcome="conflict_cancelled",
                                        symbol=symbol_for_metric,
                                    ).inc()
                                except Exception:  # pragma: no cover
                                    pass
                            except Exception as cancel_exc:
                                logger.warning(
                                    "conflicting_order_cancel_failed: could not "
                                    f"cancel {conflicting_id} on "
                                    f"{kwargs.get('symbol')}: {cancel_exc}. "
                                    "Falling through to normal retry."
                                )
                        else:
                            logger.warning(
                                "conflicting_order_detected: no cancellable id in "
                                "truth payload; falling through to normal retry."
                            )

                last_exception = e
            except Exception as e:
                last_exception = e

            # petrosa-tradeengine#1001: a CIO exit close carries a stable client order id. After a failure whose
            # outcome is unknown (timeout, lost reply) the first order may have filled, and a filled order is no
            # longer "open", so Binance would accept a resend with the same id: look it up before any retry.
            exit_cid = kwargs.get("newClientOrderId")
            if isinstance(exit_cid, str) and exit_cid.startswith("cx-"):
                try:
                    existing = await asyncio.to_thread(
                        self.client.futures_get_order,  # type: ignore[union-attr]
                        symbol=kwargs.get("symbol"),
                        origClientOrderId=exit_cid,
                    )
                except BinanceAPIException as lookup_exc:
                    if (
                        lookup_exc.code != -2013
                    ):  # anything but "no such order": never resend blind
                        raise (last_exception or lookup_exc) from lookup_exc
                    existing = None
                except Exception as lookup_exc:
                    raise (last_exception or lookup_exc) from lookup_exc
                if isinstance(existing, dict) and existing.get("orderId") is not None:
                    logger.warning(
                        "exit close %s already on the exchange (status %s): not resent",
                        exit_cid,
                        existing.get("status"),
                    )
                    return existing

            if is_explicit_leg:
                existing_leg = await self._find_matching_open_explicit_leg(kwargs)
                if existing_leg is not None:
                    return existing_leg

            if attempt < MAX_RETRY_ATTEMPTS - 1:
                wait_time = RETRY_DELAY * (RETRY_BACKOFF_MULTIPLIER**attempt)
                logger.warning(
                    f"Retry {attempt + 1}/{MAX_RETRY_ATTEMPTS} after "
                    f"{wait_time}s: {last_exception}"
                )
                await asyncio.sleep(wait_time)

        if saw_4130:
            try:
                from tradeengine.metrics import binance_4130_resolution_total

                binance_4130_resolution_total.labels(
                    outcome="retry_failed",
                    symbol=symbol_for_metric,
                ).inc()
            except Exception:  # pragma: no cover
                pass

        if last_exception is None:
            raise RuntimeError("No exception captured during retry")
        raise last_exception

    async def _wait_for_nonessential_poll(self) -> None:
        """Throttle monitoring reads without delaying order placement/cancellation."""
        if self.rate_monitor is not None:
            await self.rate_monitor.wait_for_polling()

    async def _capture_rate_limit_response(self) -> None:
        """Record response headers from a synchronous Binance call."""
        if self.rate_monitor is None or self.client is None:
            return
        headers = getattr(getattr(self.client, "response", None), "headers", {})
        if headers:
            await self.rate_monitor.update_from_headers(headers)

    def _record_rate_limit_error(self, error: Exception) -> None:
        if self.rate_monitor is not None:
            self.rate_monitor.record_error(error)

    def get_min_order_amount(self, symbol: str) -> dict[str, Any]:
        """Get minimum order amount for a symbol based on Binance filters"""
        if symbol not in self.symbol_info:
            raise ValueError(f"Symbol {symbol} not found in exchange info")

        symbol_data = self.symbol_info[symbol]
        filters = symbol_data["filters"]

        # Find LOT_SIZE filter for minimum quantity
        lot_size_filter = next(
            (f for f in filters if f["filterType"] == "LOT_SIZE"), None
        )

        # Find MIN_NOTIONAL filter for minimum order value
        min_notional_filter = next(
            (f for f in filters if f["filterType"] == "MIN_NOTIONAL"), None
        )

        # Find PRICE_FILTER for price precision (unused for now)
        # price_filter = next(
        #     (f for f in filters if f["filterType"] == "PRICE_FILTER"), None
        # )

        # Market orders are bound by MARKET_LOT_SIZE as well: take the stricter minimum and step.
        market_lot_filter = next(
            (f for f in filters if f["filterType"] == "MARKET_LOT_SIZE"), None
        )
        min_qty = float(lot_size_filter["minQty"]) if lot_size_filter else 0.001
        if market_lot_filter:
            min_qty = max(min_qty, float(market_lot_filter["minQty"]))
        min_notional = (
            float(min_notional_filter["notional"]) if min_notional_filter else 20.0
        )
        step_size = float(lot_size_filter["stepSize"]) if lot_size_filter else 0.001
        if market_lot_filter and float(market_lot_filter["stepSize"]) > 0:
            step_size = max(step_size, float(market_lot_filter["stepSize"]))

        # Calculate precision based on step size
        precision = (
            len(str(step_size).split(".")[-1].rstrip("0"))
            if "." in str(step_size)
            else 0
        )

        return {
            "symbol": symbol,
            "min_qty": min_qty,
            "min_notional": min_notional,
            "step_size": step_size,
            "precision": precision,
            "base_asset": symbol_data["baseAsset"],
            "quote_asset": symbol_data["quoteAsset"],
        }

    def get_percent_price_filter(self, symbol: str) -> dict[str, Any]:
        """Get PERCENT_PRICE filter info for a symbol.

        PERCENT_PRICE filter limits how far an order price can deviate from
        the current market price. Typical values are ±5% (0.95 - 1.05).

        Args:
            symbol: Trading symbol (e.g., BTCUSDT)

        Returns:
            dict with multiplierUp, multiplierDown, and avgPriceMins

        Raises:
            ValueError: If symbol not found or filter not available
        """
        if symbol not in self.symbol_info:
            raise ValueError(f"Symbol {symbol} not found in exchange info")

        symbol_data = self.symbol_info[symbol]
        filters = symbol_data["filters"]

        # Find PERCENT_PRICE filter
        percent_price_filter = next(
            (f for f in filters if f["filterType"] == "PERCENT_PRICE"), None
        )

        if not percent_price_filter:
            # Default to ±10% if filter not found
            logger.warning(
                f"PERCENT_PRICE filter not found for {symbol}, using default ±10%"
            )
            return {
                "multiplierUp": "1.1000",
                "multiplierDown": "0.9000",
                "avgPriceMins": 5,
            }

        return {
            "multiplierUp": percent_price_filter.get("multiplierUp", "1.1000"),
            "multiplierDown": percent_price_filter.get("multiplierDown", "0.9000"),
            "avgPriceMins": percent_price_filter.get("avgPriceMins", 5),
        }

    async def validate_and_adjust_price_for_percent_filter(
        self,
        symbol: str,
        price: float,
        order_type: str,
        min_safe_distance_pct: float | None = None,
    ) -> tuple[bool, float | None, str]:
        """Validate and intelligently adjust an order price to fit Binance's PERCENT_PRICE filter.

        AC4 of #424 (2026-05-30 OCO incident): for stop-loss-shaped orders
        the adjuster also refuses to return a price within
        ``min_safe_distance_pct`` of the current market — placing such a
        stop is guaranteed to trigger on routine candle volatility,
        producing the 272x APIError(-2021) flood observed in the incident.

        Args:
            symbol: Trading symbol
            price: Order price to validate/adjust
            order_type: Type of order; case-insensitive substring "STOP"
                triggers the safety-floor check.
            min_safe_distance_pct: Minimum |distance| from market in percent
                below which the adjuster will refuse to return a price.
                Defaults to ``settings.te_min_sl_distance_pct`` (env var
                ``TE_MIN_SL_DISTANCE_PCT``, default 6.0). Only enforced
                for stop-loss-shaped order_types — TPs may legitimately
                sit near market.

        Returns:
            tuple: ``(is_adjusted, adjusted_price, message)``
                - ``(False, original_price, "")`` if already valid
                - ``(True, adjusted_price, msg)`` if adjusted inside the filter
                - ``(False, None, reason)`` if the requested price cannot
                  satisfy both PERCENT_PRICE and the safety floor — the
                  dispatcher must NOT place the order and should emit a
                  structured rejection instead.
        """
        # Local import to avoid a config-import cycle in test setups.
        from shared.config import Settings

        try:
            if min_safe_distance_pct is None:
                try:
                    from tradeengine.stop_floor import stop_floor

                    min_safe_distance_pct = stop_floor.floor(symbol).pct
                except Exception:
                    try:
                        min_safe_distance_pct = float(Settings().te_min_sl_distance_pct)
                    except Exception:
                        min_safe_distance_pct = 6.0
            is_stop = "STOP" in (order_type or "").upper()

            # Get current market price
            current_price = await self._get_current_price(symbol)

            # Get PERCENT_PRICE filter
            filter_info = self.get_percent_price_filter(symbol)
            multiplier_up = float(filter_info["multiplierUp"])
            multiplier_down = float(filter_info["multiplierDown"])

            # Calculate allowed price range with 1% safety margin to avoid edge cases
            safety_margin = 0.01  # 1% safety margin
            max_price = current_price * multiplier_up * (1 - safety_margin)
            min_price = current_price * multiplier_down * (1 + safety_margin)

            # Calculate deviation percentage
            deviation_pct = ((price - current_price) / current_price) * 100

            # AC4: for STOP-shaped orders, compute the safety-floor band
            # around market and refuse to return a price inside it. If the
            # PERCENT_PRICE band fits entirely inside the safety-floor band
            # (e.g. filter is ±5% and floor is 6%), refuse any adjustment.
            if is_stop:
                floor_lo = current_price * (1 - min_safe_distance_pct / 100.0)
                floor_hi = current_price * (1 + min_safe_distance_pct / 100.0)
                # Above-market stop (e.g. short SL): must be >= floor_hi
                # Below-market stop (e.g. long SL): must be <= floor_lo
                if price > current_price:
                    # Above-market: adjusted ceiling under filter is max_price;
                    # safety floor is floor_hi. Feasible iff max_price >= floor_hi.
                    if max_price < floor_hi:
                        # #541: the safety floor is FARTHER from market than the
                        # PERCENT_PRICE filter permits (e.g. floor 6% vs filter
                        # cap 5%), so NO price satisfies both. Historically this
                        # refused the SL (returned None) and left the position
                        # NAKED — strictly worse than an imperfect stop. Clamp to
                        # the furthest placeable price (just inside the filter) so
                        # the position is at least protected; the floor's intent
                        # (#424: avoid stops so tight they trigger on routine
                        # volatility) is honored best-effort. Emit a warning +
                        # metric so operators can see the floor/filter conflict.
                        adjusted_price = max_price
                        clamp_msg = (
                            f"⚠️ #541 SL CLAMPED (floor>filter): {symbol} {order_type} "
                            f"requested ${price:.2f} ({deviation_pct:+.2f}%) exceeds "
                            f"PERCENT_PRICE cap (max {(multiplier_up - 1) * 100:+.2f}%) "
                            f"while safety floor is {min_safe_distance_pct:+.2f}%; no "
                            f"price satisfies both. Clamping to furthest placeable "
                            f"${adjusted_price:.2f} "
                            f"({((adjusted_price - current_price) / current_price) * 100:+.2f}%) "
                            f"to protect the position rather than leave it naked; "
                            f"market=${current_price:.2f}"
                        )
                        logger.warning(clamp_msg)
                        try:
                            from tradeengine.metrics import (
                                record_sl_floor_filter_clamp,
                            )

                            record_sl_floor_filter_clamp(symbol)
                        except Exception:
                            pass
                        return (True, adjusted_price, clamp_msg)
                elif price < current_price:
                    if min_price > floor_lo:
                        # #541: mirror of the above-market case for below-market
                        # stops (e.g. long SL). Clamp to the furthest placeable
                        # price (min_price, just inside the filter floor) instead
                        # of refusing and leaving the position naked.
                        adjusted_price = min_price
                        clamp_msg = (
                            f"⚠️ #541 SL CLAMPED (floor>filter): {symbol} {order_type} "
                            f"requested ${price:.2f} ({deviation_pct:+.2f}%) exceeds "
                            f"PERCENT_PRICE cap (min {(multiplier_down - 1) * 100:+.2f}%) "
                            f"while safety floor is {-min_safe_distance_pct:+.2f}%; no "
                            f"price satisfies both. Clamping to furthest placeable "
                            f"${adjusted_price:.2f} "
                            f"({((adjusted_price - current_price) / current_price) * 100:+.2f}%) "
                            f"to protect the position rather than leave it naked; "
                            f"market=${current_price:.2f}"
                        )
                        logger.warning(clamp_msg)
                        try:
                            from tradeengine.metrics import (
                                record_sl_floor_filter_clamp,
                            )

                            record_sl_floor_filter_clamp(symbol)
                        except Exception:
                            pass
                        return (True, adjusted_price, clamp_msg)

            # Check if adjustment is needed
            if price < min_price:
                # Price too low - adjust to minimum with safety margin
                adjusted_price = min_price
                # AC4: for STOP-shaped orders, also respect the safety floor
                # — clip to the floor edge whose direction matches the price.
                if is_stop and adjusted_price > current_price * (
                    1 - min_safe_distance_pct / 100.0
                ):
                    adjusted_price = current_price * (1 - min_safe_distance_pct / 100.0)
                adjustment_msg = (
                    f"🔧 ADJUSTED {symbol} {order_type} price from ${price:.2f} ({deviation_pct:+.2f}%) "
                    f"to ${adjusted_price:.2f} ({((adjusted_price - current_price) / current_price) * 100:+.2f}%) "
                    f"to meet PERCENT_PRICE filter (market: ${current_price:.2f}, "
                    f"allowed: {(multiplier_down - 1) * 100:+.1f}% to {(multiplier_up - 1) * 100:+.1f}%)"
                )
                logger.warning(adjustment_msg)
                return (True, adjusted_price, adjustment_msg)

            elif price > max_price:
                # Price too high - adjust to maximum with safety margin
                adjusted_price = max_price
                if is_stop and adjusted_price < current_price * (
                    1 + min_safe_distance_pct / 100.0
                ):
                    adjusted_price = current_price * (1 + min_safe_distance_pct / 100.0)
                adjustment_msg = (
                    f"🔧 ADJUSTED {symbol} {order_type} price from ${price:.2f} ({deviation_pct:+.2f}%) "
                    f"to ${adjusted_price:.2f} ({((adjusted_price - current_price) / current_price) * 100:+.2f}%) "
                    f"to meet PERCENT_PRICE filter (market: ${current_price:.2f}, "
                    f"allowed: {(multiplier_down - 1) * 100:+.1f}% to {(multiplier_up - 1) * 100:+.1f}%)"
                )
                logger.warning(adjustment_msg)
                return (True, adjusted_price, adjustment_msg)

            # Price is within filter — for stops, also verify it clears the safety floor.
            if is_stop:
                if price > current_price and price < current_price * (
                    1 + min_safe_distance_pct / 100.0
                ):
                    floor_price = Decimal(str(current_price)) * (
                        Decimal("1")
                        + Decimal(str(min_safe_distance_pct)) / Decimal("100")
                    )
                    tick_size = next(
                        (
                            Decimal(str(f["tickSize"]))
                            for f in getattr(self, "symbol_info", {})
                            .get(symbol, {})
                            .get("filters", [])
                            if f.get("filterType") == "PRICE_FILTER"
                        ),
                        Decimal("0"),
                    )
                    if tick_size > 0:
                        floor_price = (floor_price / tick_size).to_integral_value(
                            rounding=ROUND_CEILING
                        ) * tick_size
                    adjusted_price = float(floor_price)
                    if adjusted_price <= max_price:
                        adjustment_msg = (
                            f"🔧 WIDENED {symbol} {order_type} price from ${price:.2f} "
                            f"to ${adjusted_price:.2f} at the placeable safety floor "
                            f"({deviation_pct:+.2f}% to {min_safe_distance_pct:+.2f}%)"
                        )
                        logger.warning(adjustment_msg)
                        return (True, adjusted_price, adjustment_msg)
                    reason = (
                        f"sl_within_safety_floor: requested ${price:.2f} "
                        f"({deviation_pct:+.2f}%) is inside the safety floor "
                        f"({min_safe_distance_pct:+.2f}%) for {symbol} {order_type}; "
                        f"market=${current_price:.2f}"
                    )
                    logger.error(reason)
                    return (False, None, reason)
                if price < current_price and price > current_price * (
                    1 - min_safe_distance_pct / 100.0
                ):
                    floor_price = Decimal(str(current_price)) * (
                        Decimal("1")
                        - Decimal(str(min_safe_distance_pct)) / Decimal("100")
                    )
                    tick_size = next(
                        (
                            Decimal(str(f["tickSize"]))
                            for f in getattr(self, "symbol_info", {})
                            .get(symbol, {})
                            .get("filters", [])
                            if f.get("filterType") == "PRICE_FILTER"
                        ),
                        Decimal("0"),
                    )
                    if tick_size > 0:
                        floor_price = (floor_price / tick_size).to_integral_value(
                            rounding=ROUND_FLOOR
                        ) * tick_size
                    adjusted_price = float(floor_price)
                    if adjusted_price >= min_price:
                        adjustment_msg = (
                            f"🔧 WIDENED {symbol} {order_type} price from ${price:.2f} "
                            f"to ${adjusted_price:.2f} at the placeable safety floor "
                            f"({deviation_pct:+.2f}% to {-min_safe_distance_pct:+.2f}%)"
                        )
                        logger.warning(adjustment_msg)
                        return (True, adjusted_price, adjustment_msg)
                    reason = (
                        f"sl_within_safety_floor: requested ${price:.2f} "
                        f"({deviation_pct:+.2f}%) is inside the safety floor "
                        f"({-min_safe_distance_pct:+.2f}%) for {symbol} {order_type}; "
                        f"market=${current_price:.2f}"
                    )
                    logger.error(reason)
                    return (False, None, reason)

            # Price is valid - no adjustment needed
            logger.info(
                f"✓ PERCENT_PRICE validation passed for {symbol} {order_type}: "
                f"${price:.2f} is {deviation_pct:+.2f}% from market ${current_price:.2f} "
                f"(allowed: {(multiplier_down - 1) * 100:+.1f}% to {(multiplier_up - 1) * 100:+.1f}%)"
            )
            return (False, price, "")

        except Exception as e:
            # #600: was "return (False, price, '')" — the ORIGINAL price,
            # never None, so the `if adjusted_price is None:` refusal
            # branch at the dispatcher's SL/TP placement callers (AC4 of
            # #424) could never fire through this path. An unvalidated SL
            # price would either be rejected by Binance (-4131/-2021,
            # leaving a naked position) or sit inside the safety floor and
            # trigger immediately. Return None so callers refuse to place
            # the order instead of proceeding blind.
            error_msg = f"Error validating PERCENT_PRICE for {symbol}: {e}"
            logger.error(error_msg, exc_info=True)
            return (False, None, error_msg)

    async def validate_price_within_percent_filter(
        self, symbol: str, price: float, order_type: str
    ) -> tuple[bool, str]:
        """Validate that order price is within PERCENT_PRICE filter limits.

        DEPRECATED: Use validate_and_adjust_price_for_percent_filter() instead for
        intelligent price adjustment.

        Args:
            symbol: Trading symbol
            price: Order price to validate
            order_type: Type of order (for logging)

        Returns:
            tuple: (is_valid, error_message)
                   (True, "") if valid
                   (False, "error description") if invalid
        """
        try:
            # Get current market price
            current_price = await self._get_current_price(symbol)

            # Get PERCENT_PRICE filter
            filter_info = self.get_percent_price_filter(symbol)
            multiplier_up = float(filter_info["multiplierUp"])
            multiplier_down = float(filter_info["multiplierDown"])

            # Calculate allowed price range
            max_price = current_price * multiplier_up
            min_price = current_price * multiplier_down

            # Calculate deviation percentage
            deviation_pct = ((price - current_price) / current_price) * 100

            # Validate
            if price < min_price or price > max_price:
                error_msg = (
                    f"PERCENT_PRICE filter violation for {symbol} {order_type} order: "
                    f"Order price ${price:.2f} is {deviation_pct:+.2f}% from market ${current_price:.2f}. "
                    f"Allowed range: ${min_price:.2f} to ${max_price:.2f} "
                    f"({(multiplier_down - 1) * 100:+.1f}% to {(multiplier_up - 1) * 100:+.1f}%). "
                    f"This order would be rejected by Binance with error -4131."
                )
                logger.error(error_msg)
                return (False, error_msg)

            # Log successful validation
            logger.info(
                f"✓ PERCENT_PRICE validation passed for {symbol} {order_type}: "
                f"${price:.2f} is {deviation_pct:+.2f}% from market ${current_price:.2f} "
                f"(allowed: {(multiplier_down - 1) * 100:+.1f}% to {(multiplier_up - 1) * 100:+.1f}%)"
            )
            return (True, "")

        except Exception as e:
            # #600: was "return (True, '')" — fail-open. All three callers
            # (limit / stop-limit / take-profit-limit order placement) do
            # `if not is_valid: raise ValueError(error_msg)`, so failing
            # open here silently let orders through with an unvalidated
            # price. Fail CLOSED instead.
            error_msg = f"Error validating PERCENT_PRICE for {symbol}: {e}"
            logger.error(error_msg, exc_info=True)
            return (False, error_msg)

    def calculate_min_order_amount(
        self,
        symbol: str,
        current_price: float | None = None,
        margin: float | None = None,
    ) -> float:
        """The smallest valid quantity (the shared :func:`minimum_quantity`).

        ``margin`` is the volatility-derived safety margin over MIN_NOTIONAL; ``FALLBACK_MARGIN`` when
        the caller has none.
        """
        try:
            min_info = self.get_min_order_amount(symbol)
            if current_price is None:
                return float(min_info["min_qty"])
            return minimum_quantity(
                price=current_price,
                step=min_info["step_size"],
                min_qty=min_info["min_qty"],
                min_notional=min_info["min_notional"],
                margin=FALLBACK_MARGIN if margin is None else margin,
            )
        except Exception as e:
            logger.warning(f"Error calculating min order amount for {symbol}: {e}")
            return 0.001  # Fallback to safe default

    async def get_recent_closes(self, symbol: str, limit: int = 60) -> list[float]:
        """Closing prices of the last ``limit`` one-minute candles (oldest first)."""
        if not self.initialized:
            await self.initialize()
        if self.client is None:
            raise RuntimeError("Binance Futures client not initialized")
        rows = await asyncio.to_thread(
            self.client.futures_klines, symbol=symbol, interval="1m", limit=limit
        )
        return [float(row[4]) for row in rows]

    async def get_commission_rate(self, symbol: str) -> tuple[float, float, bool]:
        """``(maker, taker, fee_burn)``: the account's commission rate for a symbol.

        ``fee_burn`` is True when the account pays fees in BNB (a discount applies).
        """
        if not self.initialized:
            await self.initialize()
        if self.client is None:
            raise RuntimeError("Binance Futures client not initialized")
        rate = await asyncio.to_thread(
            self.client.futures_commission_rate, symbol=symbol
        )
        try:
            burn = await asyncio.to_thread(self.client.futures_v1_get_fee_burn)
            fee_burn = str(burn.get("feeBurn")).lower() == "true"
        except Exception as exc:
            logger.warning("Could not read the fee-burn setting: %s", exc)
            fee_burn = False
        return (
            float(rate["makerCommissionRate"]),
            float(rate["takerCommissionRate"]),
            fee_burn,
        )

    async def get_symbol_min_notional(self, symbol: str) -> dict[str, Any]:
        """
        Get MIN_NOTIONAL and calculate minimum quantity at current price.

        Returns dict with:
        - min_notional: Minimum notional value
        - current_price: Current mark price
        - min_quantity: Minimum quantity needed at current price
        - notional_value: Actual notional value with min_quantity
        """
        if not self.initialized:
            await self.initialize()

        min_info = self.get_min_order_amount(symbol)
        current_price = await self._get_current_price(symbol)
        min_quantity = self.calculate_min_order_amount(symbol, current_price)

        result = {
            "symbol": symbol,
            "min_notional": min_info["min_notional"],
            "current_price": current_price,
            "min_quantity": min_quantity,
            "notional_value": min_quantity * current_price,
        }

        logger.info(
            f"MIN_NOTIONAL info for {symbol}: "
            f"${result['min_notional']:.2f} = "
            f"{result['min_quantity']:.6f} qty × ${result['current_price']:.2f}"
        )

        return result

    def _format_quantity(self, symbol: str, quantity: float) -> str:
        """Format quantity according to symbol precision"""
        if symbol not in (getattr(self, "symbol_info", None) or {}):
            return str(quantity)

        # Find LOT_SIZE filter
        lot_size_filter = next(
            (
                f
                for f in self.symbol_info[symbol]["filters"]
                if f["filterType"] == "LOT_SIZE"
            ),
            None,
        )

        if lot_size_filter:
            step_size = float(lot_size_filter["stepSize"])
            precision = len(str(step_size).split(".")[-1].rstrip("0"))
            return f"{quantity:.{precision}f}"

        return str(quantity)

    def _format_price(self, symbol: str, price: float) -> str:
        """Format price according to symbol precision"""
        if symbol not in self.symbol_info:
            return str(price)

        # Find PRICE_FILTER
        price_filter = next(
            (
                f
                for f in self.symbol_info[symbol]["filters"]
                if f["filterType"] == "PRICE_FILTER"
            ),
            None,
        )

        if price_filter:
            tick_size = float(price_filter["tickSize"])
            precision = len(str(tick_size).split(".")[-1].rstrip("0"))
            return f"{price:.{precision}f}"

        return str(price)

    def _format_execution_result(
        self, result: dict[str, Any], order: TradeOrder
    ) -> dict[str, Any]:
        """Format the execution result"""
        fills = result.get("fills", [])
        total_quote_qty = sum(float(fill["quoteQty"]) for fill in fills)
        total_qty = sum(float(fill["qty"]) for fill in fills)

        order_id = result.get("orderId") or result.get("algoId")
        status = result.get("status") or result.get("algoStatus", "NEW")
        order_type = result.get("type") or result.get("orderType")
        # #650: record whether the exchange id is an algo id (POST
        # /fapi/v1/algoOrder answers with ``algoId``; standard orders never
        # carry it) so the OCO surviving-leg cancel routes to the matching
        # endpoint instead of guessing.
        is_algo_order = bool(result.get("_is_algo_order", "algoId" in result))

        # #501: derive the true fill price for MARKET orders.
        # A Binance FUTURES MARKET response returns price="0.00000000" and carries
        # the real fill in fills[] (or cumQuote/executedQty). Using result["price"]
        # here collapses fill_price to 0, so the dispatcher falls back to the
        # unvalidated signal.current_price as the SL/TP reference anchor and every
        # protective order is computed off a possibly-stale number.
        # Precedence (most authoritative first):
        #   1. VWAP from fills[]              = total_quote_qty / total_qty
        #   2. cumQuote / executedQty         (same VWAP when fills[] is absent)
        #   3. avgPrice                       (Binance's own average fill)
        #   4. price / triggerPrice           (LIMIT / stop legs — unchanged, AC4)
        fill_price = self._resolve_fill_price(
            result, total_quote_qty=total_quote_qty, total_qty=total_qty
        )

        return {
            "order_id": str(order_id) if order_id else None,
            "status": status,
            "is_algo_order": is_algo_order,
            "side": result.get("side"),
            "type": order_type,
            "amount": total_qty or order.amount,
            # exchange-reported executed quantity (None when the response carries none)
            "executed_qty": result.get("executedQty"),
            "fill_price": fill_price,
            "total_value": total_quote_qty,
            "fees": self._calculate_fees(fills),
            "fee_asset": self._resolve_fee_asset(fills),
            # #529: realized PnL sourced from userTrades (see _enrich_fill_audit);
            # None when unavailable so the audit consumer can distinguish
            # "unknown" from a genuine zero.
            "pnl": result.get("pnl"),
            "timestamp": result.get("transactTime"),
            "simulated": False,
            "fills": fills,
            "original_order": order.model_dump(),
        }

    @staticmethod
    def _resolve_fill_price(
        result: dict[str, Any],
        *,
        total_quote_qty: float,
        total_qty: float,
    ) -> float | None:
        """Resolve the effective fill price for an execution result (#501).

        For MARKET orders Binance returns ``price="0.00000000"`` and reports the
        real fill in ``fills[]`` / ``cumQuote``+``executedQty``. Prefer the
        volume-weighted average fill; fall back to Binance's ``avgPrice``; and
        only then to ``price``/``triggerPrice`` for LIMIT and stop legs whose
        ``price`` field is legitimately populated (AC4 — no LIMIT regression).
        """

        def _pos(val: Any) -> float | None:
            try:
                f = float(val)
            except (ValueError, TypeError):
                return None
            return f if f > 0 else None

        # 1. VWAP from aggregated fills[].
        if total_qty > 0 and total_quote_qty > 0:
            return total_quote_qty / total_qty

        # 2. cumQuote / executedQty (VWAP when fills[] is absent but totals are on
        #    the top-level response).
        cum_quote = _pos(result.get("cumQuote"))
        executed_qty = _pos(result.get("executedQty"))
        if cum_quote is not None and executed_qty is not None:
            return cum_quote / executed_qty

        # 3. Binance's own average fill price.
        avg_price = _pos(result.get("avgPrice"))
        if avg_price is not None:
            return avg_price

        # 4. LIMIT / stop legs: price / triggerPrice (legacy behavior, unchanged).
        price = _pos(result.get("price"))
        if price is not None:
            return price
        return _pos(result.get("triggerPrice"))

    def _format_error_result(self, error: str, order: TradeOrder) -> dict[str, Any]:
        """Format error result"""
        return {
            "order_id": None,
            "status": "failed",
            "error": error,
            "timestamp": int(time.time() * 1000),
            "simulated": False,
            "original_order": order.model_dump(),
        }

    def _calculate_fees(self, fills: list[dict[str, Any]]) -> float:
        """Calculate total fees from fills"""
        total_fees: float = 0.0
        for fill in fills:
            if "commission" in fill:
                total_fees += float(fill["commission"])
        return total_fees

    @staticmethod
    def _resolve_fee_asset(fills: list[dict[str, Any]]) -> str | None:
        """Return the commission asset from the first fill that reports one."""
        for fill in fills:
            asset = fill.get("commissionAsset")
            if asset:
                return str(asset)
        return None

    async def _enrich_fill_audit(
        self, result: dict[str, Any], order: TradeOrder | None
    ) -> None:
        """#529: Backfill exchange-sourced fill audit fields on a FILLED order.

        Binance USDⓈ-M Futures ``futures_create_order`` responses do NOT carry
        the per-trade ``fills[]`` array that Spot returns, so ``commission``,
        ``commissionAsset`` and ``realizedPnl`` are unavailable at the moment the
        ``execution.events`` fill event is emitted. Without them every live
        futures fill records ``fee=0`` / no ``fee_asset`` / ``pnl=null`` in the
        trade audit trail.

        This helper fetches the order's trades from ``GET /fapi/v1/userTrades``
        (``futures_account_trades``), folds them into ``result['fills']`` so the
        existing fee / fill-price helpers resolve real values, and sets
        ``result['pnl']`` from the summed ``realizedPnl``.

        Best-effort by contract: the order has already executed on the exchange,
        so any failure here is swallowed (logged at warning) and leaves
        ``result`` untouched — audit enrichment must never raise into the trade
        path (``execute`` would otherwise convert a genuine fill into an error
        result).
        """
        if not isinstance(result, dict):
            return

        # Only FILLED / PARTIALLY_FILLED orders have trades to fetch. Protective
        # legs (status NEW) and rejections have nothing to enrich.
        status = str(result.get("status") or result.get("algoStatus") or "").upper()
        if status not in ("FILLED", "PARTIALLY_FILLED"):
            return

        # Respect any per-trade detail the response already carried (spot-shaped
        # testnet payloads, the simulator, or a future API change).
        existing_fills = result.get("fills")
        if isinstance(existing_fills, list) and existing_fills:
            return

        order_id = result.get("orderId") or result.get("algoId")
        symbol = result.get("symbol") or (order.symbol if order else None)
        if not order_id or not symbol or self.client is None:
            return

        try:
            order_id_int = int(order_id)
        except (TypeError, ValueError):
            # Non-numeric ids (algo orders) aren't queryable via userTrades.
            return

        try:
            loop = asyncio.get_event_loop()
            trades = await loop.run_in_executor(
                None,
                lambda: self.client.futures_account_trades(  # type: ignore[union-attr]
                    symbol=symbol, orderId=order_id_int
                ),
            )
        except Exception:
            logger.warning(
                "fill-audit: userTrades fetch failed for %s order %s; emitting "
                "fill event without exchange-sourced fee/pnl",
                symbol,
                order_id,
                exc_info=True,
            )
            return

        if not isinstance(trades, list) or not trades:
            return

        synthetic_fills: list[dict[str, Any]] = []
        realized_pnl = 0.0
        saw_pnl = False
        for trade in trades:
            if not isinstance(trade, dict):
                continue
            price = trade.get("price")
            qty = trade.get("qty")
            if price is None or qty is None:
                continue
            quote_qty = trade.get("quoteQty")
            if quote_qty is None:
                try:
                    quote_qty = str(float(price) * float(qty))
                except (TypeError, ValueError):
                    continue
            # Keep the shape compatible with _format_execution_result /
            # _calculate_fees / _resolve_fee_asset. Commission keys are only
            # included when present so the fee summation never sees ``None``.
            fill_entry: dict[str, Any] = {
                "price": price,
                "qty": qty,
                "quoteQty": quote_qty,
                "tradeId": trade.get("id"),
            }
            commission = trade.get("commission")
            if commission is not None:
                fill_entry["commission"] = commission
            commission_asset = trade.get("commissionAsset")
            if commission_asset is not None:
                fill_entry["commissionAsset"] = commission_asset
            synthetic_fills.append(fill_entry)

            realized = trade.get("realizedPnl")
            if realized is not None:
                try:
                    realized_pnl += float(realized)
                    saw_pnl = True
                except (TypeError, ValueError):
                    pass

        if synthetic_fills:
            result["fills"] = synthetic_fills
        if saw_pnl:
            result["pnl"] = realized_pnl

    async def fetch_user_trades_since(
        self, symbol: str, start_ms: int, end_ms: int | None = None
    ) -> list[dict[str, Any]]:
        """#831: the account's futures trades on ``symbol`` from ``start_ms``.

        Read-only (``GET /fapi/v1/userTrades``), walked in the API's 7-day / 1000-row
        limits and de-duplicated by trade id. Raises when the client is missing or
        the range starts before the exchange's trade-history retention, so the
        caller records the gap instead of a partial history.
        """
        if self.client is None:
            raise RuntimeError("Binance client not initialized")
        now_ms = int(time.time() * 1000)
        if now_ms - start_ms > _USER_TRADES_RETENTION_MS:
            raise ValueError(
                f"userTrades range starts {start_ms}, beyond the exchange's "
                "trade-history retention"
            )
        return await self._walk_time_windows(
            self.client.futures_account_trades,
            symbol,
            start_ms,
            end_ms,
            id_key="id",
            time_key="time",
            label="userTrades",
        )

    async def fetch_all_orders_since(
        self, symbol: str, start_ms: int, end_ms: int | None = None
    ) -> list[dict[str, Any]]:
        """#833: the account's futures orders on ``symbol`` created from ``start_ms``.

        Read-only (``GET /fapi/v1/allOrders``), walked like
        :meth:`fetch_user_trades_since` and de-duplicated by order id. Binance does
        not return cancelled/expired orders without a fill once they are older than
        3 days; filled orders, which carry the ``clientOrderId`` of every fill, are
        returned.
        """
        if self.client is None:
            raise RuntimeError("Binance client not initialized")
        now_ms = int(time.time() * 1000)
        if now_ms - start_ms > _USER_TRADES_RETENTION_MS:
            raise ValueError(
                f"allOrders range starts {start_ms}, beyond the exchange's "
                "order-history retention"
            )
        return await self._walk_time_windows(
            self.client.futures_get_all_orders,
            symbol,
            start_ms,
            end_ms,
            id_key="orderId",
            time_key="time",
            label="allOrders",
        )

    async def _walk_time_windows(
        self,
        call: Any,
        symbol: str,
        start_ms: int,
        end_ms: int | None,
        *,
        id_key: str,
        time_key: str,
        label: str,
    ) -> list[dict[str, Any]]:
        """Walk ``[start_ms, end_ms]`` in 7-day windows and full pages; unique rows by ``id_key``."""
        now_ms = int(time.time() * 1000)
        end_ms = now_ms if end_ms is None else min(end_ms, now_ms)
        loop = asyncio.get_event_loop()
        rows: dict[Any, dict[str, Any]] = {}
        window_start = start_ms
        while window_start <= end_ms:
            window_end = min(window_start + _USER_TRADES_WINDOW_MS - 1, end_ms)
            page_start = window_start
            while True:
                page = await loop.run_in_executor(
                    None,
                    functools.partial(
                        call,
                        symbol=symbol,
                        startTime=page_start,
                        endTime=window_end,
                        limit=_USER_TRADES_PAGE_LIMIT,
                    ),
                )
                if not isinstance(page, list):
                    raise RuntimeError(f"unexpected {label} payload for {symbol}")
                for row in page:
                    if isinstance(row, dict):
                        rows[row.get(id_key)] = row
                if len(page) < _USER_TRADES_PAGE_LIMIT:
                    break
                last_ms = max(int(r.get(time_key, page_start)) for r in page)
                if last_ms <= page_start:
                    # A full page inside one millisecond: cannot page further.
                    raise RuntimeError(
                        f"{label} page for {symbol} cannot advance past {last_ms}"
                    )
                page_start = last_ms
            window_start = window_end + 1
        return sorted(
            rows.values(),
            key=lambda r: (int(r.get(time_key, 0)), r.get(id_key) or 0),
        )

    async def get_account_info(self) -> dict[str, Any]:
        """Get account information"""
        if not self.initialized:
            await self.initialize()

        try:
            if self.client is None:
                raise RuntimeError("Binance Futures client not initialized")
            # #564: offload sync REST call to a thread — see get_position_info
            # for rationale.
            account_info = await asyncio.to_thread(self.client.futures_account)
            return {
                "maker_commission": account_info.get("makerCommission"),
                "taker_commission": account_info.get("takerCommission"),
                "buyer_commission": account_info.get("buyerCommission"),
                "seller_commission": account_info.get("sellerCommission"),
                "can_trade": account_info.get("canTrade"),
                "can_withdraw": account_info.get("canWithdraw"),
                "can_deposit": account_info.get("canDeposit"),
                "total_wallet_balance": account_info.get("totalWalletBalance"),
                "total_margin_balance": account_info.get("totalMarginBalance"),
                "available_balance": account_info.get("availableBalance"),
                "total_unrealized_profit": account_info.get("totalUnrealizedProfit"),
                "assets": account_info.get("assets", []),
            }
        except Exception as e:
            logger.error(f"Failed to get account info: {e}")
            raise

    async def get_symbol_price(self, symbol: str) -> float:
        """Get current symbol price"""
        if not self.initialized:
            await self.initialize()

        try:
            if self.client is None:
                raise RuntimeError("Binance Futures client not initialized")
            # #564: offload sync REST call to a thread — see get_position_info
            # for rationale.
            ticker = await asyncio.to_thread(
                self.client.futures_symbol_ticker, symbol=symbol
            )
            return float(ticker["price"])
        except Exception as e:
            logger.error(f"Failed to get price for {symbol}: {e}")
            raise

    async def get_price(self, symbol: str) -> float:
        """Get current price for a symbol"""
        return await self.get_symbol_price(symbol)

    async def get_best_entry_price(self, symbol: str, side: str) -> float:
        if not self.initialized:
            await self.initialize()
        if self.client is None:
            raise RuntimeError("Binance Futures client not initialized")
        book = await asyncio.to_thread(
            self.client.futures_order_book, symbol=symbol, limit=5
        )
        levels = book.get("bids" if side == "buy" else "asks") or []
        if not levels:
            raise RuntimeError(f"No order-book price available for {symbol}")
        return float(levels[0][0])

    async def cancel_order(self, symbol: str, order_id: int) -> dict[str, Any]:
        """Cancel an existing order

        Falls back to Algo Order API for cancellation when standard order endpoint
        returns -2011 or -4132 errors (indicating the order is an Algo Order).
        """
        if not self.initialized:
            await self.initialize()

        try:
            if self.client is None:
                raise RuntimeError("Binance Futures client not initialized")

            try:
                # #564: offload sync REST call to a thread — see
                # get_position_info for rationale. Cancellation is called
                # per divergent position from NakedPositionRemediator.
                result = await asyncio.to_thread(
                    self.client.futures_cancel_order,
                    symbol=symbol,
                    orderId=order_id,
                )
                canceled_order_id = result.get("orderId")
                status = result.get("status")
            except BinanceAPIException as e:
                # -2011: Unknown order sent (happens if we try to cancel an algo order via normal endpoint)
                if e.code in [-2011, -4132]:
                    logger.info(
                        f"Order {order_id} not found as standard order, attempting algo order cancellation"
                    )
                    result = await asyncio.to_thread(
                        self.client._request_futures_api,
                        "delete",
                        "algoOrder",
                        signed=True,
                        params={"symbol": symbol, "algoId": order_id},
                    )
                    canceled_order_id = result.get("algoId")
                    status = "CANCELED"
                else:
                    raise

            return {
                "order_id": canceled_order_id,
                "status": status,
                "symbol": result.get("symbol", symbol),
                "timestamp": int(time.time() * 1000),
            }
        except Exception as e:
            logger.error(f"Failed to cancel order {order_id}: {e}")
            raise

    async def cancel_algo_order(
        self, symbol: str, algo_id: int | str
    ) -> dict[str, Any]:
        """Cancel an algo order (conditional closePosition SL/TP) by ``algoId``.

        Binance Futures keeps algo orders in a list disjoint from ``/openOrders``
        (see ``get_open_algo_orders`` / #483). They must be cancelled with
        ``algoId`` against the Algo Order DELETE endpoint, NOT ``orderId`` against
        ``/order`` — the latter returns ``APIError(-1102)``. The orphan-scan
        already knows an order is an algo order at scan time (#490), so callers
        route here directly instead of round-tripping through ``cancel_order``.

        Uses ``force_params=True`` + ``data=``, mirroring the proven
        ``OCOManager.cancel_oco_pair`` path (#334). python-binance's ``_request``
        only forwards DELETE params as a query string under ``force_params=True``;
        passing ``params=`` (without ``data=``) raises ``KeyError('data')`` inside
        ``_get_request_kwargs`` — observed in production on v1.2.17-r147 (#490).
        """
        if not self.initialized:
            await self.initialize()

        if self.client is None:
            raise RuntimeError("Binance Futures client not initialized")

        # #564: offload sync REST call to a thread — see get_position_info
        # for rationale. This is the primary cancel path NakedPositionRemediator
        # uses to re-arm SL/TP per divergent position, up to 17+ in an incident.
        result = await asyncio.to_thread(
            self.client._request_futures_api,
            "delete",
            "algoOrder",
            signed=True,
            force_params=True,
            data={"symbol": symbol, "algoId": algo_id},
        )
        result = result or {}
        return {
            "order_id": result.get("algoId", algo_id),
            "status": "CANCELED",
            "symbol": result.get("symbol", symbol),
            "timestamp": int(time.time() * 1000),
        }

    async def get_order_status(self, symbol: str, order_id: int) -> dict[str, Any]:
        """Get order status"""
        if not self.initialized:
            await self.initialize()

        try:
            if self.client is None:
                raise RuntimeError("Binance Futures client not initialized")

            try:
                # #564: offload sync REST call to a thread — see
                # get_position_info for rationale. Called per order by the
                # OCO monitor's background polling loop.
                order = await asyncio.to_thread(
                    self.client.futures_get_order, symbol=symbol, orderId=order_id
                )
                order_id_resp = order.get("orderId")
            except BinanceAPIException as e:
                if e.code in [-2011, -4132]:
                    # Search in open algo orders
                    algo_orders = await self.get_open_algo_orders(symbol=symbol)
                    found_algo = next(
                        (
                            o
                            for o in algo_orders
                            if str(o.get("algoId")) == str(order_id)
                        ),
                        None,
                    )

                    if found_algo:
                        order = found_algo
                        order_id_resp = order.get("algoId")
                    else:
                        raise BinanceAPIException(e.response, e.status_code, e.message)
                else:
                    raise

            return {
                "order_id": order_id_resp,
                "status": order.get("status") or order.get("algoStatus"),
                "side": order.get("side"),
                "type": order.get("type") or order.get("orderType"),
                "quantity": order.get("origQty") or order.get("quantity"),
                "price": order.get("price"),
                "executed_qty": order.get("executedQty", 0),
                # USDM futures names these cumQuote and avgPrice (cummulativeQuoteQty is the spot name)
                "cummulative_quote_qty": order.get("cummulativeQuoteQty")
                or order.get("cumQuote")
                or 0,
                "avg_price": order.get("avgPrice"),
                "time": order.get("time") or order.get("createTime"),
                "update_time": order.get("updateTime"),
            }
        except Exception as e:
            logger.error(f"Failed to get order status for {order_id}: {e}")
            raise

    async def get_order_by_client_id(
        self, symbol: str, client_order_id: str
    ) -> dict[str, Any] | None:
        """Look an order up by the client id it was submitted with (tradeengine#915).

        Returns ``None`` only when the exchange answers -2013 (no such order); any other failure raises, so
        a caller never mistakes an outage for "never submitted".
        """
        if not self.initialized:
            await self.initialize()
        if self.client is None:
            raise RuntimeError("Binance Futures client not initialized")
        try:
            order = await asyncio.to_thread(
                self.client.futures_get_order,
                symbol=symbol,
                origClientOrderId=client_order_id,
            )
        except BinanceAPIException as exc:
            if exc.code == -2013:
                return None
            raise
        found: dict[str, Any] = {
            "order_id": order.get("orderId"),
            "status": order.get("status"),
            "side": order.get("side"),
            "type": order.get("type"),
            "quantity": order.get("origQty"),
            "price": order.get("price"),
            "executed_qty": order.get("executedQty", 0),
            # USDM futures names these cumQuote and avgPrice (cummulativeQuoteQty is the spot name)
            "cummulative_quote_qty": order.get("cummulativeQuoteQty")
            or order.get("cumQuote")
            or 0,
            "avg_price": order.get("avgPrice"),
            "update_time": order.get("updateTime"),
        }
        # #1009: the order reply has no fee; the exit's booking needs it, so read it from the trades (best effort)
        probe: dict[str, Any] = {
            "orderId": order.get("orderId"),
            "status": order.get("status"),
            "symbol": symbol,
        }
        await self._enrich_fill_audit(probe, None)
        fills = probe.get("fills") or []
        assets = {str(f.get("commissionAsset") or "") for f in fills}
        # #1015/#1022: the fee is booked on executedQty, so it is kept only when the trades add up to it. More:
        # fills landed between the order read and the trades read. Less: trades are missing.
        # shortcut: drop, not pro rata (a trade cannot be split from the fee alone). The exit_now booking then
        # stores a null exit fee and ``exit_fee_unknown`` on the row (#1019).
        trades_qty: float | str = "unreadable"
        problem = None
        try:
            trades_qty = sum(float(f.get("qty") or 0) for f in fills)
            executed = float(order.get("executedQty") or 0)
            if trades_qty > executed * (1 + 1e-9) + 1e-12:
                problem = "trades exceed the executed quantity"
            elif trades_qty < executed * (1 - 1e-9) - 1e-12:
                problem = "trades do not cover the executed quantity"
            elif any("commission" not in f for f in fills):
                problem = "a trade has no commission"
        except (TypeError, ValueError):
            problem = "quantity unreadable"
        if fills and problem:  # no trades at all: nothing was dropped
            logger.warning(
                "Order fee dropped, %s: symbol=%s order_id=%s trades_qty=%s executed_qty=%s",
                problem,
                symbol,
                order.get("orderId"),
                trades_qty,
                order.get("executedQty"),
            )
        if problem:
            fills = []
        if fills and len(assets) == 1 and "" not in assets:
            found["commission"] = self._calculate_fees(fills)
            found["commission_asset"] = next(iter(assets))
            found["trade_id"] = fills[-1].get("tradeId")
        return found

    async def get_position_info(self) -> list[dict[str, Any]]:
        """Get position information"""
        if not self.initialized:
            await self.initialize()

        try:
            await self._wait_for_nonessential_poll()
            if self.client is None:
                raise RuntimeError("Binance Futures client not initialized")
            # #565: offload sync REST call to a thread so the event loop stays
            # responsive (this is called from PositionReconciler's background
            # task, potentially at boot with the liveness probe running
            # concurrently).
            positions = await asyncio.to_thread(
                self.client.futures_position_information
            )
            await self._capture_rate_limit_response()
            # Type cast to satisfy mypy
            return list(positions) if positions else []
        except Exception as e:
            self._record_rate_limit_error(e)
            logger.error(f"Failed to get position info: {e}")
            raise

    async def get_open_algo_orders(
        self, symbol: str | None = None
    ) -> list[dict[str, Any]]:
        """Get all open algo orders for a symbol or the entire account"""
        if not self.initialized:
            await self.initialize()

        try:
            await self._wait_for_nonessential_poll()
            if self.client is None:
                raise RuntimeError("Binance Futures client not initialized")

            params = {}
            if symbol:
                params["symbol"] = symbol

            # #565: offload sync REST call to a thread — see get_position_info
            # for rationale. This is invoked once per unique symbol (up to 17+
            # in a naked-position incident) from PositionReconciler's
            # background task; serial-but-blocking calls here are what froze
            # the event loop and caused the liveness-probe crash loop.
            orders = await asyncio.to_thread(
                self.client._request_futures_api,
                "get",
                "openAlgoOrders",
                signed=True,
                data=params,
            )
            await self._capture_rate_limit_response()
            return _checked_order_list(orders, "openAlgoOrders")
        except Exception as e:
            self._record_rate_limit_error(e)
            # #600: was "return []" — indistinguishable from "genuinely zero
            # open algo orders", which let check_algo_order_limits() compute
            # open_count=0 and pass every guard during an API outage. Raise
            # instead (same pattern as get_position_info above) so the
            # caller's own try/except can fail closed.
            logger.error(f"Failed to get open algo orders: {e}")
            raise

    async def get_open_orders(self, symbol: str | None = None) -> list[dict[str, Any]]:
        """Get standard open orders with their type and hedge-mode side."""
        if not self.initialized:
            await self.initialize()
        if self.client is None:
            raise RuntimeError("Binance Futures client not initialized")
        await self._wait_for_nonessential_poll()
        try:
            orders = await asyncio.to_thread(
                self.client.futures_get_open_orders, symbol=symbol
            )
            await self._capture_rate_limit_response()
            return list(_checked_order_list(orders, "openOrders"))
        except Exception as error:
            self._record_rate_limit_error(error)
            raise

    async def get_all_open_orders(self, symbol: str | None = None) -> set[str]:
        """Combine standard and algo open orders into a single set of IDs

        This is a helper for OCO monitoring to ensure we see all types of orders.

        #601: was "except Exception: return set()" (and "if self.client is
        None: return set()") — both indistinguishable from "genuinely zero
        open orders", which let position_health_guard's _binance_ids_for
        treat a transient Binance 5xx as "sl_present=False, tp_present=False"
        for every position simultaneously, producing a mass stale_order_id
        divergence that naked_position_remediator's arm_or_flatten mode
        could act on across the whole book. Raise instead (same pattern as
        get_position_info and get_open_algo_orders above) so callers' own
        try/except can fail closed via the existing binance_ids-is-None
        branch.
        """
        if not self.initialized:
            await self.initialize()

        try:
            await self._wait_for_nonessential_poll()
            if self.client is None:
                raise RuntimeError("Binance Futures client not initialized")

            # 1. Get standard open orders
            # #564: offload sync REST call to a thread — see
            # get_position_info for rationale. Called by OCO monitoring's
            # periodic background loop.
            std_orders = await asyncio.to_thread(
                self.client.futures_get_open_orders, symbol=symbol
            )
            await self._capture_rate_limit_response()
            order_ids = {
                str(o["orderId"]) for o in _checked_order_list(std_orders, "openOrders")
            }

            # 2. Get algo open orders. #601: get_open_algo_orders (fixed by
            # #600) now raises on its own failure instead of returning [];
            # letting that propagate here (rather than swallowing it below)
            # ensures an algo-endpoint-only outage is reported as
            # "verification unavailable" rather than silently presented as
            # "standard orders only, no algo orders exist" (failure mode B).
            algo_orders = await self.get_open_algo_orders(symbol=symbol)
            for o in algo_orders:
                if "algoId" in o:
                    order_ids.add(str(o["algoId"]))

            return order_ids
        except Exception as e:
            self._record_rate_limit_error(e)
            logger.error(f"Failed to get all open orders: {e}")
            raise

    async def verify_hedge_mode(self) -> dict[str, Any]:
        """Verify if hedge mode is enabled on Binance Futures account

        Returns:
            dict with hedge_mode_enabled flag and position mode status
        """
        if not self.initialized:
            await self.initialize()

        try:
            if self.client is None:
                raise RuntimeError("Binance Futures client not initialized")

            # #566: offload sync REST call to a thread — see get_position_info
            # for rationale (#565). PositionReconciler now calls this once per
            # reconciliation cycle, so it must not block the event loop.
            position_mode = await asyncio.to_thread(
                self.client.futures_get_position_mode
            )

            hedge_mode_enabled = position_mode.get("dualSidePosition", False)

            return {
                "hedge_mode_enabled": hedge_mode_enabled,
                "position_mode": "hedge" if hedge_mode_enabled else "one-way",
                "dual_side_position": hedge_mode_enabled,
                "raw_response": position_mode,
            }
        except Exception as e:
            logger.error(f"Failed to verify hedge mode: {e}")
            return {
                "hedge_mode_enabled": False,
                "position_mode": "unknown",
                "error": str(e),
            }

    async def close(self) -> None:
        """Close the Binance Futures client"""
        # UMFutures client doesn't have a close method like AsyncClient
        if self.rate_monitor:
            await self.rate_monitor.stop()
        logger.info("Binance Futures client connection closed")


# Global Binance Futures exchange instance
binance_futures_exchange = BinanceFuturesExchange()
