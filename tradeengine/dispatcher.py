import asyncio
import functools
import hashlib
import logging
import math
import os
import time
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime
from decimal import ROUND_DOWN, ROUND_UP, Decimal
from typing import Any, Literal

from opentelemetry import trace
from petrosa_contracts import Signal, TimeInForce
from prometheus_client import Counter, Histogram

from contracts.order import OrderSide, OrderStatus, OrderType, TradeOrder
from shared.audit import audit_logger
from shared.config import Settings, settings
from shared.constants import (
    OCO_CANCEL_RETRY_ATTEMPTS,
    OCO_CANCEL_RETRY_BACKOFF_MULTIPLIER,
    OCO_CANCEL_RETRY_BASE_DELAY,
    OCO_CANCEL_RETRY_MAX_DELAY,
    POSITION_MODE,
    SUPPORTED_SYMBOLS,
    TE_EXCHANGE_TRUTH_STORE_ENABLED,
    UTC,
)
from shared.distributed_lock import (
    LockHeldError,
    LockUnavailableError,
    distributed_lock_manager,
)
from shared.fees import fills_fee_problem
from shared.logger import get_logger
from shared.position_identity import known_strategy
from tradeengine import pending_entries as pending_entries_module
from tradeengine.commission_rates import commission_rates
from tradeengine.entry_fills import EntryFillAggregator
from tradeengine.exchange_truth_store import ExchangeTruthStore, UserDataStreamConsumer
from tradeengine.execution_observability import TradeExecutionObservability
from tradeengine.external_close_fills import note_leg_exit
from tradeengine.hedge_netting import (
    decide as decide_hedge_netting,
    offset_notional,
)
from tradeengine.leverage_bound_guard import LeverageBoundGuard
from tradeengine.leverage_manager import LeverageManager
from tradeengine.maker_entry import MakerEntryExecutor
from tradeengine.manual_halt import is_manual_halt_active
from tradeengine.metrics import (
    TradingIdleTracker,
    atomic_rollback_failed_total,
    close_qty_clamped_total,
    dispatcher_thrash_circuit_open_total,
    leverage_change_failures_total,
    leverage_mismatch,
    maker_entry_post_only_rejection_total,
    maker_entry_unfilled_total,
    margin_shortfall_usd_total,
    netting_saved_fee_estimate_total,
    oco_cancel_retry_exhausted_total,
    oco_exit_pnl_unknown_total,
    oco_pair_age_seconds,
    order_execution_latency_seconds,
    order_failures_total,
    order_placement_skipped_total,
    orders_executed_by_type,
    orders_total,
    otel_oco_pair_age_seconds,
    otel_orders_total,
    otel_signal_outcomes_total,
    risk_at_stop_total,
    risk_checks_total,
    risk_rejections_total,
    set_residual_positions_count,
    signal_outcomes_total,
    signal_refusals_total,
    sizing_cap_total,
    strategy_close_blocked_no_exchange_position_total,
    unattributed_entry_fills_total,
)
from tradeengine.minimum_order import (
    FALLBACK_MARGIN,
    minimum_quantity,
    volatility_margin,
)
from tradeengine.order_manager import OrderManager
from tradeengine.position_manager import PositionManager
from tradeengine.protective_leg_mode import protective_leg_mode
from tradeengine.protective_legs import ProtectiveLegManager
from tradeengine.services.alert_publisher import alert_publisher
from tradeengine.services.cost_telemetry import (
    build_cost_fields,
    cost_signal_ratio,
    fill_cost_fields,
    planned_move_bp,
    record_fill_metrics,
)
from tradeengine.services.execution_event_publisher import (
    EventType as ExecutionEventType,
    execution_event_publisher,
)
from tradeengine.services.halt_suspected_detector import halt_suspected_detector
from tradeengine.services.heartbeat_monitor import HeartbeatMonitor
from tradeengine.signal_aggregator import SignalAggregator
from tradeengine.stop_floor import (
    order_stop_contract,
    stop_contract_tolerance,
    stop_floor,
    stop_moved_beyond_tolerance,
)
from tradeengine.strategy_position_manager import (
    exit_client_order_ids,
    strategy_position_manager,
)
from tradeengine.strategy_position_reconciler import (
    StrategyPositionReconciler,
    _has_matching_exchange_position,
)
from tradeengine.thrash_guard import ThrashCircuitBreaker


def _mixed_fee(field: str, by_asset: dict[str, float] | None) -> dict[str, Any]:
    """``{field: fee per asset}`` when an exit paid in several assets, else nothing (#977)."""
    return {field: dict(by_asset)} if by_asset and len(by_asset) > 1 else {}


def _mixed_fee_fields(by_asset: dict[str, float] | None) -> dict[str, Any]:
    """Event fields of a fee paid in several assets: ``fee`` is one part, not the whole (#977)."""
    fields = _mixed_fee("fee_by_asset", by_asset)
    return {**fields, "fee_status": "needs_conversion"} if fields else {}


# Prometheus metrics for signal flow tracking
signals_received = Counter(
    "tradeengine_signals_received_total",
    "Total signals received by the dispatcher",
    ["strategy", "symbol", "action"],
)

signals_processed = Counter(
    "tradeengine_signals_processed_total",
    "Total signals processed by the dispatcher",
    ["status", "action"],
)

orders_executed = Counter(
    "tradeengine_orders_executed_total",
    "Total orders executed",
    ["symbol", "side", "status"],
)

order_execution_time = Histogram(
    "tradeengine_order_execution_seconds",
    "Time taken to execute orders",
    ["symbol", "side"],
)

binance_api_calls = Counter(
    "tradeengine_binance_api_calls_total",
    "Total Binance API calls",
    ["operation", "status"],
)

signals_duplicate = Counter(
    "tradeengine_signals_duplicate_total",
    "Total duplicate signals detected and rejected",
    ["strategy", "symbol", "action"],
)

_RISK_OUTCOME_REASONS = frozenset(
    {
        "algo_order_limits",
        "absolute_position_size",
        "daily_loss_limits_exceeded",
        "insufficient_margin",
        "max_position_size_usd",
        "portfolio_exposure",
        "position_limits_exceeded",
        "position_size_pct",
        "probe_sizing_unavailable",
        "refresh_failure",
        "risk_budget_below_minimum",
        "risk_sizing_unavailable",
        "stop_contract_invalid",
        "stop_floor_unplaceable",
        "stop_risk_budget",
        "symbol_not_allowed",
    }
)


# Reason codes of a signal refused before it became an order. Each is a metric label
# (``skip_<code>``), so a code is a fixed name: details belong in the ``message`` field.
_SKIP_OUTCOME_REASONS = frozenset(
    {
        "accumulation_cooldown",
        "cio_enforcement_unauthorized_source",
        "confidence_below_threshold",
        "conflicting_signal_stronger",
        "llm_reasoning_missing",
        "llm_unavailable",
        "max_accumulations_reached",
        "ml_confidence_too_low",
        "ml_model_unavailable",
        "opposite_position_open",
        "same_direction_signal_exists",
        "same_direction_signal_stronger",
        "stop_contract_invalid",
        "unknown_strategy_mode",
    }
)
# The code before the colon in the reason of ``check_leverage_bound``.
_LEVERAGE_REASONS = frozenset(
    {
        "leverage_bound_exceeded",
        "leverage_bound_guard_error",
        "portfolio_leverage_cap_exceeded",
    }
)
_RISK_REJECTION_SOURCES = frozenset(
    {"risk_check", "balance", "whitelist", "leverage_bound"}
)


def _signal_outcome(result: dict[str, Any]) -> str:
    """Return one bounded terminal outcome for a dispatcher result."""
    status = str(result.get("status", "error"))
    if status in ("executed", "success"):
        execution_status = str(result.get("execution_result", {}).get("status", ""))
        if execution_status in {"error", "rollback_failed"}:
            return "order_error"
        if execution_status in {"rejected", "cancelled", "failed", "rolled_back"}:
            return "order_rejected"
        return "order_accepted"
    if status in ("exchange_failed", "risk_rejected"):
        execution_status = str(result.get("execution_result", {}).get("status", ""))
        return (
            "order_error"
            if execution_status in {"error", "rollback_failed"}
            else "order_rejected"
        )
    if status == "rejected":
        reason = str(result.get("reason", "other"))
        source = str(result.get("rejection_source", ""))
        if reason == "symbol_not_allowed":
            return "skip_symbol_not_allowed"
        if reason == "manual_halt":
            return "skip_halted"
        if source == "stale_signal":
            return "skip_stale"
        if source in {"risk_check", "balance", "whitelist"}:
            return (
                f"risk_rejected_{reason}"
                if reason in _RISK_OUTCOME_REASONS
                else "risk_rejected_other"
            )
        return f"skip_{reason}" if reason in _SKIP_OUTCOME_REASONS else "skip_other"
    if status in {"duplicate", "skipped_duplicate"}:
        return "skip_duplicate"
    if status == "hold":
        return "skip_hold"
    if status == "aborted":
        return "skip_restricted"
    if status == "lock_unavailable":
        return "timeout"
    return "error"


def _leverage_reason_code(reason: str) -> str:
    """The fixed code of a leverage refusal, whatever detail follows it."""
    code = reason.partition(":")[0]
    return code if code in _LEVERAGE_REASONS else "leverage_bound_other"


# Outcomes counted per symbol in ``signal_refusals_total``: the signal was dropped before it
# became an order. Refused orders have their symbol in ``risk_rejections_total``.
_REFUSAL_OUTCOMES = frozenset(f"skip_{reason}" for reason in _SKIP_OUTCOME_REASONS) | {
    "skip_duplicate",
    "skip_halted",
    "skip_hold",
    "skip_other",
    "skip_restricted",
    "skip_stale",
    "skip_symbol_not_allowed",
    "timeout",
}
# 22 outcomes x (12 symbols + "other") = 286 series at most, whatever SUPPORTED_SYMBOLS holds.
_MAX_REFUSAL_SYMBOLS = 12
# Waits between tries of an exit's filled-event publish (petrosa-tradeengine#1001).
_CIO_EXIT_EVENT_RETRY_DELAYS: tuple[float, ...] = (0.5, 2.0)
# An exit whose outcome is unknown (timeout, lost reply) holds its claim this long; the next attempt asks the
# exchange for the order first.
_CIO_EXIT_UNKNOWN_HOLD_SECONDS = 30.0
CIO_EXIT_CLIENT_ID_PREFIX = "cx-"


def cio_exit_client_order_id(
    strategy_position_id: str, booked_quantity: float = 0.0
) -> str:
    """The stable client order id of a CIO exit close (petrosa-tradeengine#1001): the same for every attempt and
    after a restart. Binance allows 36 characters, so the id is a prefix plus 32 hex of a SHA-256 hash.
    #1008: the close of the remainder after a partial fill is a new order, so its id also hashes the quantity
    already booked (0 for the first close: that id is unchanged)."""
    seed = str(strategy_position_id)
    if booked_quantity > 0:
        seed = f"{seed}:{booked_quantity:.12g}"
    digest = hashlib.sha256(seed.encode()).hexdigest()[:32]
    return f"{CIO_EXIT_CLIENT_ID_PREFIX}{digest}"


_QTY_REL_TOL = 1e-9


def _remaining_quantity(pos: dict[str, Any]) -> float:
    """#1008: what is still open on a strategy row: entry quantity minus what earlier exits booked.
    0.0 when nothing is left (within float noise) or a field does not parse: the caller then sends no order."""
    try:
        entry = float(pos.get("entry_quantity") or 0)
        left = entry - float(pos.get("exit_quantity") or 0)
    except (TypeError, ValueError):
        return 0.0
    return left if left > _QTY_REL_TOL * max(entry, 1.0) else 0.0


def _positive_number(value: Any) -> float | None:
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    return number if number > 0 else None


def _exit_order_happened(order: dict[str, Any]) -> bool:
    """An exchange order that closed something or may still: never send another for the same position."""
    status = str(order.get("status") or "").upper()
    if status in {"NEW", "PARTIALLY_FILLED", "FILLED"}:
        return True
    return _positive_number(order.get("executed_qty")) is not None


def _refusal_symbols(configured: list[str]) -> frozenset[str]:
    """The configured symbols that get their own label; every other one is ``other``."""
    names = dict.fromkeys(name.strip() for name in configured if name.strip())
    return frozenset(list(names)[:_MAX_REFUSAL_SYMBOLS])


_REFUSAL_SYMBOLS = _refusal_symbols(SUPPORTED_SYMBOLS)
# Start every series at 0: increase() misses the first sample of a series that appears at 1.
for _outcome in _REFUSAL_OUTCOMES:
    for _symbol in (*_REFUSAL_SYMBOLS, "other"):
        signal_refusals_total.labels(outcome=_outcome, symbol=_symbol)


def _count_refusal(outcome: str, symbol: str) -> None:
    if outcome in _REFUSAL_OUTCOMES:
        signal_refusals_total.labels(
            outcome=outcome, symbol=symbol if symbol in _REFUSAL_SYMBOLS else "other"
        ).inc()


def record_signal_outcome(dispatch_method):
    @functools.wraps(dispatch_method)
    async def wrapper(self, signal: Signal) -> dict[str, Any]:
        signals_received.labels(
            strategy=signal.strategy_id,
            symbol=signal.symbol,
            action=signal.action,
        ).inc()
        try:
            result = await dispatch_method(self, signal)
        except Exception:
            outcome = "error"
            signal_outcomes_total.labels(outcome=outcome).inc()
            otel_signal_outcomes_total.add(1, {"outcome": outcome})
            raise
        outcome = _signal_outcome(result)
        signal_outcomes_total.labels(outcome=outcome).inc()
        otel_signal_outcomes_total.add(1, {"outcome": outcome})
        _count_refusal(outcome, signal.symbol)
        return result

    return wrapper


# OpenTelemetry tracer for business context spans
tracer = trace.get_tracer(__name__)


def _record_orders_total(route_status: str, symbol: str, exchange: str) -> None:
    """Record one order routing decision (#569).

    `route_status` is a fixed, bounded enum: "accepted" (reached the exchange
    and did not error), "rejected" (never reached the exchange — a risk check
    stopped it, or the exchange itself rejected/cancelled it), or "error" (an
    exception was raised during exchange execution). Called from every exit
    point of the routing decision: the risk-check early-returns in
    `_execute_order_with_consensus` and the terminal status classification in
    `execute_order` (also reachable directly from the manual-order API path).
    """
    orders_total.labels(
        route_status=route_status, symbol=symbol, exchange=exchange
    ).inc()
    otel_orders_total.add(
        1, {"route_status": route_status, "symbol": symbol, "exchange": exchange}
    )


def position_side_of(value: Any) -> str | None:
    """``LONG``, ``SHORT`` or ``BOTH`` when ``value`` is a hedge-mode position side, else None."""
    side = str(value or "").strip().upper()
    return side if side in ("LONG", "SHORT", "BOTH") else None


def exit_order_side(position_side: Any) -> str | None:
    """The order side that closes a position: ``sell`` for a LONG, ``buy`` for a SHORT.

    The strategy-position records carry the position side (LONG/SHORT) in ``side``; a fill event's ``side`` has
    to be the order side (buy/sell), or the consumers that rebuild P&L and rounds drop it.
    """
    side = position_side_of(position_side)
    return {"LONG": "sell", "SHORT": "buy"}.get(side or "")


DEFAULT_EXCHANGE_NAME = "binance"


def _exception_context(exc: BaseException) -> dict[str, Any]:
    message = str(exc).strip()
    attribute_message = str(getattr(exc, "message", "") or "").strip()
    code = getattr(exc, "code", None)
    if code is None:
        code = getattr(exc, "error_code", None)
    return {
        "exception_type": type(exc).__name__,
        "message": message or attribute_message,
        "exchange_code": code,
    }


def exchange_name_of(value: Any) -> str:
    """The exchange as a persisted position names it: a string (``binance``), never the client object."""
    if isinstance(value, str) and value.strip():
        return value.strip().lower()
    return DEFAULT_EXCHANGE_NAME


async def _load_persisted_open_strategy_rows(
    position_records: dict[str, dict[str, Any]] | None = None,
) -> list[dict[str, Any]]:
    """#837: every persisted open strategy row (data-manager), for the reconciler's startup load."""
    from shared.mysql_client import position_client as strategy_store
    from tradeengine.strategy_position_rebase import OPEN_STATUSES

    # data-manager's query takes flat equality filters only (an operator is a 400)
    rows = await strategy_store.list_open_strategy_positions(tuple(OPEN_STATUSES))
    # #1010: rows saved before the id was kept get it from the entry's pending record
    await pending_entries_module.fill_client_order_ids(rows, force=True)
    # #1028: the same for the id of their positions row
    records = list((position_records or {}).values())
    for row in pending_entries_module.match_position_ids(rows, records, rows):
        await pending_entries_module.persist_row_id(
            str(row["strategy_position_id"]), "position_id", row["position_id"]
        )
    return rows


class OCOManager:
    """Manages OCO (One-Cancels-the-Other) logic for SL/TP orders"""

    def __init__(self, exchange: Any, logger: logging.Logger, dispatcher: Any = None):
        self.exchange = exchange
        self.logger = logger
        self.dispatcher = dispatcher  # Reference to dispatcher for position management
        # CHANGED: Now supports multiple OCO pairs per exchange position (list of dicts)
        self.active_oco_pairs: dict[
            str, list[dict[str, Any]]
        ] = {}  # exchange_position_key -> [oco_info, ...]
        # #371: CONDITIONAL entries whose OCO must wait for FILLED. Key = exchange entry order id.
        self.pending_entries: dict[str, dict[str, Any]] = {}
        # #915: when durable pending entries were last listed, and the client ids this process is still handling
        # inline (so the refresh does not adopt them).
        self.pending_refreshed_at = 0.0
        self.instance_id = pending_entries_module.new_instance_id()
        self.inline_registered: dict[str, float] = {}
        self.monitoring_task: asyncio.Task[Any] | None = None
        self.monitoring_active = False
        # #534 (H6 of #977): WS-driven OCO completion nudge. Set by the
        # user-data-stream fill callback when a FILLED SL/TP leg belongs to a
        # tracked OCO pair, so _monitor_orders wakes early instead of waiting
        # the full 2s poll interval. The poll still performs all cancel/close
        # decisions — this event only shortens latency (poll is the backstop).
        self._oco_wake_event: asyncio.Event = asyncio.Event()
        # #651: one lock per exchange side ("SYMBOL_SIDE"), shared by the OCO
        # monitor, pair placement/cancel and the protective-leg lifecycle
        # manager. A leg resize cancels and re-places a leg (new algoId); the
        # monitor must never observe the old id gone before the pair is
        # re-pointed, or it would treat the resize as a fill.
        self._side_locks: dict[str, asyncio.Lock] = {}

    def side_lock(self, exchange_position_key: str) -> asyncio.Lock:
        """#651: the per-side lock (created on first use)."""
        lock = self._side_locks.get(exchange_position_key)
        if lock is None:
            lock = asyncio.Lock()
            self._side_locks[exchange_position_key] = lock
        return lock

    async def _retry_tp_after_immediate_trigger(
        self,
        tp_order: TradeOrder,
        symbol: str,
        position_side: str,
    ) -> dict[str, Any] | None:
        """Retry a rejected TP at the nearest valid price beyond live market."""
        try:
            market_price = float(await self.exchange._get_current_price(symbol))
            if market_price <= 0:
                return None

            tick_size = 0.0
            for item in (
                getattr(self.exchange, "symbol_info", {})
                .get(symbol, {})
                .get("filters", [])
            ):
                if item.get("filterType") == "PRICE_FILTER":
                    tick_size = float(item.get("tickSize", 0.0))
                    break
            if tick_size <= 0:
                tick_size = max(abs(market_price) * 1e-8, 1e-8)

            multipliers = {"multiplierUp": "1.10", "multiplierDown": "0.90"}
            get_filter = getattr(self.exchange, "get_percent_price_filter", None)
            if get_filter is not None:
                multipliers.update(get_filter(symbol))
            upper = market_price * float(multipliers["multiplierUp"])
            lower = market_price * float(multipliers["multiplierDown"])

            if position_side == "LONG":
                retry_price = market_price + tick_size
                if retry_price > upper:
                    return None
                rounding = ROUND_UP
            else:
                retry_price = market_price - tick_size
                if retry_price < lower:
                    return None
                rounding = ROUND_DOWN
            retry_price = float(
                (Decimal(str(retry_price)) / Decimal(str(tick_size))).to_integral_value(
                    rounding=rounding
                )
                * Decimal(str(tick_size))
            )

            tp_order.take_profit = retry_price
            tp_order.target_price = retry_price
            self.logger.warning(
                "TP -2021 retry for %s %s at nearest beyond-market price %s "
                "(market=%s)",
                symbol,
                position_side,
                retry_price,
                market_price,
            )
            return await self.exchange.execute(tp_order)
        except Exception as exc:
            return {"status": "exception", **_exception_context(exc)}

    @staticmethod
    def _leg_is_algo(oco_info: dict[str, Any], leg: str) -> bool:
        """#650: whether an OCO leg is an algo (conditional) order.

        Recorded when the pair is placed (from the placement response) or
        reconciled (``/openAlgoOrders`` source) — never guessed from the id.
        A record without the flag predates #650; every protective leg this
        engine has placed since #352 goes through ``POST /fapi/v1/algoOrder``,
        so it is treated as algo.
        """
        flag = oco_info.get(f"{leg}_is_algo")
        return True if flag is None else bool(flag)

    async def _cancel_leg_by_kind(
        self, symbol: str, order_id: str, is_algo: bool
    ) -> Any:
        """#650: cancel one OCO leg through the endpoint matching its kind.

        Algo legs: ``cancel_algo_order`` (``DELETE /fapi/v1/algoOrder`` by
        ``algoId``). Standard legs: ``futures_cancel_order`` (``DELETE
        /fapi/v1/order`` by ``orderId``). Asking the standard endpoint about an
        algo leg answers ``-2011`` although the leg is live — the orphaned-SL
        defect this routing fixes.
        """
        if is_algo:
            return await self.exchange.cancel_algo_order(symbol, order_id)
        return await asyncio.to_thread(
            self.exchange.client.futures_cancel_order,
            symbol=symbol,
            orderId=order_id,
        )

    @staticmethod
    def _cancel_error_is_gone(exc: BaseException, is_algo: bool) -> bool:
        """#650: does a cancel error mean "this leg is no longer open"?

        Only trusted because the error came from the endpoint that matches the
        leg kind (see ``_cancel_leg_by_kind``). The algo endpoint also answers
        ``-4029`` for an algo order that no longer exists (#490).
        """
        codes = (-2011, -2013, -4029) if is_algo else (-2011, -2013)
        code = getattr(exc, "code", None)
        if isinstance(code, int) and code in codes:
            return True
        text = str(exc)
        if any(f"code={c}" in text for c in codes):
            return True
        lowered = text.lower()
        return "unknown order sent" in lowered or "order does not exist" in lowered

    def leg_fill_pending(self, exchange_position_key: str) -> bool:
        """Whether a leg of this side ("SYMBOL_LONG") may have filled without its exit order read yet (#1059)."""
        return any(
            pair.get("status") == "active" or pair.get("exit_unread")
            for pair in self.active_oco_pairs.get(exchange_position_key) or []
        )

    def _notify_leg_manager(
        self,
        symbol: str | None,
        position_side: str | None,
        filled_order_id: str | None = None,
    ) -> None:
        """#651: hand a protective fill to the leg lifecycle manager
        (post-fill inversion guard + side sync). Non-blocking, never raises."""
        manager = getattr(self.dispatcher, "protective_leg_manager", None)
        if manager is None:
            return
        try:
            manager.on_protective_fill(symbol, position_side, filled_order_id)
        except Exception:
            self.logger.debug("#651: leg-manager notify failed", exc_info=True)

    def notify_oco_leg_fill(self, symbol: str, order_id: str) -> None:
        """#534 (H6 of #977): wake _monitor_orders when a FILLED SL/TP leg
        observed on the user-data stream belongs to a tracked OCO pair.

        Only sets the wake event when ``order_id`` matches an SL or TP order of
        an active pair for ``symbol`` — a fill for an unrelated order does not
        shorten the poll interval. Setting an already-set event is a no-op, and
        the poll remains the authoritative decision-maker, so this is safe to
        call for every leg fill (idempotent, never cancels/closes directly).
        """
        for oco_list in self.active_oco_pairs.values():
            for oco in oco_list:
                if oco.get("symbol") != symbol:
                    continue
                if order_id in (
                    str(oco.get("sl_order_id", "")),
                    str(oco.get("tp_order_id", "")),
                ):
                    self._oco_wake_event.set()
                    self.logger.info(
                        "#534: WS ORDER_TRADE_UPDATE fill on OCO leg %s (%s) "
                        "— nudging monitor to re-poll immediately",
                        order_id,
                        symbol,
                    )
                    return

    async def _exchange_has_protective_pair(
        self, symbol: str, position_side: str
    ) -> bool:
        """AC-2 (#550): return True iff Binance already holds a reduceOnly
        STOP + TAKE_PROFIT protective pair for ``(symbol, position_side)``.

        Queries ``openAlgoOrders`` (protective legs are ``closePosition=True``
        conditional/algo orders, NOT standard ``openOrders``) and checks that
        at least one ``STOP_MARKET`` and one ``TAKE_PROFIT_MARKET`` order exist
        for the given ``positionSide``. This is the exchange-truth counterpart
        to the process-local ``active_oco_pairs`` dedup guard: it prevents the
        orphan over-arm that occurs when local state is empty/stale after a
        restart but the exchange already covers the position.

        Best-effort: any lookup error propagates to the caller, which falls
        through to placement rather than dropping a real protective pair.
        """
        algo_orders = await self.exchange.get_open_algo_orders(symbol)
        if not algo_orders:
            return False

        has_stop = False
        has_take_profit = False
        for order in algo_orders:
            # positionSide gate: HEDGE mode yields LONG/SHORT rows; ONE-WAY
            # yields BOTH. Treat BOTH as matching any requested side so the
            # gate still dedups one-way accounts.
            order_side = str(order.get("positionSide", "")).upper()
            if order_side not in (position_side.upper(), "BOTH", ""):
                continue
            order_type = str(order.get("type") or order.get("orderType") or "").upper()
            if order_type in ("STOP_MARKET", "STOP"):
                has_stop = True
            elif order_type in ("TAKE_PROFIT_MARKET", "TAKE_PROFIT"):
                has_take_profit = True
            if has_stop and has_take_profit:
                return True

        return has_stop and has_take_profit

    async def _log_addon_stop(
        self, symbol: str, position_side: str, new_stop: float | None
    ) -> dict[str, Any] | None:
        """An add-on entry on a side that already has protective legs keeps the existing stop (#738).

        The new entry's own legs are not placed (the side already has them) and the existing leg is only
        resized, at its own trigger. This records the old and the new stop price and says which is tighter,
        so a probe entry can never be mistaken for a stop that moved. Best-effort: never raises.
        """
        try:
            from tradeengine.protective_legs import ProtectiveLegManager, side_legs

            orders = await self.exchange.get_open_algo_orders(symbol)
            stops = [
                leg
                for leg in side_legs(orders, symbol, position_side)
                if leg.kind == "SL" and leg.trigger_price
            ]
            if not stops or not new_stop:
                return None
            existing = ProtectiveLegManager._choose_keep(stops)
            old = float(existing.trigger_price or 0.0)
            tighter = (
                float(new_stop) > old
                if position_side.upper() == "LONG"
                else float(new_stop) < old
            )
            self.logger.info(
                "#738: add-on entry on %s %s keeps the existing SL leg %s at %s; the new "
                "entry's stop %s is %s than the existing one (the aggregated stop is not "
                "moved by an add-on entry)",
                symbol,
                position_side,
                existing.algo_id,
                old,
                new_stop,
                "tighter" if tighter else "not tighter (looser or equal)",
            )
            return {
                "action": "kept_existing",
                "old": old,
                "new": float(new_stop),
                "new_is_tighter": tighter,
            }
        except Exception:
            self.logger.debug("#738: add-on stop comparison failed", exc_info=True)
            return None

    def _sync_oco_pairs_gauge(self) -> None:
        """AC (#550): set active_oco_pairs_per_position from the current
        active_oco_pairs map so the gauge reflects exchange truth (every
        covered position gets a row) rather than only positions armed by a
        live placement in this process.

        Emits one gauge sample per (symbol, position_side) that has at least
        one ``active`` OCO entry, using the count of active entries as the
        value. Best-effort — a metrics failure must never break reconcile.
        """
        try:
            from tradeengine.metrics import active_oco_pairs_per_position
        except Exception:
            return
        for key, oco_list in self.active_oco_pairs.items():
            active_entries = [o for o in oco_list if o.get("status") == "active"]
            if not active_entries:
                continue
            symbol = active_entries[0].get("symbol")
            position_side = active_entries[0].get("position_side")
            if not symbol or not position_side:
                # Fall back to parsing the "SYMBOL_SIDE" key.
                parsed = key.rsplit("_", 1)
                if len(parsed) == 2:
                    symbol, position_side = parsed
            if not symbol or not position_side:
                continue
            try:
                active_oco_pairs_per_position.labels(
                    symbol=symbol,
                    position_side=position_side,
                    exchange="binance",
                ).set(len(active_entries))
            except Exception:
                self.logger.debug(
                    "Failed to emit active_oco_pairs_per_position for %s",
                    key,
                    exc_info=True,
                )

    async def place_oco_orders(
        self,
        position_id: str,
        symbol: str,
        position_side: str,
        quantity: float,
        stop_loss_price: float,
        take_profit_price: float,
        strategy_position_id: str | None = None,  # NEW: Link to strategy position
        entry_price: float | None = None,  # NEW: Strategy's entry price for P&L calc
        stop_contract: dict[str, Any] | None = None,
        entry_client_order_id: str | None = None,
    ) -> dict[str, Any]:
        """Place an OCO SL/TP pair under the per-side lock (#651).

        The lock keeps the leg lifecycle manager from resizing a leg of a pair
        that is only half-placed (the pair would then be registered with a
        cancelled leg id).
        """
        async with self.side_lock(f"{symbol}_{position_side}"):
            return await self._place_oco_orders_locked(
                position_id=position_id,
                symbol=symbol,
                position_side=position_side,
                quantity=quantity,
                stop_loss_price=stop_loss_price,
                take_profit_price=take_profit_price,
                strategy_position_id=strategy_position_id,
                entry_price=entry_price,
                stop_contract=stop_contract,
                entry_client_order_id=entry_client_order_id,
            )

    async def _place_oco_orders_locked(
        self,
        position_id: str,
        symbol: str,
        position_side: str,
        quantity: float,
        stop_loss_price: float,
        take_profit_price: float,
        strategy_position_id: str | None = None,
        entry_price: float | None = None,
        stop_contract: dict[str, Any] | None = None,
        entry_client_order_id: str | None = None,
    ) -> dict[str, Any]:
        """
        Place SL/TP orders that will cancel each other (OCO behavior)

        Args:
            position_id: Unique identifier for the position
            symbol: Trading symbol (e.g., BTCUSDT)
            position_side: LONG or SHORT
            quantity: Position size
            stop_loss_price: Stop loss trigger price
            take_profit_price: Take profit target price
            strategy_position_id: Strategy position UUID (for tracking)
            entry_price: Strategy's actual entry price (for P&L calculation)

        Returns:
            Dict with sl_order_id and tp_order_id
        """

        exchange_position_key = f"{symbol}_{position_side}"

        # AC3 of #445: gate placement on exchange-confirmed position state.
        # Without this, a restart after a Mongo blip or stale local state can
        # fire reduceOnly/closePosition orders against positions Binance no
        # longer holds → APIError(-4509) "TIF GTE can only be used with open
        # positions" loop. Skipping is safer than churning.
        #
        # Ships off by default — same pattern as the rest of #445 — because
        # the freshly-filled-entry race (entry order fills → OCO placement
        # races positionRisk propagation) can produce a transient "no
        # position" reading on Binance that would otherwise cause the gate
        # to skip arming a real position. Operator flips
        # TE_OCO_AC3_GATE_ENABLED=1 after canary verification.
        _ac3_gate_enabled = os.getenv("TE_OCO_AC3_GATE_ENABLED", "0") == "1"
        if (
            _ac3_gate_enabled
            and self.dispatcher is not None
            and hasattr(self.dispatcher, "_fetch_binance_position_qty")
        ):
            try:
                live_qty = await self.dispatcher._fetch_binance_position_qty(
                    symbol, position_side
                )
            except Exception:
                # Lookup failed — fall through to placement attempt rather
                # than silently dropping the OCO. _fetch_binance_position_qty
                # is already best-effort and returns 0.0 on failure, but we
                # defend against future refactors that could raise here.
                live_qty = -1.0
            if 0.0 <= live_qty < 1e-9:
                self.logger.warning(
                    "OCO placement skipped: Binance reports no open position "
                    "for %s %s (AC3 of #445 — prevents -4509 GTE loop)",
                    symbol,
                    position_side,
                )
                return {
                    "sl_order_id": None,
                    "tp_order_id": None,
                    "status": "skipped_no_position_on_exchange",
                    "symbol": symbol,
                    "position_side": position_side,
                }

        # AC-2 (#352): one OCO pair per exchange position. Multiple strategies stacking
        # independent SL/TP pairs on the same position hits the Binance 10-order limit.
        existing_pairs = self.active_oco_pairs.get(exchange_position_key, [])
        active_pairs = [p for p in existing_pairs if p.get("status") == "active"]
        if active_pairs:
            await self._log_addon_stop(symbol, position_side, stop_loss_price)
            self.logger.warning(
                f"⛔ OCO dedup: {exchange_position_key} already has {len(active_pairs)} "
                f"active OCO pair(s). Skipping new placement for strategy {strategy_position_id}."
            )
            return {
                "status": "rejected",
                "error": "duplicate_oco",
                "exchange_position_key": exchange_position_key,
                "active_pairs": len(active_pairs),
            }

        # AC-2 (#550): consult Binance truth before placing. The local
        # active_oco_pairs dedup above trusts process-local state only, which
        # resets on restart and is fed solely by placement events. After a
        # restart (or any local/exchange divergence) the local map can be empty
        # for a position that Binance already covers → the engine re-arms and
        # immediately cancels the extra legs as orphans (oco_orphan_leg_total).
        # Query openAlgoOrders for (symbol, positionSide); if a reduceOnly
        # STOP + TP pair already exists on the exchange, skip placement.
        #
        # On by default (unlike the AC3 positionRisk gate) because it only
        # skips when the exchange *already* holds both protective legs — there
        # is no freshly-filled-entry race that could make it skip a real
        # unprotected position. Operator can disable with
        # TE_OCO_EXCHANGE_TRUTH_DEDUP=0 for rollback.
        _exchange_truth_dedup = os.getenv("TE_OCO_EXCHANGE_TRUTH_DEDUP", "1") == "1"
        if _exchange_truth_dedup and hasattr(self.exchange, "get_open_algo_orders"):
            try:
                if await self._exchange_has_protective_pair(symbol, position_side):
                    await self._log_addon_stop(symbol, position_side, stop_loss_price)
                    self.logger.warning(
                        "⛔ OCO dedup (exchange truth #550): %s already has a "
                        "reduceOnly STOP+TP pair on Binance (openAlgoOrders). "
                        "Skipping placement for strategy %s to avoid orphan "
                        "over-arm.",
                        exchange_position_key,
                        strategy_position_id,
                    )
                    return {
                        "status": "skipped_exchange_pair_exists",
                        "exchange_position_key": exchange_position_key,
                        "sl_order_id": None,
                        "tp_order_id": None,
                        "symbol": symbol,
                        "position_side": position_side,
                    }
            except Exception:
                # Best-effort: never let an exchange-truth lookup failure block
                # placement of a real protective pair. Fall through to place.
                self.logger.debug(
                    "OCO exchange-truth dedup lookup failed for %s — "
                    "falling through to placement",
                    exchange_position_key,
                    exc_info=True,
                )

        self.logger.info(
            f"Placing OCO orders: symbol={symbol}, position_side={position_side}, "
            f"position_id={position_id}, strategy_position_id={strategy_position_id}, "
            f"quantity={quantity}, stop_loss_price={stop_loss_price}, "
            f"take_profit_price={take_profit_price}, entry_price={entry_price}"
        )

        # Defense-in-depth (#479): when the caller has provided an explicit
        # entry_price, refuse to ship a known-wrong-side leg. The dispatcher
        # direction validator at _place_risk_management_orders should already
        # have corrected wrong-side prices before reaching here — this is the
        # belt to its braces. We intentionally do NOT fall back to fetching
        # current market price here because doing so re-triggers on test
        # mocks where _get_current_price returns a MagicMock float-coerced
        # to 1.0; the dispatcher already does the market fallback upstream.
        ref_for_check = entry_price if (entry_price and entry_price > 0) else None
        if ref_for_check and ref_for_check > 0 and position_side in ("LONG", "SHORT"):
            sl_wrong = (
                position_side == "LONG" and stop_loss_price >= ref_for_check
            ) or (position_side == "SHORT" and stop_loss_price <= ref_for_check)
            tp_wrong = (
                position_side == "LONG" and take_profit_price <= ref_for_check
            ) or (position_side == "SHORT" and take_profit_price >= ref_for_check)
            if sl_wrong or tp_wrong:
                self.logger.error(
                    "OCO REFUSED: %s %s direction inversion detected "
                    "(ref=%s, SL=%s wrong=%s, TP=%s wrong=%s). Refusing to "
                    "ship — upstream caller must correct before resubmitting.",
                    symbol,
                    position_side,
                    ref_for_check,
                    stop_loss_price,
                    sl_wrong,
                    take_profit_price,
                    tp_wrong,
                )
                return {
                    "status": "rejected",
                    "error": "direction_inversion",
                    "symbol": symbol,
                    "position_side": position_side,
                    "reference_price": ref_for_check,
                    "stop_loss_price": stop_loss_price,
                    "take_profit_price": take_profit_price,
                    "sl_wrong_side": sl_wrong,
                    "tp_wrong_side": tp_wrong,
                }

        # Determine order sides based on position side
        if position_side == "LONG":
            sl_side = OrderSide.SELL
            tp_side = OrderSide.SELL
        else:  # SHORT
            sl_side = OrderSide.BUY
            tp_side = OrderSide.BUY

        # Place Stop Loss order
        sl_order = TradeOrder(
            symbol=symbol,
            side=sl_side,
            type=OrderType.STOP,
            amount=quantity,
            target_price=stop_loss_price,
            stop_loss=stop_loss_price,
            take_profit=None,
            conditional_price=None,
            conditional_direction=None,
            conditional_timeout=None,
            iceberg_quantity=None,
            # #915: stable leg ids, so a retry or a recovery cannot open a second pair
            client_order_id=pending_entries_module.leg_client_id(
                entry_client_order_id, "sl"
            )
            if entry_client_order_id
            else None,
            order_id=f"oco_sl_{position_id}_{int(time.time())}",
            status=OrderStatus.PENDING,
            filled_amount=0.0,
            average_price=None,
            position_id=None,
            position_side=position_side,
            exchange="binance",
            reduce_only=True,
            time_in_force=TimeInForce.GTC,
            position_size_pct=None,
            simulate=False,
            updated_at=None,
            strategy_metadata={"stop_contract": stop_contract} if stop_contract else {},
        )

        # Place Take Profit order
        tp_order = TradeOrder(
            symbol=symbol,
            side=tp_side,
            type=OrderType.TAKE_PROFIT,
            amount=quantity,
            target_price=take_profit_price,
            stop_loss=None,
            take_profit=take_profit_price,
            conditional_price=None,
            conditional_direction=None,
            conditional_timeout=None,
            iceberg_quantity=None,
            client_order_id=pending_entries_module.leg_client_id(
                entry_client_order_id, "tp"
            )
            if entry_client_order_id
            else None,
            order_id=f"oco_tp_{position_id}_{int(time.time())}",
            status=OrderStatus.PENDING,
            filled_amount=0.0,
            average_price=None,
            position_id=None,
            position_side=position_side,
            exchange="binance",
            reduce_only=True,
            time_in_force=TimeInForce.GTC,
            position_size_pct=None,
            simulate=False,
            updated_at=None,
        )

        # Execute both orders
        sl_result: dict[str, Any] | None = None
        tp_result: dict[str, Any] | None = None
        active_leg = "SL"
        try:
            try:
                sl_result = await self.exchange.execute(sl_order)
            except Exception as exc:
                sl_result = {"status": "exception", **_exception_context(exc)}
                raise
            effective_stop_loss_price = stop_loss_price
            for price_key in ("triggerPrice", "trigger_price", "fill_price", "price"):
                candidate_price = sl_result.get(price_key)
                try:
                    if candidate_price is not None and float(candidate_price) > 0:
                        effective_stop_loss_price = float(candidate_price)
                        break
                except (TypeError, ValueError):
                    continue
            sl_order_id = sl_result.get("order_id")
            if not sl_order_id:
                self.logger.error(
                    "❌ STOP LOSS LEG WAS NOT ACCEPTED; refusing to post TP for "
                    f"{symbol} {position_side}: {sl_result}"
                )
                return {
                    "status": "failed",
                    "reason": "stop_loss_not_accepted",
                    "failure_leg": "SL",
                    "symbol": symbol,
                    "position_side": position_side,
                    "sl_result": sl_result,
                    "tp_result": None,
                }

            active_leg = "TP"
            try:
                tp_result = await self.exchange.execute(tp_order)
            except Exception as exc:
                tp_result = {"status": "exception", **_exception_context(exc)}
                raise
            tp_order_id = tp_result.get("order_id")

            if not tp_order_id and (
                "-2021" in str(tp_result.get("error", ""))
                or "immediately trigger" in str(tp_result.get("error", "")).lower()
            ):
                tp_result = (
                    await self._retry_tp_after_immediate_trigger(
                        tp_order, symbol, position_side
                    )
                    or tp_result
                )
                tp_order_id = tp_result.get("order_id")

            if sl_order_id and tp_order_id:
                # Store the OCO pair for monitoring
                if exchange_position_key not in self.active_oco_pairs:
                    self.active_oco_pairs[exchange_position_key] = []

                oco_info = {
                    "position_id": position_id,  # Store position_id for backward compatibility
                    "strategy_position_id": strategy_position_id,
                    "entry_price": (
                        float(entry_price) if entry_price is not None else 0.0
                    ),
                    "quantity": float(quantity) if quantity is not None else 0.0,
                    "sl_order_id": sl_order_id,
                    "tp_order_id": tp_order_id,
                    "stop_loss_price": effective_stop_loss_price,
                    "take_profit_price": take_profit_price,
                    # #650: leg kind from the placement response (algoId vs
                    # orderId) so the surviving-leg cancel uses the matching
                    # endpoint. Protective legs go through POST algoOrder, so a
                    # response without the flag (test doubles) means algo.
                    "sl_is_algo": bool(sl_result.get("is_algo_order", True)),
                    "tp_is_algo": bool(tp_result.get("is_algo_order", True)),
                    "symbol": symbol,
                    "position_side": position_side,
                    "status": "active",
                    "created_at": time.time(),
                }

                self.active_oco_pairs[exchange_position_key].append(oco_info)

                self.logger.info("✅ OCO ORDERS PLACED SUCCESSFULLY")
                self.logger.info(
                    f"OCO pair added for strategy {strategy_position_id}: "
                    f"Total OCO pairs for {exchange_position_key}: "
                    f"{len(self.active_oco_pairs[exchange_position_key])}"
                )
                self.logger.info(
                    f"OCO orders placed: position_id={position_id}, "
                    f"strategy_position_id={strategy_position_id}, "
                    f"sl_order_id={sl_order_id}, tp_order_id={tp_order_id}"
                )

                # Export metrics. #651: best-effort — a metrics failure here
                # used to fall into the outer except and return "error" for a
                # pair that IS live, which sent the caller into the individual
                # SL/TP fallback and stacked a duplicate pair on the side.
                try:
                    from tradeengine.metrics import (
                        active_oco_pairs_per_position,
                        strategy_oco_placed_total,
                    )
                    from tradeengine.strategy_position_manager import (
                        strategy_position_manager,
                    )

                    # Get strategy_id from position manager
                    if strategy_position_id and strategy_position_manager:
                        strategy_pos = strategy_position_manager.get_strategy_position(
                            strategy_position_id
                        )
                        if strategy_pos:
                            strat_id = strategy_pos.get("strategy_id", "unknown")
                            strategy_oco_placed_total.labels(
                                strategy_id=strat_id, symbol=symbol, exchange="binance"
                            ).inc()

                    active_oco_pairs_per_position.labels(
                        symbol=symbol, position_side=position_side, exchange="binance"
                    ).set(len(self.active_oco_pairs[exchange_position_key]))
                except Exception:
                    self.logger.debug("OCO placement metrics failed", exc_info=True)

                # Start monitoring if not already active
                if not self.monitoring_active:
                    await self.start_monitoring()

                return {
                    "sl_order_id": sl_order_id,
                    "tp_order_id": tp_order_id,
                    "stop_loss_price": effective_stop_loss_price,
                    "take_profit_price": take_profit_price,
                    "status": "success",
                }
            else:
                # #425: cancel only a surviving TP. A surviving SL remains protective
                # when TP placement fails and must never be removed from the exchange.
                surviving_leg: tuple[str, str] | None = None
                if tp_order_id and not sl_order_id:
                    surviving_leg = ("TP", tp_order_id)

                if sl_order_id and not tp_order_id:
                    self.logger.error(
                        "PARTIAL OCO FAILURE: SL remains active for %s %s; TP failed "
                        "after bounded retry. Position remains protected by SL.",
                        symbol,
                        position_side,
                    )
                    return {
                        "status": "failed",
                        "protected_sl_only": True,
                        "position_naked": False,
                        "requires_remediation": False,
                        "failure_leg": "TP",
                        "sl_order_id": sl_order_id,
                        "sl_result": sl_result,
                        "tp_result": tp_result,
                        "symbol": symbol,
                        "position_side": position_side,
                    }

                if surviving_leg is not None:
                    leg_label, surviving_id = surviving_leg
                    self.logger.error(
                        f"⚠️ PARTIAL OCO FAILURE: {leg_label} leg posted "
                        f"(algoId={surviving_id}) but counterparty failed for "
                        f"{symbol} {position_side}. Cancelling surviving leg."
                    )
                    from tradeengine.metrics import (
                        oco_orphan_leg_total,
                        otel_oco_orphan_count,
                        otel_oco_orphan_leg,
                    )

                    try:
                        self.exchange.client._request_futures_api(
                            "delete",
                            "algoOrder",
                            signed=True,
                            force_params=True,
                            data={"symbol": symbol, "algoId": surviving_id},
                        )
                        self.logger.info(
                            f"✅ Cancelled orphan {leg_label} algoId={surviving_id} "
                            f"for {symbol} {position_side}"
                        )
                        # #482 AC2: every partial-OCO event ticks the counter so
                        # operators can see how often the path is non-atomic at
                        # the exchange, not just the unrecoverable subset.
                        oco_orphan_leg_total.labels(
                            symbol=symbol,
                            side=position_side,
                            leg=leg_label,
                            cancel_outcome="success",
                        ).inc()
                        # #497: OTel dual-export so Grafana Cloud alert fires
                        otel_oco_orphan_leg.add(
                            1,
                            {
                                "symbol": symbol,
                                "side": position_side,
                                "leg": leg_label,
                                "cancel_outcome": "success",
                            },
                        )
                    except Exception as cancel_err:
                        self.logger.error(
                            f"❌ FAILED to cancel orphan {leg_label} "
                            f"algoId={surviving_id} for {symbol} {position_side}: "
                            f"{cancel_err}"
                        )
                        # #482 AC2: cancel_outcome="failed" is the alert bucket
                        # — surviving leg still on Binance, position unhedged.
                        oco_orphan_leg_total.labels(
                            symbol=symbol,
                            side=position_side,
                            leg=leg_label,
                            cancel_outcome="failed",
                        ).inc()
                        # #497: OTel dual-export (failed bucket = page-worthy)
                        otel_oco_orphan_leg.add(
                            1,
                            {
                                "symbol": symbol,
                                "side": position_side,
                                "leg": leg_label,
                                "cancel_outcome": "failed",
                            },
                        )
                        # Track the unhedged orphan in the count gauge so the
                        # pre-existing `tradeengine-oco-pair-orphan` alert fires.
                        otel_oco_orphan_count.add(1)

                self.logger.error("❌ FAILED TO PLACE OCO ORDERS")
                self.logger.error(f"  SL Result: {sl_result}")
                self.logger.error(f"  TP Result: {tp_result}")

                # #504 (inverse of #482): a PARTIAL OCO failure means one leg
                # posted and was then atomically cancelled above to avoid the
                # -4509 orphan loop (#425/#482 — we deliberately keep that
                # cancel). The consequence is that the position is now FULLY
                # NAKED: entry filled, both protective legs gone. Previously
                # this returned an opaque {"status": "failed"} that the caller
                # (_place_risk_management_orders) treated identically to a
                # benign rejection, silently falling back to individual-order
                # placement with the SAME uncorrected prices — and when those
                # also failed (the 2026-07-16 -2021 storm) the position was
                # left naked with NO escalation. We now surface an explicit,
                # actionable naked/escalation signal so the caller hands off to
                # the exchange-authoritative naked-position remediator (re-arm
                # with corrected pricing, or flatten after the grace window)
                # instead of going silently unprotected.
                if surviving_leg is not None:
                    leg_label, surviving_id = surviving_leg
                    self.logger.error(
                        "🚨 POSITION NAKED after partial OCO failure for "
                        f"{symbol} {position_side}: {leg_label} leg was posted "
                        f"then cancelled (algoId={surviving_id}); no protection "
                        "remains. Flagging for remediation (re-arm/flatten)."
                    )
                    return {
                        "status": "failed",
                        "position_naked": True,
                        "requires_remediation": True,
                        "escalate": True,
                        "reason": "partial_oco_failure_surviving_leg_cancelled",
                        "symbol": symbol,
                        "position_side": position_side,
                        "cancelled_leg": leg_label,
                        "cancelled_algo_id": surviving_id,
                        "sl_result": sl_result,
                        "tp_result": tp_result,
                    }

                return {
                    "status": "failed",
                    "failure_leg": "TP" if sl_order_id else "SL",
                    "sl_result": sl_result,
                    "tp_result": tp_result,
                }

        except Exception as e:
            self.logger.error(f"❌ ERROR PLACING OCO ORDERS: {e}")
            context = _exception_context(e)
            return {
                "status": "error",
                "error": context["message"] or context["exception_type"],
                "failure_leg": active_leg,
                "failure_exception_type": context["exception_type"],
                "failure_message": context["message"],
                "exchange_code": context["exchange_code"],
                "sl_result": sl_result,
                "tp_result": tp_result,
            }

    async def cancel_oco_pair(
        self, position_id: str, symbol: str = None, position_side: str = None
    ) -> bool:
        """Cancel all OCO pairs of a position under the per-side lock (#651)."""
        lock_key = (
            f"{symbol}_{position_side}" if symbol and position_side else position_id
        )
        async with self.side_lock(lock_key):
            return await self._cancel_oco_pair_locked(
                position_id, symbol=symbol, position_side=position_side
            )

    async def _cancel_oco_pair_locked(
        self, position_id: str, symbol: str = None, position_side: str = None
    ) -> bool:
        """
        Cancel ALL OCO pairs for a position (used for manual position closure)

        Args:
            position_id: Position identifier (legacy)
            symbol: Trading symbol
            position_side: Position side (LONG/SHORT)

        Returns:
            True if all OCO pairs were cancelled successfully
        """

        # Build exchange_position_key
        exchange_position_key = None
        if symbol and position_side:
            exchange_position_key = f"{symbol}_{position_side}"

        # Try to find OCO pairs
        oco_list = None
        if exchange_position_key and exchange_position_key in self.active_oco_pairs:
            oco_list = self.active_oco_pairs[exchange_position_key]
        elif position_id in self.active_oco_pairs:
            # Backward compatibility - old key structure
            oco_list = (
                [self.active_oco_pairs[position_id]]
                if isinstance(self.active_oco_pairs[position_id], dict)
                else self.active_oco_pairs[position_id]
            )

        if not oco_list:
            self.logger.warning(
                f"⚠️  No OCO pairs found for position {position_id} / {exchange_position_key}"
            )
            return False

        all_cancelled = True
        for oco_info in oco_list:
            if oco_info["status"] != "active":
                continue

            sl_order_id = oco_info["sl_order_id"]
            tp_order_id = oco_info["tp_order_id"]
            oco_symbol = oco_info["symbol"]

            self.logger.info(
                f"Cancelling OCO pair: symbol={oco_symbol}, "
                f"strategy_position_id={oco_info.get('strategy_position_id')}, "
                f"sl_order_id={sl_order_id}, tp_order_id={tp_order_id}"
            )

            pair_cancelled = True
            for order_id, label in [(sl_order_id, "SL"), (tp_order_id, "TP")]:
                if not order_id:
                    self.logger.warning(
                        f"⚠️ Missing {label} order ID for {oco_symbol} — "
                        f"skipping cancel, pair may need reconciliation"
                    )
                    pair_cancelled = False
                    all_cancelled = False
                    continue
                try:
                    self.exchange.client._request_futures_api(
                        "delete",
                        "algoOrder",
                        signed=True,
                        force_params=True,
                        data={"symbol": oco_symbol, "algoId": order_id},
                    )
                    self.logger.info(
                        f"✅ Cancelled algo {label} order {order_id} for {oco_symbol}"
                    )
                except Exception as e:
                    self.logger.error(
                        f"❌ Failed to cancel algo {label} order {order_id}: {e}"
                    )
                    pair_cancelled = False
                    all_cancelled = False
            if pair_cancelled:
                self.logger.info(
                    f"✅ OCO PAIR CANCELLED for strategy {oco_info.get('strategy_position_id')}"
                )
                oco_info["status"] = "cancelled"

        return all_cancelled

    async def cancel_other_order(
        self,
        position_id: str,
        filled_order_id: str,
        symbol: str | None = None,
        position_side: str | None = None,
    ) -> tuple[bool, str]:
        """
        Cancel the other order when one SL/TP order is filled (OCO behavior)

        Args:
            position_id: Position identifier
            filled_order_id: ID of the order that was filled
            symbol: Trading symbol (optional, used to build exchange_position_key)
            position_side: Position side LONG/SHORT (optional, used to build exchange_position_key)

        Returns:
            Tuple of (success: bool, close_reason: str)
            close_reason will be 'take_profit', 'stop_loss', or 'unknown'
        """

        # Build exchange_position_key if symbol and position_side provided
        exchange_position_key = None
        if symbol and position_side:
            exchange_position_key = f"{symbol}_{position_side}"

        # Try to find OCO pairs - first by exchange_position_key, then by position_id
        oco_list = None
        oco_info = None
        found_key = None

        # Debug logging
        self.logger.debug(
            f"Looking for OCO pair: position_id={position_id}, filled_order_id={filled_order_id}, "
            f"exchange_position_key={exchange_position_key}, "
            f"active_keys={list(self.active_oco_pairs.keys())}"
        )

        if exchange_position_key and exchange_position_key in self.active_oco_pairs:
            oco_list = self.active_oco_pairs[exchange_position_key]
            self.logger.debug(
                f"Found {len(oco_list)} OCO pair(s) under {exchange_position_key}"
            )
            # Find the OCO pair that matches the filled_order_id
            for oco in oco_list:
                if (
                    oco.get("sl_order_id") == filled_order_id
                    or oco.get("tp_order_id") == filled_order_id
                ):
                    oco_info = oco
                    found_key = exchange_position_key
                    self.logger.debug(f"Matched OCO pair: {oco_info}")
                    break
        elif position_id in self.active_oco_pairs:
            # Backward compatibility - old key structure
            oco_data = self.active_oco_pairs[position_id]
            if isinstance(oco_data, dict):
                oco_info = oco_data
            elif isinstance(oco_data, list) and len(oco_data) > 0:
                # Find matching OCO pair
                for oco in oco_data:
                    if (
                        oco.get("sl_order_id") == filled_order_id
                        or oco.get("tp_order_id") == filled_order_id
                    ):
                        oco_info = oco
                        break
            else:
                oco_info = oco_data[0] if oco_data else None

        # If still not found, search all OCO pairs for matching position_id
        if oco_info is None:
            for key, pairs in self.active_oco_pairs.items():
                if isinstance(pairs, list):
                    for pair in pairs:
                        if pair.get("position_id") == position_id:
                            if (
                                pair.get("sl_order_id") == filled_order_id
                                or pair.get("tp_order_id") == filled_order_id
                            ):
                                oco_info = pair
                                found_key = key
                                break
                    if oco_info:
                        break
                elif (
                    isinstance(pairs, dict) and pairs.get("position_id") == position_id
                ):
                    if (
                        pairs.get("sl_order_id") == filled_order_id
                        or pairs.get("tp_order_id") == filled_order_id
                    ):
                        oco_info = pairs
                        found_key = key
                        break

        if oco_info is None:
            self.logger.warning(f"⚠️  No OCO pair found for position {position_id}")
            return False, "unknown"
        sl_order_id = oco_info["sl_order_id"]
        tp_order_id = oco_info["tp_order_id"]

        # Determine which order to cancel and the close reason
        close_reason = "unknown"
        if filled_order_id == sl_order_id:
            order_to_cancel = tp_order_id
            filled_type = "Stop Loss"
            cancel_type = "Take Profit"
            close_reason = "stop_loss"
        elif filled_order_id == tp_order_id:
            order_to_cancel = sl_order_id
            filled_type = "Take Profit"
            cancel_type = "Stop Loss"
            close_reason = "take_profit"
        else:
            self.logger.warning(
                f"⚠️  Filled order {filled_order_id} not found in OCO pair"
            )
            return False, "unknown"

        self.logger.info(
            f"OCO triggered: position_id={position_id}, filled_type={filled_type}, "
            f"filled_order_id={filled_order_id}, order_to_cancel={order_to_cancel}, "
            f"cancel_type={cancel_type}, close_reason={close_reason}"
        )

        # Guard: if order_to_cancel is None or empty, the paired order is already gone
        # (lost state from pod restart); treat as externally closed — code=-1102 scenario
        if not order_to_cancel:
            self.logger.info(
                f"INFO: Order externally closed (null order_id), cleaning up local state: "
                f"position={position_id}, cancel_type={cancel_type}"
            )
            oco_info["surviving_leg_gone"] = True
            self._mark_oco_completed(
                found_key, position_id, sl_order_id, tp_order_id, close_reason
            )
            return True, close_reason

        # #650: route the surviving-leg cancel by the leg kind recorded on the
        # pair. Protective legs are algo orders (POST /fapi/v1/algoOrder); the
        # standard /order endpoint answers -2011 for them even while they are
        # live, which used to be read as "already gone" and left the sibling
        # SL orphaned (DOTUSDT 2026-09-26).
        cancel_leg = "tp" if order_to_cancel == tp_order_id else "sl"
        cancel_is_algo = self._leg_is_algo(oco_info, cancel_leg)
        cancel_endpoint = "algo" if cancel_is_algo else "standard"

        # #532 (H4 of #977): bounded retry with capped exponential backoff around
        # the surviving-leg cancellation. A single transient network blip or a
        # momentary Binance -1xxx used to leave the surviving leg live and the
        # OCO pair tracking dropped — re-creating the orphan-leg incident class.
        # Retry ONLY transient failures; terminal states (-2011 already
        # closed / -2013 does not exist) are treated as an idempotent no-op
        # success and never retried (respects #504 no same-price spin: we do not
        # loop on a leg that is genuinely gone). Setting OCO_CANCEL_RETRY_ATTEMPTS=1
        # restores the pre-#532 single-attempt behaviour (rollback lever).
        # #650: "terminal" is only trusted from the endpoint matching the leg kind.
        max_attempts = max(1, OCO_CANCEL_RETRY_ATTEMPTS)
        last_error_label = "unknown"
        for attempt in range(1, max_attempts + 1):
            try:
                cancel_result = await self._cancel_leg_by_kind(
                    oco_info["symbol"], order_to_cancel, cancel_is_algo
                )

                if cancel_result:
                    self.logger.info(
                        f"Order cancelled successfully: order_type={cancel_type}, "
                        f"order_id={order_to_cancel}, endpoint={cancel_endpoint} "
                        f"(attempt {attempt}/{max_attempts})"
                    )
                    oco_info["surviving_leg_gone"] = True
                    # Update status in the correct location
                    if found_key and found_key in self.active_oco_pairs:
                        # Find and update the matching OCO pair in the list
                        for oco in self.active_oco_pairs[found_key]:
                            if (
                                oco.get("sl_order_id") == sl_order_id
                                or oco.get("tp_order_id") == tp_order_id
                            ):
                                oco["status"] = "completed"
                                oco["close_reason"] = close_reason
                                break
                    elif position_id in self.active_oco_pairs:
                        # Backward compatibility
                        if isinstance(self.active_oco_pairs[position_id], dict):
                            self.active_oco_pairs[position_id]["status"] = "completed"
                            self.active_oco_pairs[position_id]["close_reason"] = (
                                close_reason
                            )
                        elif isinstance(self.active_oco_pairs[position_id], list):
                            for oco in self.active_oco_pairs[position_id]:
                                if (
                                    oco.get("sl_order_id") == sl_order_id
                                    or oco.get("tp_order_id") == tp_order_id
                                ):
                                    oco["status"] = "completed"
                                    oco["close_reason"] = close_reason
                                    break
                    return True, close_reason

                # Falsy result from the client — transient (empty response /
                # ambiguous). Retry within budget.
                last_error_label = "empty_response"
                self.logger.error(
                    f"❌ FAILED TO CANCEL {cancel_type} ORDER "
                    f"(attempt {attempt}/{max_attempts}, empty response)"
                )

            except Exception as e:
                # Terminal: the leg is already cancelled/filled (or was closed
                # externally, e.g. across a pod restart). Idempotent no-op — a
                # retry after the leg actually cancelled must NOT error. #650:
                # trusted only because the matching endpoint answered.
                if self._cancel_error_is_gone(e, cancel_is_algo):
                    self.logger.warning(
                        f"⚠️ {cancel_type} order {order_to_cancel} already closed "
                        f"or unknown per the {cancel_endpoint} endpoint "
                        f"(likely filled/cancelled): {e}"
                    )
                    oco_info["surviving_leg_gone"] = True
                    self._mark_oco_completed(
                        found_key, position_id, sl_order_id, tp_order_id, close_reason
                    )
                    return True, close_reason

                # Transient (network blip, momentary -1xxx, timeout). Retry.
                last_error_label = type(e).__name__
                self.logger.error(
                    f"❌ ERROR CANCELLING {cancel_type} ORDER "
                    f"(attempt {attempt}/{max_attempts}): {e}"
                )

            # Backoff before the next attempt (skip the sleep after the final try).
            if attempt < max_attempts:
                delay = min(
                    OCO_CANCEL_RETRY_BASE_DELAY
                    * (OCO_CANCEL_RETRY_BACKOFF_MULTIPLIER ** (attempt - 1)),
                    OCO_CANCEL_RETRY_MAX_DELAY,
                )
                await asyncio.sleep(delay)

        # Retry budget exhausted. Do NOT drop the pair — keep it tracked so the
        # next monitor poll retries and the orphan is observable. Increment the
        # failure metric and fire a NATS alert (both best-effort; the alert path
        # must never break the caller).
        self.logger.error(
            f"❌ OCO surviving-leg cancel EXHAUSTED after {max_attempts} attempts: "
            f"order_type={cancel_type}, order_id={order_to_cancel}, "
            f"symbol={oco_info['symbol']}, last_error={last_error_label}. "
            f"Pair remains tracked for the next poll."
        )
        try:
            oco_cancel_retry_exhausted_total.labels(
                symbol=oco_info["symbol"],
                reason=last_error_label,
            ).inc()
        except Exception:
            self.logger.debug(
                "oco_cancel_retry_exhausted metric inc failed", exc_info=True
            )
        try:
            await alert_publisher.publish(
                alert_name=f"oco_cancel_retry_exhausted.{oco_info['symbol']}",
                severity="critical",
                payload={
                    "symbol": oco_info["symbol"],
                    "position_side": position_side,
                    "position_id": position_id,
                    "cancel_type": cancel_type,
                    "cancel_endpoint": cancel_endpoint,
                    "order_to_cancel": order_to_cancel,
                    "attempts": max_attempts,
                    "last_error": last_error_label,
                    "close_reason": close_reason,
                },
            )
        except Exception:
            self.logger.debug(
                "oco_cancel_retry_exhausted alert publish failed", exc_info=True
            )
        return False, close_reason

    def _mark_oco_completed(
        self,
        found_key: str | None,
        position_id: str,
        sl_order_id: str | None,
        tp_order_id: str | None,
        close_reason: str,
    ) -> None:
        """Mark an OCO pair as completed in local state (used for ghost-order cleanup)."""
        if found_key and found_key in self.active_oco_pairs:
            for oco in self.active_oco_pairs[found_key]:
                if (
                    oco.get("sl_order_id") == sl_order_id
                    or oco.get("tp_order_id") == tp_order_id
                ):
                    oco["status"] = "externally_closed"
                    oco["close_reason"] = close_reason
                    break
        elif position_id in self.active_oco_pairs:
            oco_data = self.active_oco_pairs[position_id]
            items = [oco_data] if isinstance(oco_data, dict) else oco_data
            for oco in items:
                if (
                    oco.get("sl_order_id") == sl_order_id
                    or oco.get("tp_order_id") == tp_order_id
                ):
                    oco["status"] = "externally_closed"
                    oco["close_reason"] = close_reason
                    break

    async def reconcile_from_exchange(self) -> int:
        """Rebuild active_oco_pairs from live Binance open orders on startup.

        Queries open STOP_MARKET (SL) and TAKE_PROFIT_MARKET (TP) orders from Binance,
        groups them by symbol+positionSide, and populates active_oco_pairs so that
        OCO monitoring can resume correctly after a pod restart.

        Returns:
            Number of OCO pairs rebuilt.
        """
        if (
            not self.exchange
            or not hasattr(self.exchange, "client")
            or self.exchange.client is None
        ):
            self.logger.warning(
                "[STARTUP] Cannot reconcile OCO pairs: exchange not ready"
            )
            return 0

        # SL/TP orders are placed via Binance Algo Order API (algoType=CONDITIONAL),
        # so they appear in openAlgoOrders (algoId), not futures_get_open_orders.
        # Testnet may not support openAlgoOrders — fall back to standard open orders.
        open_orders: list[dict[str, Any]] = []
        try:
            open_orders = await self.exchange.get_open_algo_orders()
            self.logger.info(
                f"[STARTUP] Fetched {len(open_orders)} algo orders for OCO reconciliation"
            )
        except Exception as e:
            self.logger.warning(
                f"[STARTUP] Algo orders API unavailable ({e}), falling back to standard open orders"
            )

        if not open_orders:
            try:
                # #465: offload sync REST to a thread so the event loop stays
                # responsive for the boot probe scheduled immediately after.
                std_orders = await asyncio.to_thread(
                    self.exchange.client.futures_get_open_orders
                )
                open_orders = list(std_orders) if std_orders else []
                self.logger.info(
                    f"[STARTUP] Fallback: fetched {len(open_orders)} standard open orders for OCO reconciliation"
                )
            except Exception as e2:
                self.logger.warning(
                    f"[STARTUP] Failed to fetch standard open orders for OCO reconciliation: {e2}"
                )
                return 0

        sl_orders: dict[
            str, list[dict[str, Any]]
        ] = {}  # key: "SYMBOL_SIDE" -> list of orders
        tp_orders: dict[str, list[dict[str, Any]]] = {}

        for o in open_orders:
            order_type = o.get("type", o.get("orderType", ""))
            if order_type == "CONDITIONAL":
                order_type = o.get("origType", order_type)
            position_side = o.get("positionSide", "BOTH")
            symbol = o.get("symbol", "")
            key = f"{symbol}_{position_side}"

            if order_type in ("STOP_MARKET", "STOP"):
                sl_orders.setdefault(key, []).append(o)
            elif order_type in ("TAKE_PROFIT_MARKET", "TAKE_PROFIT"):
                tp_orders.setdefault(key, []).append(o)

        rebuilt = 0
        all_keys = set(sl_orders.keys()) | set(tp_orders.keys())
        for key in all_keys:
            sl_list = sorted(
                sl_orders.get(key, []),
                key=lambda x: x.get("createTime", x.get("time", 0)),
            )
            tp_list = sorted(
                tp_orders.get(key, []),
                key=lambda x: x.get("createTime", x.get("time", 0)),
            )
            parts = key.split("_", 1)
            sym = parts[0]
            pos_side = parts[1] if len(parts) > 1 else "BOTH"

            # AC-4 (#352): track every order individually — zip() silently drops unmatched
            # orders (shorter list wins), leaving orphaned SL or TP with no monitoring.
            # Instead, pair what we can, then register remaining orders as solo entries so
            # the monitoring loop can cancel them if the position has already closed.
            paired_sl = set()
            paired_tp = set()
            for sl_o, tp_o in zip(sl_list, tp_list, strict=False):
                sl_id = str(sl_o.get("algoId") or sl_o.get("orderId", ""))
                tp_id = str(tp_o.get("algoId") or tp_o.get("orderId", ""))
                oco_info = {
                    "position_id": f"reconciled_{sym}_{pos_side}_{int(time.time())}",
                    "strategy_position_id": None,
                    "entry_price": 0.0,
                    "quantity": float(sl_o.get("quantity", sl_o.get("origQty", 0))),
                    "sl_order_id": sl_id,
                    "tp_order_id": tp_id,
                    # #650: leg kind from the scan source (/openAlgoOrders rows
                    # carry algoId; the /openOrders fallback carries orderId).
                    "sl_is_algo": "algoId" in sl_o,
                    "tp_is_algo": "algoId" in tp_o,
                    "symbol": sym,
                    "position_side": pos_side,
                    "status": "active",
                    "created_at": time.time(),
                    "reconciled": True,
                }
                self.active_oco_pairs.setdefault(key, []).append(oco_info)
                paired_sl.add(sl_id)
                paired_tp.add(tp_id)
                rebuilt += 1

            # Register unpaired SL orders so monitoring can cancel them
            for sl_o in sl_list:
                sl_id = str(sl_o.get("algoId") or sl_o.get("orderId", ""))
                if sl_id in paired_sl:
                    continue
                oco_info = {
                    "position_id": f"reconciled_orphan_sl_{sym}_{pos_side}_{int(time.time())}",
                    "strategy_position_id": None,
                    "entry_price": 0.0,
                    "quantity": float(sl_o.get("quantity", sl_o.get("origQty", 0))),
                    "sl_order_id": sl_id,
                    "tp_order_id": None,
                    # #490: record algo-ness at scan time so the cancel path
                    # routes by source (/openAlgoOrders) not by id length.
                    "sl_is_algo": "algoId" in sl_o,
                    "symbol": sym,
                    "position_side": pos_side,
                    "status": "active",
                    "created_at": time.time(),
                    "reconciled": True,
                    "orphaned": True,
                }
                self.active_oco_pairs.setdefault(key, []).append(oco_info)
                rebuilt += 1
                self.logger.warning(
                    f"[STARTUP] Registered orphaned SL order {sl_id} for {key} (no matching TP)"
                )

            # Register unpaired TP orders so monitoring can cancel them
            for tp_o in tp_list:
                tp_id = str(tp_o.get("algoId") or tp_o.get("orderId", ""))
                if tp_id in paired_tp:
                    continue
                oco_info = {
                    "position_id": f"reconciled_orphan_tp_{sym}_{pos_side}_{int(time.time())}",
                    "strategy_position_id": None,
                    "entry_price": 0.0,
                    "quantity": float(tp_o.get("quantity", tp_o.get("origQty", 0))),
                    "sl_order_id": None,
                    "tp_order_id": tp_id,
                    # #490: record algo-ness at scan time so the cancel path
                    # routes by source (/openAlgoOrders) not by id length.
                    "tp_is_algo": "algoId" in tp_o,
                    "symbol": sym,
                    "position_side": pos_side,
                    "status": "active",
                    "created_at": time.time(),
                    "reconciled": True,
                    "orphaned": True,
                }
                self.active_oco_pairs.setdefault(key, []).append(oco_info)
                rebuilt += 1
                self.logger.warning(
                    f"[STARTUP] Registered orphaned TP order {tp_id} for {key} (no matching SL)"
                )

        self.logger.info(f"[STARTUP] Rebuilt {rebuilt} active OCO pairs from Binance")

        # AC (#550): emit active_oco_pairs_per_position for every reconciled
        # (symbol, position_side) so the gauge reflects exchange truth after a
        # restart instead of silently undercounting. Without this, the gauge is
        # only ever set on live placement (place_oco_orders success path), so a
        # freshly-restarted pod that reconciled N covered positions from Binance
        # would report zero rows until the next placement — the "under-track
        # (standing)" symptom in #550.
        self._sync_oco_pairs_gauge()

        # Start monitoring for any reconciled pairs so they are tracked going forward
        if rebuilt > 0 and not self.monitoring_active:
            await self.start_monitoring()
            self.logger.info("[STARTUP] OCO monitoring started for reconciled pairs")

        return rebuilt

    async def start_monitoring(self) -> None:
        """Start monitoring active orders for fills and trigger OCO logic"""
        if self.monitoring_active:
            return

        self.monitoring_active = True
        self.monitoring_task = asyncio.create_task(self._monitor_orders())
        self.logger.info("🔍 STARTED ORDER MONITORING")

    async def stop_monitoring(self) -> None:
        """Stop monitoring orders"""
        self.monitoring_active = False
        if self.monitoring_task:
            self.monitoring_task.cancel()
            try:
                await self.monitoring_task
            except asyncio.CancelledError:
                pass
        self.logger.info("🔍 STOPPED ORDER MONITORING")

    def _is_conditional_pending_entry(
        self, order: TradeOrder, result: dict[str, Any] | None
    ) -> bool:
        """Return True when entry is a CONDITIONAL/algo order that hasn't fired yet.

        CONDITIONAL_LIMIT/CONDITIONAL_STOP entries return status=NEW with no real fill.
        Placing OCO against the stale target_price triggers Binance -2021 (#371).
        """
        order_type = str(order.type)
        if order_type not in (
            OrderType.CONDITIONAL_LIMIT.value,
            OrderType.CONDITIONAL_STOP.value,
        ):
            return False
        status = (result or {}).get("status")
        return status == "NEW"

    async def defer_oco_until_filled(
        self, order: TradeOrder, entry_order_id: str
    ) -> None:
        """Queue a CONDITIONAL entry for post-fill OCO placement.

        The monitor loop polls the entry order; on FILLED it captures avgPrice
        from the exchange and triggers OCO with the real entry price.
        """
        if not entry_order_id:
            self.logger.warning(
                f"⚠️ Cannot defer OCO for {order.symbol}: missing entry_order_id"
            )
            return
        self.pending_entries[entry_order_id] = {
            "order": order,
            "symbol": order.symbol,
            "entry_order_id": entry_order_id,
            "registered_at": time.time(),
        }
        self.logger.info(
            f"⏸️ OCO DEFERRED: entry {entry_order_id} ({order.symbol}) is CONDITIONAL/NEW — "
            f"waiting for FILLED before placing SL/TP. pending_count={len(self.pending_entries)}"
        )
        if not self.monitoring_active:
            await self.start_monitoring()

    async def _check_pending_entries(self) -> None:
        """Poll deferred entries; place their legs once the entry order has executed (#371, #915).

        A partially filled entry is not terminal: placing legs for the partial quantity would leave the rest
        uncovered, so it waits for FILLED. A cancelled or expired entry that executed a quantity gets legs for
        that quantity; one that executed nothing is dropped. Durable records (see ``tradeengine.pending_entries``)
        are re-adopted after a restart.
        """
        await pending_entries_module.PendingEntryProcessor(self).run()

    async def _cancel_orphaned_order(
        self, symbol: str, order_id: str, is_algo: bool
    ) -> None:
        """Cancel a single orphaned reconciled order, routing algo vs standard.

        Per #490: orphaned closePosition TP/SL orders discovered at startup are
        algo orders (disjoint from ``/openOrders``, #483) and MUST be cancelled
        via ``cancel_algo_order`` (``algoId``) — never ``cancel_order``
        (``orderId``), which returns ``APIError(-1102)``. Whether the order is an
        algo order is recorded at scan time (``sl_is_algo``/``tp_is_algo``); we
        never re-classify by id length. A ``-4029`` ("order does not exist")
        means it was already cancelled out-of-band — INFO, not ERROR (AC6).
        """
        from tradeengine.metrics import orphan_algo_cancel_total

        try:
            if is_algo:
                await self.exchange.cancel_algo_order(symbol, order_id)
            else:
                # NOTE: cancel_order signature is (symbol, order_id). The legacy
                # call here passed them swapped, which is what actually produced
                # the -1102 in production (orderId received a symbol string).
                await self.exchange.cancel_order(symbol, order_id)
            self.logger.info(f"🗑️  Cancelled orphaned order {order_id} for {symbol}")
            if is_algo:
                orphan_algo_cancel_total.labels(
                    outcome="succeeded", symbol=symbol
                ).inc()
        except Exception as cancel_err:
            code = getattr(cancel_err, "code", None)
            if is_algo and code == -4029:
                self.logger.info(
                    f"Orphaned algo order {order_id} for {symbol} already "
                    f"cancelled (-4029); nothing to do"
                )
                orphan_algo_cancel_total.labels(
                    outcome="not_found_4029", symbol=symbol
                ).inc()
            else:
                self.logger.warning(
                    f"Failed to cancel orphaned order {order_id}: {cancel_err}"
                )
                if is_algo:
                    orphan_algo_cancel_total.labels(
                        outcome="failed_other", symbol=symbol
                    ).inc()

    @staticmethod
    def _coerce_created_at(value: Any, fallback: float) -> float:
        """#972: return an epoch-seconds float for an OCO pair's created_at.

        Production code stores ``time.time()`` (a float), but tests and any
        future serialization path may present an int or an ISO-8601 string.
        Anything unparseable falls back to ``fallback`` (yielding age ~0)
        rather than raising and aborting the monitor cycle.
        """
        if isinstance(value, int | float):
            return float(value)
        if isinstance(value, str):
            try:
                # Accept trailing 'Z' as UTC.
                dt = datetime.fromisoformat(value.replace("Z", "+00:00"))
                return dt.timestamp()
            except ValueError:
                return fallback
        return fallback

    def _remove_oco_pair_age_series(self, symbol: str, position_side: str) -> None:
        """#972: drop the oco_pair_age_seconds series for a completed pair.

        prometheus_client raises KeyError if the (symbol, position_side) label
        set was never observed; that is benign here (the series may have already
        been removed on a prior cycle) so we swallow it. The OTel synchronous
        gauge has no per-series removal API — it simply stops receiving points
        for a label set, which the SDK ages out — so nothing to do there.
        """
        try:
            oco_pair_age_seconds.remove(symbol, position_side)
        except KeyError:
            pass

    async def _monitor_orders(self) -> None:
        """
        Monitor active orders for fills and trigger OCO logic
        This runs in a separate task
        NEW: Works with multiple OCO pairs per exchange position
        NEW (#371): Also drives deferred-OCO post-fill triggers via _check_pending_entries
        """

        self.logger.info("🔍 STARTING ORDER MONITORING (MULTI-STRATEGY MODE)")

        # Count total OCO pairs across all exchange positions
        total_pairs = sum(len(pairs) for pairs in self.active_oco_pairs.values())
        self.logger.info(
            f"Active OCO pairs: {total_pairs} across {len(self.active_oco_pairs)} positions"
        )

        while self.monitoring_active and (
            self.active_oco_pairs or self.pending_entries
        ):
            try:
                await self._monitor_iteration()

                # Wait before next check. #534: when the WS-wake flag is on,
                # sleep is interruptible — a FILLED SL/TP leg observed on the
                # user-data stream sets _oco_wake_event and we re-poll at once
                # (bounded by the same 2s ceiling as a backstop). When off,
                # behaviour is identical to the original fixed 2s poll.
                if settings.te_oco_ws_wake_enabled:
                    try:
                        await asyncio.wait_for(self._oco_wake_event.wait(), timeout=2)
                    except TimeoutError:
                        pass
                    finally:
                        self._oco_wake_event.clear()
                else:
                    await asyncio.sleep(2)  # Check every 2 seconds

            except Exception as e:
                self.logger.error(f"❌ ERROR IN ORDER MONITORING: {e}")
                await asyncio.sleep(5)  # Wait longer on error

        self.logger.info("🔍 ORDER MONITORING STOPPED")

    async def _monitor_iteration(self) -> None:
        """One OCO monitor pass (split out of ``_monitor_orders`` for #651)."""
        # #371: Drive deferred-OCO triggers for CONDITIONAL entries that have FILLED.
        await self._check_pending_entries()

        # Check each exchange position's OCO pairs. #651: under the per-side
        # lock, so a concurrent leg resize (cancel + re-place = new algoId)
        # is never observed half-done and mistaken for a fill.
        for exchange_position_key in list(self.active_oco_pairs.keys()):
            try:
                async with self.side_lock(exchange_position_key):
                    await self._monitor_position_key(exchange_position_key)
            except Exception as side_err:
                # One bad reply must not delay the other sides.
                self.logger.error(
                    f"OCO monitor skipped {exchange_position_key}: {side_err}"
                )

        # Clean up completed OCO pairs
        for exchange_position_key in list(self.active_oco_pairs.keys()):
            # #972: drop the age gauge series for pairs leaving the active
            # set (completed/cancelled/externally-closed) so they don't
            # report a frozen age forever. Remove the (symbol,
            # position_side) series when no active pair remains for it.
            active_pairs = [
                oco
                for oco in self.active_oco_pairs[exchange_position_key]
                if oco["status"] == "active"
            ]
            _active_label_pairs = {
                (oco["symbol"], oco["position_side"]) for oco in active_pairs
            }
            for _oco in self.active_oco_pairs[exchange_position_key]:
                _label_pair = (_oco["symbol"], _oco["position_side"])
                if _oco["status"] != "active" and (
                    _label_pair not in _active_label_pairs
                ):
                    self._remove_oco_pair_age_series(*_label_pair)

            if active_pairs:
                self.active_oco_pairs[exchange_position_key] = active_pairs
            else:
                # No active pairs left, remove the key
                del self.active_oco_pairs[exchange_position_key]

    async def _monitor_position_key(self, exchange_position_key: str) -> None:
        """Check the OCO pairs of one exchange side (caller holds its lock)."""
        oco_list = self.active_oco_pairs.get(exchange_position_key) or []
        if not oco_list:
            return

        # Get symbol for batch query
        symbol = oco_list[0]["symbol"] if oco_list else None
        if not symbol:
            return

        # #972: publish OCO pair age (seconds since the pair entered
        # active_oco_pairs). Set every cycle for each active pair so a
        # stuck/stale pair (>300s) is visible in Grafana. Dual-export
        # (prometheus + OTel) per the #415/#497 pattern. Guarded so a
        # malformed created_at can never abort the monitor cycle.
        _now = time.time()
        for _oco in oco_list:
            if _oco.get("status") != "active":
                continue
            try:
                _created = self._coerce_created_at(_oco.get("created_at"), _now)
                _age = _now - _created
                oco_pair_age_seconds.labels(
                    symbol=_oco["symbol"],
                    position_side=_oco["position_side"],
                ).set(_age)
                otel_oco_pair_age_seconds.set(
                    _age,
                    {
                        "symbol": _oco["symbol"],
                        "position_side": _oco["position_side"],
                    },
                )
            except Exception as _age_err:  # pragma: no cover - defensive
                self.logger.debug(
                    "oco_pair_age_seconds update skipped for "
                    f"{_oco.get('symbol')} {_oco.get('position_side')}: {_age_err}"
                )

        # Query all open orders for this symbol once
        # Use the robust combined list (Standard + Algo) to avoid ghost orders
        open_order_ids = await self.exchange.get_all_open_orders(symbol=symbol)

        # Check each OCO pair in this position
        for oco_info in oco_list:
            if oco_info["status"] != "active":
                continue

            sl_order_id = oco_info["sl_order_id"]
            tp_order_id = oco_info["tp_order_id"]

            # AC-4 (#352): orphaned entries have one side set to None.
            # Cancel whichever order still exists and mark completed.
            if oco_info.get("orphaned"):
                live_id = sl_order_id or tp_order_id
                # #490: route by the side that actually carries the
                # live order, using the algo-ness recorded at scan
                # time — never re-classify by id length.
                live_is_algo = (
                    oco_info.get("sl_is_algo")
                    if sl_order_id
                    else oco_info.get("tp_is_algo")
                )
                if live_id and live_id in open_order_ids:
                    await self._cancel_orphaned_order(
                        symbol, live_id, bool(live_is_algo)
                    )
                oco_info["status"] = "completed"
                continue

            # Check if orders still exist
            sl_exists = sl_order_id in open_order_ids
            tp_exists = tp_order_id in open_order_ids

            # Determine which order filled
            filled_order_id = None
            close_reason = "unknown"

            if not sl_exists and tp_exists:
                # Stop loss filled
                filled_order_id = sl_order_id
                close_reason = "stop_loss"
                self.logger.info(
                    f"🔴 SL TRIGGERED for strategy {oco_info.get('strategy_position_id')}"
                )
            elif sl_exists and not tp_exists:
                # Take profit filled
                filled_order_id = tp_order_id
                close_reason = "take_profit"
                self.logger.info(
                    f"🟢 TP TRIGGERED for strategy {oco_info.get('strategy_position_id')}"
                )
            elif not sl_exists and not tp_exists:
                # Both gone - OCO completed
                self.logger.info(
                    f"✅ OCO completed for strategy {oco_info.get('strategy_position_id')}"
                )
                oco_info["status"] = "completed"
                # #651: both legs vanished (a fill racing the sibling cancel,
                # or Binance swept them) — let the leg manager re-check the side.
                self._notify_leg_manager(
                    oco_info.get("symbol"), oco_info.get("position_side")
                )
                continue

            # If an order filled, cancel the other order and close the strategy position
            if filled_order_id:
                # #1059: the cancel below completes the pair before its exit order is read.
                oco_info["exit_unread"] = True
                try:
                    # Cancel the other order (OCO behavior)
                    # Note: position_id is legacy parameter (not used by _close_position_on_oco_completion)
                    # but kept for consistency with function signature
                    position_id = oco_info.get("position_id", "")
                    (
                        cancel_success,
                        cancel_reason,
                    ) = await self.cancel_other_order(
                        position_id=position_id,
                        filled_order_id=filled_order_id,
                        symbol=oco_info["symbol"],
                        position_side=oco_info["position_side"],
                    )

                    if cancel_success:
                        self.logger.info(
                            f"✅ OCO cancellation successful: {cancel_reason}"
                        )
                    else:
                        # Handle cancellation failure cases
                        # If cancellation fails because order already filled, this indicates
                        # a race condition where both SL and TP triggered simultaneously
                        # If cancellation fails for other reasons, log warning but proceed
                        # with position close to avoid leaving orphaned positions
                        if (
                            "already filled" in cancel_reason.lower()
                            or "not found" in cancel_reason.lower()
                        ):
                            self.logger.warning(
                                f"⚠️  OCO cancellation failed (order may already be filled): {cancel_reason}"
                            )
                        else:
                            self.logger.warning(
                                f"⚠️  OCO cancellation failed: {cancel_reason}. Proceeding with position close."
                            )

                    # Close position with strategy attribution
                    # Note: We proceed with position close even if cancellation failed to avoid
                    # leaving orphaned positions. The exchange will handle any remaining orders.
                    await self._close_position_on_oco_completion(
                        position_id=position_id,  # Legacy parameter, not used by function
                        filled_order_id=filled_order_id,
                        close_reason=close_reason,
                        oco_info=oco_info,
                        dispatcher=self.dispatcher,
                    )
                except Exception as e:
                    self.logger.error(f"❌ Failed to process OCO completion: {e}")
                finally:
                    oco_info.pop("exit_unread", None)
                    # #651: post-fill inversion guard + side sync. Runs even
                    # when the close bookkeeping above failed.
                    self._notify_leg_manager(
                        oco_info.get("symbol"),
                        oco_info.get("position_side"),
                        filled_order_id,
                    )

    def _resolve_strategy_position_id(
        self, oco_info: dict[str, Any], filled_order_id: str
    ) -> str | None:
        """#650: find the strategy position an OCO fill belongs to when the
        pair itself carries no ``strategy_position_id`` (pairs rebuilt by
        ``reconcile_from_exchange`` after a restart, pairs placed before the
        strategy position was mapped).

        Lookup order, all against open strategy positions:
        1. a position whose recorded SL/TP id is the filled algo id or its
           sibling (``set_strategy_position_orders`` stores the real algo ids
           after OCO placement, #424);
        2. the dispatcher's strategy-position -> durable-position mapping for
           the pair's ``position_id``;
        3. the only open strategy position on the pair's exchange side — the
           protective legs cover the whole side, so the fill closed it.
        """
        from tradeengine.strategy_position_manager import (
            strategy_position_manager as _spm,
        )

        positions = getattr(_spm, "strategy_positions", None)
        if not isinstance(positions, dict) or not positions:
            return None
        open_positions = {
            spid: pos
            for spid, pos in positions.items()
            if isinstance(pos, dict) and pos.get("status") == "open"
        }
        leg_ids = {
            str(x)
            for x in (
                filled_order_id,
                oco_info.get("sl_order_id"),
                oco_info.get("tp_order_id"),
            )
            if x
        }
        for spid, pos in open_positions.items():
            if (
                str(pos.get("sl_order_id") or "") in leg_ids
                or str(pos.get("tp_order_id") or "") in leg_ids
            ):
                return str(spid)

        pair_position_id = oco_info.get("position_id")
        mapping = getattr(self.dispatcher, "strategy_position_to_position", None)
        if pair_position_id and isinstance(mapping, dict):
            for spid, durable_id in mapping.items():
                if durable_id == pair_position_id and spid in open_positions:
                    return str(spid)

        side_key = f"{oco_info.get('symbol')}_{oco_info.get('position_side')}"
        on_side = [
            spid
            for spid, pos in open_positions.items()
            if pos.get("exchange_position_key") == side_key
        ]
        if len(on_side) == 1:
            return str(on_side[0])
        return None

    @classmethod
    def _oco_exit_ids(
        cls,
        filled_order_id: str,
        owning_oco: dict[str, Any],
        order_details: dict[str, Any],
    ) -> tuple[str | None, str | None]:
        """#838: (exit_order_id, exit_algo_id) for a filled OCO leg.

        A triggered conditional (algo) leg fills as a different, standard order: its exchange fills
        (``userTrades``) carry that order's ``orderId``, never the ``algoId``. ``exit_order_id`` is the
        filled order's id from the resolved order details; the ``algoId`` is kept apart in
        ``exit_algo_id``. When the fill could not be resolved, ``exit_order_id`` is None (unknown), never
        the algo id, which would not link to any fill. A standard (non-algo) leg's id is its order id.
        """
        leg_kind = (
            "tp" if str(filled_order_id) == str(owning_oco.get("tp_order_id")) else "sl"
        )
        if not cls._leg_is_algo(owning_oco, leg_kind):
            return str(filled_order_id), None
        resolved = (order_details or {}).get("orderId")
        if (
            not resolved
        ):  # #977: the algo read named the order, only the order read failed
            leg_id, actual_id = owning_oco.get("exit_actual_order", (None, None))
            resolved = actual_id if leg_id == str(filled_order_id) else None
        return (str(resolved) if resolved else None), str(filled_order_id)

    def _fetch_oco_exit_details(
        self, symbol: str, filled_order_id: str, owning_oco: dict[str, Any]
    ) -> dict[str, Any]:
        """Resolve an OCO fill through the endpoint matching its leg kind.

        Binance assigns an ``algoId`` to conditional legs, but the actual fill is
        a standard order identified by ``actualOrderId``.  Asking the standard
        endpoint for the algo id returns no fill and used to make every fallback
        look like a zero-P&L close.
        """
        client = self.exchange.client
        leg_kind = (
            "tp" if str(filled_order_id) == str(owning_oco.get("tp_order_id")) else "sl"
        )
        is_algo = self._leg_is_algo(owning_oco, leg_kind)
        if not is_algo:
            return client.futures_get_order(symbol=symbol, orderId=filled_order_id)

        algo_order = client._request_futures_api(
            "get",
            "algoOrder",
            signed=True,
            data={"symbol": symbol, "algoId": filled_order_id},
        )
        if isinstance(algo_order, list):
            algo_order = algo_order[0] if algo_order else {}
        actual_order_id = algo_order.get("actualOrderId")
        if not actual_order_id:
            # #981: the child order is not linked on the algo reply (yet). Read it once more, then find
            # the exit through the exchange's own trades; None of this ever guesses.
            reread = client._request_futures_api(
                "get",
                "algoOrder",
                signed=True,
                data={"symbol": symbol, "algoId": filled_order_id},
            )
            if isinstance(reread, list):
                reread = reread[0] if reread else {}
            actual_order_id = (reread or {}).get("actualOrderId")
            if not actual_order_id:
                details = self._resolve_algo_exit_from_trades(
                    symbol, filled_order_id, {**algo_order, **(reread or {})}
                )
                if details.get("orderId"):
                    owning_oco["exit_actual_order"] = (
                        str(filled_order_id),
                        str(details["orderId"]),
                    )
                return details
        # #977: kept, so a failed read of the order itself does not lose the exact order id.
        owning_oco["exit_actual_order"] = (str(filled_order_id), str(actual_order_id))
        return client.futures_get_order(symbol=symbol, orderId=actual_order_id)

    def _resolve_algo_exit_from_trades(
        self, symbol: str, algo_id: str, algo_order: dict[str, Any]
    ) -> dict[str, Any]:
        """#981: find the exit order of a triggered algo leg that has no ``actualOrderId``.

        Accepts only one exchange order: a trade of the algo's closing side (and position side) within
        60 s after the trigger, whose order is a FILLED reduce-only or close-position order of the algo's own type, while the algo shows as triggered. Two or no
        such orders raise ``LookupError`` (the close stays ``pnl_unknown``, never a guessed number).
        shortcut: a manual exit of the same side in that window makes it ambiguous, so it stays unknown.
        """
        client = self.exchange.client
        try:
            trigger_ms = int(
                algo_order.get("triggerTime") or algo_order.get("updateTime") or 0
            )
        except (TypeError, ValueError):
            trigger_ms = 0
        side = str(algo_order.get("side") or "").upper()
        if trigger_ms <= 0 or side not in ("BUY", "SELL"):
            raise LookupError(
                f"algo order {algo_id} has no actualOrderId and no trigger time or side"
            )
        if str(algo_order.get("algoStatus") or "").upper() not in (
            "TRIGGERING",
            "TRIGGERED",
            "FINISHED",
        ):
            raise LookupError(f"algo order {algo_id} is not shown as triggered")
        position_side = str(algo_order.get("positionSide") or "").upper()
        trades = client.futures_account_trades(
            symbol=symbol,
            startTime=trigger_ms - 2000,
            endTime=trigger_ms + 60000,
        )
        by_order: dict[str, list[dict[str, Any]]] = {}
        for trade in trades if isinstance(trades, list) else []:
            if str(trade.get("side") or "").upper() != side:
                continue
            ps = str(trade.get("positionSide") or "").upper()
            if position_side not in ("", "BOTH") and ps not in ("", position_side):
                continue
            if trade.get("orderId") in (None, ""):
                continue
            by_order.setdefault(str(trade["orderId"]), []).append(trade)
        if len(by_order) != 1:
            raise LookupError(
                f"algo order {algo_id} has no actualOrderId and {len(by_order)} "
                "candidate exit orders in its trigger window"
            )
        order_id, fills = next(iter(by_order.items()))
        details = client.futures_get_order(symbol=symbol, orderId=order_id)
        closes = details.get("closePosition") or details.get("reduceOnly")
        algo_type = str(algo_order.get("orderType") or "").upper()
        order_type = {
            str(v).upper() for v in (details.get("type"), details.get("origType")) if v
        }
        if (
            details.get("status") != "FILLED"
            or not closes
            or not algo_type
            or algo_type not in order_type
        ):
            # a manual reduce-only close of another type is not this leg's order
            raise LookupError(
                f"algo order {algo_id}: candidate order {order_id} is not a filled exit"
            )
        assets = {str(t.get("commissionAsset") or "") for t in fills}
        if len(assets) == 1 and "" not in assets:
            try:
                details = {
                    **details,
                    "commission": sum(float(t["commission"]) for t in fills),
                    "commission_asset": next(iter(assets)),
                    "trade_id": fills[-1].get("id"),
                }
            except (KeyError, TypeError, ValueError):
                pass  # no exact fee: the fee stays unknown, the price and pnl are still exact
        return details

    def note_exit_rp(
        self,
        order_id: Any,
        rp: Any,
        side_key: str | None = None,
        trade_id: Any = None,
        partial: bool = False,
    ) -> None:
        """Add one trade's exchange realized profit (``rp``) to its exit order (#891, #893).

        An exit can fill in several trades: ``rp`` and ``t`` of one update belong to one trade, so the
        order keeps the sum of its trades and every trade id, each counted once.
        Also indexed by exchange side ("SYMBOL_LONG") for the fallback in ``exit_rp``.
        ``partial``: the order still has quantity to fill, so ``exit_rp`` does not answer with it (#973).
        shortcut: in-memory, 512 orders, lost on restart (the OCO event then keeps a null pnl).
        """
        try:
            value = float(rp)
        except (TypeError, ValueError):
            return
        oid = str(order_id)
        tid = str(trade_id) if trade_id not in (None, "") else None
        store = self.__dict__.setdefault("_exit_rp", {})
        entry = store.get(oid)
        if entry is None:
            entry = store[oid] = {"rp": 0.0, "ids": [], "side": side_key}
            while len(store) > 512:
                old_id = next(iter(store))
                old = store.pop(old_id)
                self.__dict__.get("_exit_rp_by_side", {}).get(old["side"], {}).pop(
                    old_id, None
                )
        entry["partial"] = partial and entry.get("partial", True)  # filled stays filled
        if tid is None:
            if entry["rp"] or entry["ids"]:
                return  # no trade id: cannot tell a repeat from a new trade
        elif tid in entry["ids"]:
            return
        else:
            entry["ids"].append(tid)
        entry["rp"] += value
        if side_key:
            entry["side"] = side_key
            sides = self.__dict__.setdefault("_exit_rp_by_side", {}).setdefault(
                side_key, {}
            )
            now = time.monotonic()
            for k in [k for k, (ts, _) in sides.items() if now - ts > 120]:
                del sides[k]  # past the 120 s fallback window: exit_rp ignores it
            if not entry.get("claimed"):
                sides.setdefault(oid, [now, False])

    def note_exit_trade(self, order_obj: dict[str, Any]) -> None:
        """Add one trade of an exit order: its ``rp``, quantity, price and fee, each trade id once (#973)."""
        order_id = str(order_obj.get("i", ""))
        self.note_exit_rp(
            order_id,
            order_obj.get("rp"),
            f"{order_obj.get('s', '')}_{position_side_of(order_obj.get('ps'))}",
            order_obj.get("t"),
            partial=order_obj.get("X") == "PARTIALLY_FILLED",
        )
        fills = self.__dict__.setdefault("_exit_fills", EntryFillAggregator(512))
        fills.record(
            order_id,
            order_obj.get("t"),
            order_obj.get("L"),
            order_obj.get("l"),
            order_obj.get("n"),
            order_obj.get("N"),
        )
        entry = self.__dict__.get("_exit_rp", {}).get(order_id)
        try:
            cumulative = float(order_obj.get("z") or 0.0)
        except (TypeError, ValueError):
            return
        if entry is not None:
            entry["cumulative"] = max(cumulative, entry.get("cumulative", 0.0))

    def exit_trades_missing(self, order_id: Any) -> bool:
        """Whether the trades seen do not cover the order's cumulative quantity ``z`` (#975).

        The summed ``rp`` is then a part of the exit's result, not the result.
        """
        entry = self.__dict__.get("_exit_rp", {}).get(str(order_id)) or {}
        cumulative = entry.get("cumulative")
        return bool(cumulative) and self.exit_fill_totals(order_id, cumulative) is None

    def exit_fill_totals(
        self, order_id: Any, filled_quantity: float | None
    ) -> dict[str, Any] | None:
        """Quantity, average price, fee and trade ids over every trade of an exit order (#973).

        None when no trade was seen, or when the trades do not add up to ``filled_quantity`` (the order's
        cumulative quantity): a lost stream message must not turn a part of the exit into its total.
        With fees in several assets, the fee is the USDT part (the only one P&L sums count) and
        ``commission_by_asset`` holds every part (#977).
        """
        fills: EntryFillAggregator | None = self.__dict__.get("_exit_fills")
        totals = fills.aggregate(order_id) if fills is not None else None
        if totals is None:
            return None
        if filled_quantity and not math.isclose(
            totals["quantity"], filled_quantity, rel_tol=1e-6
        ):
            return None
        by_asset = totals["commission_by_asset"]
        if "USDT" in by_asset:
            totals["commission_total"] = by_asset["USDT"]
            totals["commission_asset"] = "USDT"
        return totals

    def exact_exit_fill_totals(
        self, order_id: Any, fetched_quantity: float | None
    ) -> dict[str, Any] | None:
        """The totals of one exit order by its exact id (#977).

        Without a fetched quantity, the stream's own cumulative quantity decides whether a trade is missing.
        """
        if fetched_quantity is None:
            entry = self.__dict__.get("_exit_rp", {}).get(str(order_id)) or {}
            if entry.get("partial"):
                return None  # the last message may be lost: cumulative is only a part
            fetched_quantity = entry.get("cumulative")
            if not fetched_quantity:
                return None  # nothing to check the trades against
        return self.exit_fill_totals(order_id, fetched_quantity)

    def claim_exit_rp(self, order_id: Any) -> None:
        """Mark an exit as published, so no other exit takes its ``rp`` by side (#893)."""
        entry = self.__dict__.get("_exit_rp", {}).get(str(order_id))
        seen = self.__dict__.get("_exit_rp_by_side", {}).get(
            (entry or {}).get("side"), {}
        )
        if entry is not None:
            entry["claimed"] = True
        seen.pop(str(order_id), None)  # claimed: never a fallback candidate again

    def exit_rp(
        self, *order_ids: Any, side_key: str | None = None
    ) -> tuple[float, str, Any, list[str]] | None:
        """Return ``(summed rp, stream order id, last trade id, every trade id)`` or None.

        An order id match is exact. The side fallback (the stream reports the actual order id, an algo leg
        is polled under its algo id) answers only when exactly one unclaimed exit of that side was seen in
        the last 120 s; with two or none it returns None, so no exit takes another exit's ``rp`` (#893).
        An exit that is still partially filled is never returned: its sum is not the exit's result (#973).
        """
        store = self.__dict__.get("_exit_rp", {})
        found = next(
            (str(o) for o in order_ids if o is not None and str(o) in store),
            None,
        )
        if found is None:
            now = time.monotonic()
            seen = self.__dict__.get("_exit_rp_by_side", {}).get(side_key, {})
            open_ids = [
                oid
                for oid, (ts, claimed) in seen.items()
                if now - ts <= 120 and not claimed and oid in store
            ]
            if len(open_ids) != 1:
                return None
            found = open_ids[0]
        entry = store[found]
        if entry.get("partial"):
            return None
        self.claim_exit_rp(found)
        ids = list(entry["ids"])
        return entry["rp"], found, (ids[-1] if ids else None), ids

    async def _close_position_on_oco_completion(
        self,
        position_id: str,
        filled_order_id: str,
        close_reason: str,
        oco_info: dict[str, Any],
        dispatcher,
    ) -> None:
        """Close ONLY the owning strategy's position when its OCO completes

        Args:
            position_id: Position identifier (legacy, not used with new structure)
            filled_order_id: The order ID that was filled (SL or TP)
            close_reason: 'take_profit' or 'stop_loss'
            oco_info: OCO pair information with strategy context
            dispatcher: Dispatcher instance
        """
        try:
            symbol = oco_info["symbol"]
            position_side = oco_info["position_side"]
            exchange_position_key = f"{symbol}_{position_side}"

            self.logger.info("🎯 STRATEGY OCO TRIGGERED - CLOSING OWNING STRATEGY ONLY")
            self.logger.info(f"  Symbol: {symbol}")
            self.logger.info(f"  Position Side: {position_side}")
            self.logger.info(f"  Close Reason: {close_reason}")
            self.logger.info(f"  Filled Order ID: {filled_order_id}")

            # NEW: Find which strategy's OCO filled
            owning_oco = oco_info  # This is already the owning OCO from _monitor_orders
            strategy_position_id = owning_oco.get("strategy_position_id")
            if not strategy_position_id:
                # #650: reconciled / unmapped pairs carry no strategy id —
                # resolve it from the filled algo id instead of giving up.
                strategy_position_id = self._resolve_strategy_position_id(
                    owning_oco, filled_order_id
                )
                if strategy_position_id:
                    owning_oco["strategy_position_id"] = strategy_position_id
                    self.logger.info(
                        f"  🔎 Resolved strategy position {strategy_position_id} "
                        f"for fill {filled_order_id} (pair had none)"
                    )

            # Use robust float conversion for all numeric fields from stored state
            try:
                raw_entry_price = owning_oco.get("entry_price")
                entry_price = (
                    float(raw_entry_price) if raw_entry_price is not None else 0.0
                )
            except (ValueError, TypeError):
                self.logger.warning(
                    f"⚠️ Invalid entry_price in OCO info: {owning_oco.get('entry_price')}"
                )
                entry_price = 0.0

            try:
                raw_quantity = owning_oco.get("quantity")
                exit_quantity = float(raw_quantity) if raw_quantity is not None else 0.0
            except (ValueError, TypeError):
                exit_quantity = 0.0

            strategy_id = "unknown"
            pnl = 0.0
            pnl_unknown = False

            if not strategy_position_id:
                # #650: never return early here — the paired-leg cancel and the
                # completion bookkeeping below must still run. The side's ghost
                # strategy rows (if any) are evicted by the #480 reconciler.
                self.logger.warning(
                    f"⚠️ No strategy position attributable to OCO fill "
                    f"{filled_order_id} ({exchange_position_key}, pair "
                    f"position_id={owning_oco.get('position_id')}) — skipping "
                    f"strategy close/P&L; protective-leg cleanup continues"
                )
                # #1059: the reconcilers book the rows; they get the leg's reason by its exit order.
                leg_details: dict[str, Any] = {}
                try:
                    leg_details = await asyncio.to_thread(
                        self._fetch_oco_exit_details,
                        symbol,
                        filled_order_id,
                        owning_oco,
                    )
                except Exception as e:
                    self.logger.warning(
                        "⚠️ Exit order of leg %s not readable: %s", filled_order_id, e
                    )
                note_leg_exit(
                    symbol,
                    self._oco_exit_ids(filled_order_id, owning_oco, leg_details)[0],
                    close_reason,
                )
            else:
                self.logger.info(
                    f"  🎯 Owning Strategy Position: {strategy_position_id}"
                )
                self.logger.info(f"  📍 Entry Price: ${entry_price:,.2f}")
                self.logger.info(f"  📊 Quantity: {exit_quantity}")

                # Step 1: Fetch filled order details from Binance
                order_details: dict[str, Any] = {}
                try:
                    order_details = self._fetch_oco_exit_details(
                        symbol, filled_order_id, owning_oco
                    )

                    # Extract exit data
                    exit_price = float(order_details.get("avgPrice", 0))
                    filled_quantity = float(order_details.get("executedQty", 0))

                    self.logger.info(f"  📤 Exit Price: ${exit_price:,.2f}")
                    self.logger.info(f"  📤 Filled Quantity: {filled_quantity}")

                except Exception as e:
                    self.logger.warning(
                        "⚠️ Unable to resolve OCO exit fill %s: %s; recording "
                        "pnl_unknown instead of zero",
                        filled_order_id,
                        e,
                    )
                    pnl_unknown = True
                    exit_price = None
                    filled_quantity = exit_quantity

                # Step 2: Calculate P&L using THIS strategy's entry price
                if pnl_unknown:
                    pnl = None
                elif position_side == "LONG":
                    pnl = (exit_price - entry_price) * filled_quantity
                else:  # SHORT
                    pnl = (entry_price - exit_price) * filled_quantity

                pnl_pct = (
                    (pnl / (entry_price * filled_quantity) * 100)
                    if pnl is not None and entry_price > 0 and filled_quantity > 0
                    else 0.0
                )

                self.logger.info("  💰 P&L Calculation:")
                self.logger.info(f"     Entry: ${entry_price:,.2f}")
                if exit_price is None:
                    self.logger.info("     Exit: unknown")
                else:
                    self.logger.info(f"     Exit: ${exit_price:,.2f}")
                self.logger.info(f"     Quantity: {filled_quantity}")
                if pnl is None:
                    self.logger.info("     Gross P&L: unknown")
                else:
                    self.logger.info(f"     Gross P&L: ${pnl:,.2f} ({pnl_pct:+.2f}%)")

                # Step 3: Close ONLY this strategy's position
                from tradeengine.strategy_position_manager import (
                    strategy_position_manager,
                )

                # Get strategy_id from position manager
                if strategy_position_manager:
                    # Get the position to extract strategy_id
                    strategy_pos = strategy_position_manager.get_strategy_position(
                        strategy_position_id
                    )
                    if strategy_pos:
                        strategy_id = strategy_pos.get("strategy_id", "unknown")

                    exit_order_id, exit_algo_id = self._oco_exit_ids(
                        filled_order_id, owning_oco, order_details
                    )
                    # #1059: the other rows this leg closed are booked by the reconcilers.
                    note_leg_exit(symbol, exit_order_id, close_reason)
                    # #975: a fetched order carries no fee; the stream has it, by exact order id.
                    exit_fee = order_details.get("commission")
                    exit_fee_asset = order_details.get("commission_asset")
                    exit_fee_by_asset: dict[str, float] | None = None
                    fetched_quantity = None if pnl_unknown else filled_quantity
                    if exit_fee is None and exit_order_id:
                        seen = self.exact_exit_fill_totals(
                            exit_order_id, fetched_quantity
                        )
                        if seen:
                            exit_fee = seen["commission_total"]
                            exit_fee_asset = seen["commission_asset"]
                            exit_fee_by_asset = seen["commission_by_asset"]
                    closure = await strategy_position_manager.close_strategy_position(
                        strategy_position_id=strategy_position_id,
                        exit_price=exit_price,
                        exit_quantity=filled_quantity,
                        close_reason=close_reason,
                        exit_order_id=exit_order_id,
                        exit_algo_id=exit_algo_id,
                        pnl_unknown=pnl_unknown,
                        exit_fee=exit_fee,
                        exit_fee_asset=exit_fee_asset,
                        trade_id=str(order_details.get("trade_id", "")) or None,
                    )

                    self.logger.info(
                        f"✅ Strategy position {strategy_position_id} ({strategy_id}) "
                        f"closed: {close_reason}, P&L: "
                        f"{'unknown' if pnl is None else f'${pnl:,.2f}'}"
                    )

                    position_manager = getattr(dispatcher, "position_manager", None)
                    if known_strategy(strategy_id) is None:
                        strategy_id = await self._closing_strategy_id(
                            closure, owning_oco.get("position_id"), position_manager
                        )

                    # #531: publish a `filled` execution event for the OCO exit.
                    # This is the only place with the real exit fill (price, qty,
                    # PnL) fetched from futures_get_order. Best-effort: a NATS or
                    # publisher failure must never propagate into the close path.
                    # #891: a failed fetch leaves pnl None; the stream's rp fills the event only.
                    # #973: a fetched order has no trade ids and no fee; the stream has them, by exact order id.
                    stream_rp = self.exit_rp(
                        exit_order_id,
                        filled_order_id,
                        side_key=exchange_position_key if pnl is None else None,
                    )
                    stream_fills = (
                        self.exit_fill_totals(stream_rp[1], filled_quantity)
                        if stream_rp
                        else None
                    )
                    if stream_rp and stream_rp[1] in (exit_order_id, filled_order_id):
                        # The last trade can arrive during the close: read again, by exact order id only.
                        seen = self.exact_exit_fill_totals(
                            stream_rp[1], fetched_quantity
                        )
                        if exit_fee is None and seen:  # the row books it too
                            exit_fee = seen["commission_total"]
                            exit_fee_asset = seen["commission_asset"]
                            exit_fee_by_asset = seen["commission_by_asset"]
                    event_fee, event_fee_asset = exit_fee, exit_fee_asset
                    event_fee_by_asset = exit_fee_by_asset
                    if event_fee is None and stream_fills:
                        event_fee = stream_fills["commission_total"]
                        event_fee_asset = stream_fills["commission_asset"]
                        event_fee_by_asset = stream_fills["commission_by_asset"]
                    # #975: a lost message leaves a part of the rp, which is not the exit's result.
                    trades_missing = (
                        pnl is None
                        and stream_rp is not None
                        and self.exit_trades_missing(stream_rp[1])
                    )
                    stream_pnl = (
                        stream_rp[0] if stream_rp and not trades_missing else None
                    )
                    await self._emit_oco_exit_filled_event(
                        closure=closure or {},
                        strategy_id=strategy_id,
                        symbol=symbol,
                        exit_price=exit_price,
                        filled_quantity=filled_quantity,
                        pnl=pnl if pnl is not None else stream_pnl,
                        exit_key_order_id=(stream_rp or (None, None))[1],
                        stream_trade_ids=(
                            stream_rp[3]
                            if stream_rp and (pnl is None or stream_fills)
                            else None
                        ),
                        pnl_unavailable_reason=(
                            None
                            if pnl is not None
                            else "no_exact_exit_rp"
                            if stream_rp is None
                            else "incomplete_exit_trades"
                            if trades_missing
                            else None
                        ),
                        filled_order_id=exit_order_id or filled_order_id,
                        close_reason=close_reason,
                        fee=event_fee,
                        fee_asset=event_fee_asset,
                        fee_by_asset=event_fee_by_asset,
                        trade_id=str(order_details.get("trade_id", "")) or None,
                        closed_by_strategy_id=known_strategy(strategy_id),
                        trigger_price=(
                            (strategy_pos or {}).get(
                                "stop_loss_price"
                                if close_reason == "stop_loss"
                                else "take_profit_price"
                            )
                            if close_reason in ("stop_loss", "take_profit")
                            else None
                        ),
                    )

                    # Persist the real exchange fill against the durable position
                    # row. The strategy-position id is only a virtual attribution
                    # key, while OCO ``position_id`` is the MySQL row key.
                    row_id = str(owning_oco.get("position_id") or "")
                    if row_id.startswith("reconciled"):
                        # #1028: a pair rebuilt after a restart has a made-up id; the strategy row has the real one
                        row_id = str((strategy_pos or {}).get("position_id") or row_id)
                    if row_id and position_manager is not None:
                        await position_manager.record_position_close(
                            position_id=row_id,
                            exit_price=exit_price,
                            exit_qty=filled_quantity,
                            exit_order_id=str(exit_order_id or filled_order_id),
                            exit_time=datetime.now(UTC),
                            close_reason=close_reason,
                            commission=float(exit_fee)
                            if exit_fee is not None
                            else None,
                            trade_id=str(order_details.get("trade_id", "")) or None,
                            fee_asset=exit_fee_asset,
                            closed_by_strategy_id=known_strategy(strategy_id),
                            pnl_unknown=pnl_unknown,
                            **_mixed_fee("commission_by_asset", exit_fee_by_asset),
                        )

            # Step 4: Cancel the paired order (TP if SL filled, SL if TP filled)
            other_leg = "sl" if filled_order_id == owning_oco["tp_order_id"] else "tp"
            other_order_id = owning_oco.get(f"{other_leg}_order_id")

            if owning_oco.get("surviving_leg_gone"):
                # cancel_other_order already confirmed the sibling gone through
                # the endpoint matching its kind (#650) — no second cancel.
                pass
            elif other_order_id:
                other_is_algo = self._leg_is_algo(owning_oco, other_leg)
                try:
                    # #650: route by leg kind (see cancel_other_order). The old
                    # cancel_order() call tried /order first and depended on
                    # its -2011 fallback to reach the algo endpoint.
                    await self._cancel_leg_by_kind(
                        symbol, other_order_id, other_is_algo
                    )
                    self.logger.info(f"✅ Cancelled paired order: {other_order_id}")
                except Exception as e:
                    if self._cancel_error_is_gone(e, other_is_algo):
                        self.logger.info(
                            f"Paired order {other_order_id} already gone: {e}"
                        )
                    else:
                        self.logger.warning(
                            f"⚠️ Failed to cancel paired order {other_order_id}: {e}"
                        )

            # Step 5: Mark this OCO as completed
            owning_oco["status"] = "completed"

            # Step 6: Export Prometheus metrics
            from tradeengine.metrics import (
                active_oco_pairs_per_position,
                strategy_pnl_realized,
                strategy_sl_triggered_total,
                strategy_tp_triggered_total,
            )

            if close_reason == "take_profit":
                strategy_tp_triggered_total.labels(
                    strategy_id=strategy_id, symbol=symbol, exchange="binance"
                ).inc()
            elif close_reason == "stop_loss":
                strategy_sl_triggered_total.labels(
                    strategy_id=strategy_id, symbol=symbol, exchange="binance"
                ).inc()

            if pnl_unknown:
                oco_exit_pnl_unknown_total.labels(
                    symbol=symbol, close_reason=close_reason
                ).inc()
            elif strategy_position_id:
                strategy_pnl_realized.labels(
                    strategy_id=strategy_id,
                    close_reason=close_reason,
                    exchange="binance",
                ).observe(pnl)

            # Update active OCO pairs gauge
            if exchange_position_key in self.active_oco_pairs:
                active_count = len(
                    [
                        o
                        for o in self.active_oco_pairs[exchange_position_key]
                        if o["status"] == "active"
                    ]
                )
                active_oco_pairs_per_position.labels(
                    symbol=symbol, position_side=position_side, exchange="binance"
                ).set(active_count)

            self.logger.info(
                f"✅ STRATEGY {strategy_position_id} CLOSED: {close_reason}, P&L: "
                f"{'unknown' if pnl is None else f'${pnl:,.2f}'}"
            )

        except Exception as e:
            self.logger.error(
                f"❌ Error closing position {position_id}: {e}", exc_info=True
            )
            raise

    async def _closing_strategy_id(
        self, closure: Any, position_id: Any, position_manager: Any
    ) -> str:
        """The strategy of a closed OCO position the engine does not know in memory (#969).

        "unknown" when neither the closed strategy position nor the position row names one. Never raises: the
        paired-leg cancel still has to run after this.
        """
        found = known_strategy((closure or {}).get("strategy_id"))
        if found is None and position_id and position_manager is not None:
            try:
                found = known_strategy(
                    await position_manager.position_strategy_id(str(position_id))
                )
            except Exception as read_error:
                self.logger.warning(
                    "Strategy of position %s not readable at OCO close: %s",
                    position_id,
                    read_error,
                )
        return found or "unknown"

    async def _emit_oco_exit_filled_event(
        self,
        *,
        closure: dict[str, Any],
        strategy_id: str,
        symbol: str,
        exit_price: float,
        filled_quantity: float,
        pnl: float,
        filled_order_id: str,
        close_reason: str,
        fee: float | None = None,
        fee_asset: str | None = None,
        fee_by_asset: dict[str, float] | None = None,
        trade_id: str | None = None,
        closed_by_strategy_id: str | None = None,
        trigger_price: float | None = None,
        exit_key_order_id: str | None = None,
        stream_trade_ids: list[str] | None = None,
        pnl_unavailable_reason: str | None = None,
    ) -> None:
        """Publish a `filled` execution event for a completed OCO exit (#531).

        ``trigger_price`` is the stop-loss or take-profit price of the leg that filled: the intended price the
        event's ``slippage_bp`` is measured against (petrosa-data-manager#561).

        The OCO close path is one of the two async producers that actually
        know a fill happened (the other being the user-data stream). Prior to
        #531 it computed exit price/qty/PnL and emitted Prometheus metrics but
        never published an execution event, so ``execution_events`` recorded
        zero fills in production.

        Best-effort: any failure is swallowed. A NATS or publisher error must
        never propagate into the position-close path.
        """
        try:
            decision_id = closure.get("decision_id")
            if not decision_id:
                # The data-manager consumer drops events with an empty
                # decision_id (execution_event.py:88). Without it the event
                # would be silently discarded; log so the gap is visible.
                self.logger.warning(
                    "#531: OCO exit for %s (%s) has no decision_id on the "
                    "strategy position — `filled` event will be dropped by the "
                    "data-manager consumer. Ensure decision_id is persisted at "
                    "position open.",
                    closure.get("strategy_position_id"),
                    strategy_id,
                )
            exit_side = exit_order_side(closure.get("side")) or str(
                closure.get("side") or ""
            )
            trigger = (
                close_reason if close_reason in ("stop_loss", "take_profit") else None
            )
            telemetry = fill_cost_fields(
                symbol=symbol,
                side=exit_side,
                order_type="market",
                fill_price=exit_price,
                quantity=filled_quantity,
                fee=fee,
                fee_asset=fee_asset,
                intended_price=trigger_price if trigger else None,
                trigger=trigger,
                reduce_only=True,
            )
            record_fill_metrics(
                str(filled_order_id or ""),
                telemetry,
                role=trigger or "manual_close",
                side=exit_side,
                liquidity="taker",
            )
            await execution_event_publisher.publish(
                event_type="filled",
                strategy_id=strategy_id,
                order_id=str(filled_order_id or ""),
                reason=f"oco_exit_{close_reason}",
                decision_id=decision_id,
                extra={
                    "symbol": symbol,
                    # ``closure["side"]`` is the position side (LONG/SHORT); the event carries the closing
                    # order side (buy/sell) and the position side separately (petrosa-tradeengine#743).
                    "side": exit_order_side(closure.get("side")) or closure.get("side"),
                    "position_side": position_side_of(closure.get("side")),
                    "fill_price": exit_price,
                    "price": exit_price,
                    "fill_quantity": filled_quantity,
                    "fill_qty": filled_quantity,
                    "pnl": pnl,
                    "fee": fee,
                    "fee_asset": fee_asset,
                    "fee_status": "known" if fee is not None else "unknown",
                    "trade_id": trade_id
                    or (stream_trade_ids[-1] if stream_trade_ids else None),
                    "trade_ids": (
                        [str(trade_id)]
                        if trade_id
                        else (list(stream_trade_ids) if stream_trade_ids else None)
                    ),
                    **(
                        {"pnl_unavailable_reason": pnl_unavailable_reason}
                        if pnl is None and pnl_unavailable_reason
                        else {}
                    ),
                    "closed_by_strategy_id": closed_by_strategy_id,
                    "exchange_trade_time": closure.get("trade_time"),
                    "close_reason": close_reason,
                    **telemetry,
                    **_mixed_fee_fields(fee_by_asset),
                    # petrosa_k8s#1130: an SL/TP trigger is always a full,
                    # reduce_only exit of the strategy position — lets CIO's
                    # execution.events.> listener call
                    # portfolio_tracker.record_exit / position_review_loop
                    # .remove_position without guessing from event_type alone.
                    "reduce_only": True,
                    "position_status": closure.get("position_status"),
                },
                # petrosa_k8s#1130/#1127: round-trip the CIO-assigned position_id
                # so the CIO listener can map this exit back to the PositionKey
                # it registered at admission time.
                client_order_id=closure.get("client_order_id"),
                # #891: same key as the protective-leg fill event, so one exit order publishes once.
                idempotency_key=(
                    f"exit_fill:{exit_key_order_id or filled_order_id}"
                    if (exit_key_order_id or filled_order_id)
                    else None
                ),
            )
        except Exception as emit_err:
            self.logger.warning(
                "#531: failed to publish OCO-exit `filled` event for %s: %s",
                strategy_id,
                emit_err,
            )


class Dispatcher:
    """Central dispatcher for trading operations with distributed state management"""

    def __init__(self, exchange: Any = None) -> None:
        self.settings = Settings()
        self.order_manager = OrderManager()
        self.position_manager = PositionManager(exchange=exchange)
        self.signal_aggregator = SignalAggregator()
        self.exchange = exchange
        self.logger = get_logger(__name__)
        self.execution_observability = TradeExecutionObservability(self.logger)
        self.trading_idle = TradingIdleTracker()

        # Initialize OCO Manager for SL/TP order management
        self.oco_manager = OCOManager(exchange, self.logger, self)

        # #651: lifecycle manager for explicit-quantity protective legs
        # (resize on side-size change, cancel when flat, inversion guard).
        # Started in initialize() once the OCO pairs are reconciled.
        self.protective_leg_manager = ProtectiveLegManager(
            exchange,
            self.oco_manager,
            logger_=self.logger,
            on_leg_replaced=self._on_protective_leg_replaced,
        )

        # Initialize Leverage Bound Guard (FR64, P6.4)
        self.leverage_bound_guard = LeverageBoundGuard()
        # The live trading-config manager, set by the API lifespan (tradeengine/api.py) once it exists; until then
        # (and in tests) `_live_config_manager` falls back to the one the config routes hold, else the code defaults.
        self.config_manager: Any = None

        # #599: applies the leverage actually carried on each signal/order
        # (falling back to settings.te_default_leverage when absent) right
        # before order execution, instead of the removed startup loop that
        # blindly forced 10x on every symbol regardless of any decision.
        self.leverage_manager = LeverageManager(
            binance_client=getattr(exchange, "client", None) if exchange else None,
            cache_ttl_minutes=self.settings.te_leverage_cache_ttl_minutes,
        )

        # Duplicate signal detection cache
        # Format: {signal_id: timestamp} - stores signal IDs with their reception time
        self.signal_cache: dict[str, float] = {}
        self.signal_cache_ttl = (
            10  # Cache TTL in seconds (signals older than this are considered unique)
        )
        self.signal_cache_cleanup_interval = 300  # Cleanup every 5 minutes

        # NEW: Accumulation cooldown tracking
        # Format: {(symbol, side): timestamp} - tracks last accumulation time per position
        self.last_accumulation_time: dict[tuple[str, str], float] = {}
        self.last_cache_cleanup = time.time()

        # Signal to order mapping for strategy position tracking
        # Format: {order_id: Signal} - stores signals for strategy position creation
        self.order_to_signal: dict[str, Signal] = {}

        # NEW: Order to strategy position mapping for OCO attribution
        # Format: {order_id: strategy_position_id} - maps orders to their strategy positions
        self.order_to_strategy_position: dict[str, str] = {}
        # Strategy positions are virtual; retain the durable exchange-position
        # id needed by the close persistence path.
        self.strategy_position_to_position: dict[str, str] = {}

        # #546: exchange order id -> Signal, registered synchronously the instant
        # execute_order() returns an exchange order_id — well before
        # create_strategy_position()'s persistence pipeline (which can take
        # seconds or time out) populates strategy_positions. The user-data-stream
        # FILLED event (near-instant WS delivery) races ahead of that slower
        # REST-driven path and needs strategy_id/decision_id immediately to avoid
        # publishing a `filled` execution event with decision_id=None, which the
        # data-manager consumer silently drops. Bounded size via FIFO eviction
        # in _register_pending_fill_signal(); entries are removed once
        # consumed by _on_user_data_fill or once create_strategy_position
        # completes (see _consume_pending_fill_signal()).
        self.exchange_order_id_to_signal: dict[str, Signal] = {}
        # #737: the entry's position identity, known before the order is placed. The user-data fill can
        # beat both the REST response and create_strategy_position(); keyed by the client order id the
        # exchange echoes on every update (and, once the REST response lands, by the exchange order id).
        self.pending_entry_by_client_id: dict[str, dict[str, Any]] = {}
        self.exchange_order_id_to_position: dict[str, str] = {}
        self._background_tasks: set[asyncio.Task[Any]] = set()

        self.user_data_consumer: UserDataStreamConsumer | None = None
        # #480 — periodic ghost-position eviction for the strategy-layer
        # tracker.  Started after user_data_consumer wires the truth store.
        self.strategy_position_reconciler: StrategyPositionReconciler | None = None
        self.exchange_daily_publisher: Any = None
        self.exchange_daily_publish_task: asyncio.Task[Any] | None = None

        # #481 AC5 — open/close thrash circuit-breaker. Per-symbol sliding
        # window that blocks un-audited close emissions once they exceed
        # TE_THRASH_MAX_CYCLES within TE_THRASH_WINDOW_MINUTES (defaults 2/10).
        self.thrash_breaker = ThrashCircuitBreaker(
            max_cycles=int(os.getenv("TE_THRASH_MAX_CYCLES", "2")),
            window_minutes=int(os.getenv("TE_THRASH_WINDOW_MINUTES", "10")),
        )

        # Initialize Heartbeat Monitor for ecosystem fail-safe (AC: Gate behind nats_enabled)
        self.heartbeat_monitor = None
        if self.settings.nats_enabled:
            from shared.constants import NATS_URL

            # tradeengine#533: enable restricted-mode persistence when the
            # feature flag is on. The MongoDB handle is resolved lazily from the
            # already-booted distributed_lock_manager at start() time.
            persist_enabled = str(
                getattr(self.settings, "te_heartbeat_persist_enabled", "off")
            ).strip().lower() not in ("", "off", "false", "0")
            self.heartbeat_monitor = HeartbeatMonitor(
                nats_url=NATS_URL,
                subject=self.settings.nats_topic_heartbeat,
                persist_enabled=persist_enabled,
            )

    async def initialize(self) -> None:
        """Initialize dispatcher components with distributed state management"""
        try:
            await self.execution_observability.start()
            # Initialize distributed lock manager first
            await distributed_lock_manager.initialize()

            # Initialize components
            await self.order_manager.initialize()
            await self.position_manager.initialize()

            # Start heartbeat monitor (AC: Check if initialized)
            if self.heartbeat_monitor:
                await self.heartbeat_monitor.start()

            # CRITICAL FIX: Initialize strategy position manager in background
            # Data-manager connection attempts can take 3+ minutes and will block startup
            # Move to background task so NATS consumer can start immediately
            import asyncio

            async def init_strategy_position_manager_async() -> None:
                """Initialize strategy position manager in background"""
                try:
                    self.logger.info(
                        "Starting strategy position manager initialization in background..."
                    )
                    await strategy_position_manager.initialize()
                    self.logger.info(
                        "✅ Strategy position manager initialized successfully"
                    )
                except Exception as store_error:
                    self.logger.warning(
                        f"⚠️ Strategy position manager initialization failed (data-manager unavailable): {store_error}"
                    )
                    self.logger.warning(
                        "Position tracking remains available through data-manager (MongoDB)"
                    )

            # Start initialization in background (don't await)
            asyncio.create_task(init_strategy_position_manager_async())
            self.logger.info(
                "Strategy position manager initialization started in background"
            )

            # #634: reconcile exchange state at boot instead of trusting the
            # pre-#599 10x values left on symbols that have not traded recently.
            if self.exchange:
                self.leverage_manager.binance_client = getattr(
                    self.exchange, "client", None
                )
            if self.exchange and getattr(self.exchange, "client", None):
                from shared.constants import SUPPORTED_SYMBOLS

                try:
                    await self.leverage_manager.reconcile_symbols(
                        SUPPORTED_SYMBOLS, self.settings.te_default_leverage
                    )
                except Exception as leverage_error:
                    self.logger.warning(
                        "Leverage startup reconciliation failed (non-fatal): %s",
                        leverage_error,
                    )

            # #599: the previous startup step here blindly forced 10x
            # leverage on every SUPPORTED_SYMBOLS at boot, regardless of what
            # any signal's leverage decision would later require — that
            # hardcoded value is exactly what silently overrode CIO's
            # leverage arbitration. Leverage is now applied per-order in
            # _execute_order_with_consensus() using the leverage carried on
            # the signal (falling back to settings.te_default_leverage), via
            # self.leverage_manager. No blanket startup pass is needed.
            if self.exchange:
                self.logger.info(
                    "🔧 Leverage will be applied per-order from each signal "
                    "(fallback: %sx) — no blanket startup pass (#599).",
                    self.settings.te_default_leverage,
                )

            # STARTUP OCO RECONCILIATION: Rebuild active_oco_pairs from live Binance state
            # This prevents ghost-order errors (-2013/-1102) after pod restarts
            if self.exchange:
                try:
                    await self.oco_manager.reconcile_from_exchange()
                except Exception as reconcile_err:
                    self.logger.warning(
                        f"⚠️ OCO reconciliation failed (non-fatal): {reconcile_err}"
                    )

            # #651: protective-leg lifecycle. The startup sweep runs after the
            # OCO reconciliation (so tracked pairs are known): it cancels legs
            # left on flat sides, resizes/dedups explicit legs and migrates
            # legacy closePosition legs; then the event/periodic loop starts.
            _leg_mode = protective_leg_mode()
            try:
                from tradeengine.metrics import set_protective_leg_mode

                set_protective_leg_mode(_leg_mode)
            except Exception:
                self.logger.debug("protective-leg mode metric failed", exc_info=True)
            self.logger.info(f"🛡️ Protective-leg mode: {_leg_mode} (#651)")
            if self.exchange and getattr(self.exchange, "client", None) is not None:
                try:
                    await self.protective_leg_manager.start()
                except Exception as leg_err:
                    self.logger.warning(
                        f"⚠️ Protective-leg manager failed to start (non-fatal): {leg_err}"
                    )

            if self.exchange and self.exchange.client:
                # #531: wire the entry-fill callback so ORDER_TRADE_UPDATE
                # FILLED events on the user-data stream publish a `filled`
                # execution event. This is the general fix that captures entry
                # fills (the OCO path only covers SL/TP exits).
                self.user_data_consumer = UserDataStreamConsumer(
                    self.exchange, on_fill=self._on_user_data_fill
                )
                # #651: ACCOUNT_UPDATE position changes schedule a protective-
                # leg sync for the changed sides (resize/cancel promptly, even
                # for changes made outside the engine).
                _set_trade_cb = getattr(
                    self.user_data_consumer.store, "set_on_trade", None
                )
                if callable(_set_trade_cb):
                    _set_trade_cb(self._on_user_data_trade)
                _set_pos_cb = getattr(
                    self.user_data_consumer.store, "set_on_position_change", None
                )
                if callable(_set_pos_cb):
                    _set_pos_cb(self._on_exchange_position_change)
                await self.user_data_consumer.start()
                # AC2/AC4 (#459 — 446-C): inject the live ExchangeTruthStore into
                # PositionManager and StrategyPositionManager so risk reads can
                # source from the exchange when TE_EXCHANGE_TRUTH_STORE_ENABLED=on.
                self.position_manager.exchange_truth_store = (
                    self.user_data_consumer.store
                )
                strategy_position_manager.exchange_truth_store = (
                    self.user_data_consumer.store
                )

                # #480 — start the strategy-layer ghost reconciler now that
                # the truth store is available.  AC1 runs an immediate pass
                # inside start() so any positions left over from a previous
                # boot get reconciled before the dispatcher accepts work.
                # #831: read the closing fills (userTrades, read-only) so an
                # externally closed row records the exchange's realized P&L.
                self.strategy_position_reconciler = StrategyPositionReconciler(
                    strategy_pos_manager=strategy_position_manager,
                    store=self.user_data_consumer.store,
                    fills_fetcher=getattr(
                        self.exchange, "fetch_user_trades_since", None
                    ),
                    # #837: after a restart, load the persisted open rows that
                    # cover the exchange's positions (covered rows only).
                    persisted_loader=lambda: _load_persisted_open_strategy_rows(
                        self.position_manager.position_records
                    ),
                    leg_fill_pending=self.oco_manager.leg_fill_pending,
                )
                try:
                    await self.strategy_position_reconciler.start()
                except Exception as recon_err:
                    # Reconciler is a safety net — never block startup if
                    # the first pass hiccups (e.g. truth store still warming
                    # up).  The periodic loop will pick up on the next tick.
                    self.logger.warning(
                        "StrategyPositionReconciler start failed (non-fatal): %s",
                        recon_err,
                    )

                # #693: the exchange is the source of truth for the daily ledger.
                # The lease makes this scheduled job leader-only across replicas.
                from tradeengine.services.data_manager_client import DataManagerClient
                from tradeengine.services.exchange_daily_publisher import (
                    ExchangeDailyPublisher,
                )

                self.exchange_daily_publisher = ExchangeDailyPublisher(
                    self.exchange, DataManagerClient()
                )
                self.exchange_daily_publish_task = asyncio.create_task(
                    self._exchange_daily_publish_loop()
                )

            self.logger.info(
                "Dispatcher initialized successfully with distributed state management"
            )
        except Exception as e:
            self.logger.error(f"Dispatcher initialization error: {e}")
            raise

    async def close(self) -> None:
        """Close dispatcher components"""
        try:
            if self.exchange_daily_publish_task is not None:
                self.exchange_daily_publish_task.cancel()
                try:
                    await self.exchange_daily_publish_task
                except asyncio.CancelledError:
                    pass
                self.exchange_daily_publish_task = None
            if self.exchange_daily_publisher is not None:
                await self.exchange_daily_publisher.data_manager.disconnect()
            await self.execution_observability.stop()
            if self.heartbeat_monitor is not None:
                await self.heartbeat_monitor.stop()
            _leg_manager = getattr(self, "protective_leg_manager", None)
            if _leg_manager is not None:
                await _leg_manager.stop()
            if self.strategy_position_reconciler is not None:
                await self.strategy_position_reconciler.stop()
            if self.user_data_consumer is not None:
                await self.user_data_consumer.stop()
            await self.order_manager.close()
            await self.position_manager.close()
            await distributed_lock_manager.close()
            self.logger.info("Dispatcher closed successfully")
        except Exception as e:
            self.logger.error(f"Dispatcher close error: {e}")

    async def _exchange_daily_publish_loop(self) -> None:
        """Publish exchange truth on a bounded cadence while holding the leader lease."""
        cadence = max(60, int(os.getenv("TE_LEDGER_PUBLISH_INTERVAL_SECONDS", "900")))
        while True:
            try:
                await distributed_lock_manager.execute_with_lock(
                    "tradeengine-ledger-publisher",
                    self.exchange_daily_publisher.run_cycle,
                )
            except LockHeldError:
                self.logger.debug(
                    "Exchange ledger publish skipped: another leader owns the lease"
                )
            except LockUnavailableError:
                self.logger.warning(
                    "Exchange ledger publish skipped: leader lease unavailable"
                )
            except asyncio.CancelledError:
                raise
            except Exception:
                self.logger.exception("Exchange ledger publisher cycle failed")
            await asyncio.sleep(cadence)

    async def health_check(self) -> dict[str, Any]:
        """Check dispatcher health with distributed state info"""
        try:
            # Check if components have health_check methods
            order_manager_health = {"status": "unknown"}
            position_manager_health = {"status": "unknown"}
            distributed_lock_health = {"status": "unknown"}

            if hasattr(self.order_manager, "health_check"):
                order_manager_health = await self.order_manager.health_check()
            else:
                order_manager_health = {"status": "healthy", "type": "order_manager"}

            if hasattr(self.position_manager, "health_check"):
                position_manager_health = await self.position_manager.health_check()
            else:
                position_manager_health = {
                    "status": "healthy",
                    "type": "position_manager",
                }

            if hasattr(distributed_lock_manager, "health_check"):
                distributed_lock_health = await distributed_lock_manager.health_check()
            else:
                distributed_lock_health = {
                    "status": "healthy",
                    "type": "distributed_lock_manager",
                }

            exchange_truth_store_health: dict[str, Any] = {"status": "not_started"}
            if self.user_data_consumer is not None:
                exchange_truth_store_health = (
                    await self.user_data_consumer.health_check()
                )

            # #609: the top-level dispatcher status was hardcoded "healthy"
            # regardless of nested component health, so a stale-but-
            # "connected" user-data stream (health_check() now correctly
            # reporting `status: "degraded"` only for an unseeded store or a
            # transport disconnected beyond its grace period. Idle is healthy.
            # never reached /health or /ready in api.py — both gate purely
            # on this top-level field, never the nested component dicts.
            # "not_started" is a neutral baseline (no consumer wired at all,
            # e.g. a non-live deployment) and does not degrade overall status.
            overall_status = "healthy"
            if position_manager_health.get("status") not in ("healthy", "not_started"):
                overall_status = "degraded"
            if exchange_truth_store_health.get("status") not in (
                "healthy",
                "not_started",
            ):
                overall_status = "degraded"

            return {
                "status": overall_status,
                "components": {
                    "order_manager": order_manager_health,
                    "position_manager": position_manager_health,
                    "signal_aggregator": "active",
                    "distributed_lock_manager": distributed_lock_health,
                    "exchange_truth_store": exchange_truth_store_health,
                },
            }
        except Exception as e:
            self.logger.error(f"Health check error: {e}")
            return {"status": "unhealthy", "error": str(e)}

    async def process_signal(
        self,
        signal: Signal,
        conflict_resolution: str = "strongest_wins",
        timeframe_resolution: str = "higher_timeframe_wins",
        risk_management: bool = True,
    ) -> dict[str, Any]:
        """Process a trading signal with distributed state management"""
        try:
            # Log signal
            if audit_logger.enabled:
                audit_logger.log_signal(signal.model_dump())

            # Add signal to aggregator
            self.signal_aggregator.add_signal(signal)

            # Process based on strategy mode
            if signal.strategy_mode.value == "deterministic":
                from tradeengine.signal_aggregator import DeterministicProcessor

                processor = DeterministicProcessor()
                result = await processor.process(
                    signal, self.signal_aggregator.active_signals
                )
            elif signal.strategy_mode.value == "ml_light":
                from tradeengine.signal_aggregator import MLProcessor

                ml_processor = MLProcessor()
                result = await ml_processor.process(
                    signal, self.signal_aggregator.active_signals
                )
            elif signal.strategy_mode.value == "llm_reasoning":
                from tradeengine.signal_aggregator import LLMProcessor

                llm_processor = LLMProcessor()
                result = await llm_processor.process(
                    signal, self.signal_aggregator.active_signals
                )
            else:
                result = {
                    "status": "rejected",
                    "reason": "unknown_strategy_mode",
                    "message": f"Unknown strategy mode: {signal.strategy_mode.value}",
                }

            # Log result
            if audit_logger.enabled:
                audit_logger.log_signal(
                    {
                        "signal": signal.model_dump(),
                        "result": result,
                        "conflict_resolution": conflict_resolution,
                        "timeframe_resolution": timeframe_resolution,
                    }
                )

            return result

        except Exception as e:
            self.logger.error(f"Signal processing error: {e}")
            if audit_logger.enabled:
                audit_logger.log_error(
                    {
                        "error": str(e),
                        "signal": signal.model_dump(),
                        "endpoint": "process_signal",
                    }
                )
            return {"status": "error", "error": str(e)}

    def _get_existing_position_quantity(self, position_key: tuple[str, str]) -> float:
        """Return the live quantity used by the accumulation cooldown."""
        exchange_truth_store = getattr(
            self.position_manager, "exchange_truth_store", None
        )
        if TE_EXCHANGE_TRUTH_STORE_ENABLED == "on":
            if exchange_truth_store is None:
                return 0.0
            snapshot = exchange_truth_store.get_positions().get(position_key)
            return abs(snapshot.quantity) if snapshot else 0.0

        local_position = self.position_manager.positions.get(position_key)
        return float(local_position.get("quantity", 0.0)) if local_position else 0.0

    def _generate_signal_id(self, signal: Signal) -> str:
        """Generate a unique ID for a signal for deduplication.

        Uses strategy_id, symbol, action, and timestamp (rounded to second) to identify duplicates.
        This allows detecting signals that are sent via both HTTP and NATS within the same second.
        """
        # Round timestamp to second precision to catch duplicates within 1 second
        timestamp_second = signal.timestamp.isoformat()[:19] if signal.timestamp else ""
        return (
            f"{signal.strategy_id}_{signal.symbol}_{signal.action}_{timestamp_second}"
        )

    def _cleanup_signal_cache(self) -> None:
        """Remove expired entries from the signal cache."""
        current_time = time.time()

        # Only cleanup if interval has passed
        if current_time - self.last_cache_cleanup < self.signal_cache_cleanup_interval:
            return

        # Remove entries older than TTL
        expired_ids = [
            signal_id
            for signal_id, timestamp in self.signal_cache.items()
            if current_time - timestamp > self.signal_cache_ttl
        ]

        for signal_id in expired_ids:
            del self.signal_cache[signal_id]

        if expired_ids:
            self.logger.debug(
                f"Cleaned up {len(expired_ids)} expired signal cache entries"
            )

        self.last_cache_cleanup = current_time

    @record_signal_outcome
    async def dispatch(self, signal: Signal) -> dict[str, Any]:
        """Dispatch a signal for processing with distributed state management"""
        with tracer.start_as_current_span("dispatcher.dispatch") as span:
            # Add business context attributes to span
            span.set_attribute("signal.symbol", signal.symbol)
            span.set_attribute("signal.timeframe", signal.timeframe)
            span.set_attribute("signal.action", signal.action)
            span.set_attribute(
                "signal.type",
                signal.signal_type.value if signal.signal_type else signal.action,
            )
            span.set_attribute(
                "signal.strength",
                (
                    signal.strength.value
                    if hasattr(signal.strength, "value")
                    else str(signal.strength)
                ),
            )
            span.set_attribute("signal.confidence", signal.confidence)
            span.set_attribute("strategy.id", signal.strategy_id)
            span.set_attribute("strategy.name", signal.strategy)
            span.set_attribute("signal.current_price", signal.current_price)
            if signal.target_price:
                span.set_attribute("signal.target_price", signal.target_price)

            try:
                # Track signal reception time for latency measurement
                signal_received_at = time.time()

                # FAIL-SAFE: Check if Heartbeat Monitor is in restricted mode (AC: Follow GEMINI.md mandate)
                if (
                    self.heartbeat_monitor is not None
                    and self.heartbeat_monitor.is_restricted()
                ):
                    if signal.action == "close":
                        self.logger.warning(
                            f"⚠️  RESTRICTED_MODE: Allowing CLOSE action for {signal.symbol} despite lost CIO heartbeat"
                        )
                    else:
                        self.logger.warning(
                            "EXECUTE DROPPED | strategy=%s symbol=%s decision_id=%s "
                            "reason=restricted_mode_cio_heartbeat_lost",
                            signal.strategy_id,
                            signal.symbol,
                            signal.decision_id or "unknown",
                        )
                        self.logger.critical(
                            f"🛑 FAIL-SAFE ABORT: Rejecting {signal.action.upper()} for {signal.symbol} "
                            f"due to RESTRICTED_MODE (CIO heartbeat lost - LLM reasoning unavailable)"
                        )
                        signals_processed.labels(
                            status="aborted_restricted", action=signal.action
                        ).inc()
                        span.set_attribute("signal.aborted", True)
                        span.set_attribute("abort.reason", "restricted_mode")
                        span.set_status(
                            trace.Status(
                                trace.StatusCode.ERROR,
                                "RESTRICTED_MODE: CIO Heartbeat Lost",
                            )
                        )
                        await self._emit_execution_event_from_signal(
                            signal,
                            event_type="rejected",
                            reason="restricted_mode_cio_heartbeat_lost",
                        )
                        return {
                            "status": "aborted",
                            "reason": "restricted_mode_cio_heartbeat_lost",
                            "message": "RESTRICTED_MODE: CIO heartbeat lost, opening new positions is strictly forbidden.",
                            "symbol": signal.symbol,
                            "action": signal.action,
                        }

                # CIO AUDIT ENFORCEMENT (Ticket #304 / P0 #1)
                # If enforce_cio_audit is True, we only accept BUY/SELL signals from 'petrosa-cio'
                # This ensures every open signal has passed through the LLM reasoning loop.
                if self.settings.enforce_cio_audit and signal.action in ("buy", "sell"):
                    if signal.source != "petrosa-cio":
                        self.logger.warning(
                            "EXECUTE DROPPED | strategy=%s symbol=%s decision_id=%s "
                            "reason=cio_enforcement_unauthorized_source source=%s",
                            signal.strategy_id,
                            signal.symbol,
                            signal.decision_id or "unknown",
                            signal.source,
                        )
                        self.logger.critical(
                            f"🛑 CIO ENFORCEMENT FAILURE: Rejecting {signal.action.upper()} for {signal.symbol} "
                            f"from UNAUTHORIZED source '{signal.source}'. Expected 'petrosa-cio'."
                        )
                        signals_processed.labels(
                            status="rejected_unauthorized_source", action=signal.action
                        ).inc()
                        span.set_attribute("signal.rejected", True)
                        span.set_attribute("rejection.reason", "unauthorized_source")
                        span.set_status(
                            trace.Status(
                                trace.StatusCode.ERROR,
                                f"Unauthorized source: {signal.source}",
                            )
                        )
                        await self._emit_execution_event_from_signal(
                            signal,
                            event_type="rejected",
                            reason="cio_enforcement_unauthorized_source",
                            extra={"source": signal.source},
                            rejection_source="validation",
                        )
                        return {
                            "status": "rejected",
                            "reason": "cio_enforcement_unauthorized_source",
                            "message": f"CIO Enforcement: All {signal.action.upper()} signals must be audited by petrosa-cio. Source '{signal.source}' is not authorized.",
                            "symbol": signal.symbol,
                            "action": signal.action,
                            "source": signal.source,
                        }
                    else:
                        self.logger.info(
                            f"🔒 CIO AUDIT VERIFIED: Signal from {signal.source} for {signal.symbol} {signal.action.upper()}"
                        )

                # Enhanced logging for signal reception
                self.logger.debug(
                    f"📩 SIGNAL RECEIVED: {signal.strategy_id} | "
                    f"{signal.symbol} {signal.action.upper()} @ {signal.current_price} | "
                    f"Confidence: {signal.confidence:.2%} | "
                    f"Timeframe: {signal.timeframe}"
                )

                # Check for duplicate signals (prevents double processing from HTTP + NATS)
                signal_id = self._generate_signal_id(signal)
                current_time = time.time()

                if signal_id in self.signal_cache:
                    age = current_time - self.signal_cache[signal_id]
                    if age < self.signal_cache_ttl:
                        # Duplicate detected within TTL window
                        self.logger.warning(
                            f"🚫 DUPLICATE SIGNAL DETECTED AND REJECTED: {signal.strategy_id} | "
                            f"{signal.symbol} {signal.action.upper()} | "
                            f"Age: {age:.2f}s | Original received {age:.2f}s ago"
                        )
                        signals_duplicate.labels(
                            strategy=signal.strategy_id,
                            symbol=signal.symbol,
                            action=signal.action,
                        ).inc()
                        span.set_attribute("signal.duplicate", True)
                        span.set_status(trace.Status(trace.StatusCode.OK))
                        return {
                            "status": "duplicate",
                            "reason": "duplicate_signal",
                            "message": f"Duplicate signal detected (age: {age:.2f}s)",
                            "original_time": self.signal_cache[signal_id],
                            "duplicate_age_seconds": age,
                        }

                # Store signal in cache
                self.signal_cache[signal_id] = current_time

                # Cleanup old cache entries periodically
                self._cleanup_signal_cache()

                # Handle hold signals
                if signal.action == "hold":
                    self.logger.debug(
                        f"⏸️  HOLD SIGNAL FILTERED: {signal.strategy_id} | "
                        f"{signal.symbol} | No action taken"
                    )
                    signals_processed.labels(status="hold", action="hold").inc()
                    span.set_attribute("signal.action", "hold")
                    span.set_status(trace.Status(trace.StatusCode.OK))
                    return {
                        "status": "hold",
                        "reason": "hold_signal",
                        "message": "Signal indicates hold action",
                    }

                hedge_netting = None
                if str(POSITION_MODE).lower() == "hedge":
                    hedge_netting = decide_hedge_netting(
                        policy=getattr(
                            self.settings, "te_hedge_netting_policy", "allow_both"
                        ),
                        symbol=signal.symbol,
                        action=signal.action,
                        quantity=signal.quantity,
                        positions=strategy_position_manager.get_all_open_strategy_positions(),
                    )
                    if (
                        hedge_netting.policy == "block_opposite"
                        and hedge_netting.position_side
                    ):
                        self.logger.warning(
                            "EXECUTE DROPPED | strategy=%s symbol=%s decision_id=%s "
                            "reason=opposite_position_open position_side=%s",
                            signal.strategy_id,
                            signal.symbol,
                            signal.decision_id or "unknown",
                            hedge_netting.position_side,
                        )
                        await self._emit_execution_event_from_signal(
                            signal,
                            event_type="rejected",
                            reason="opposite_position_open",
                            extra={"position_side": hedge_netting.position_side},
                            rejection_source="validation",
                        )
                        return {
                            "status": "rejected",
                            "reason": "opposite_position_open",
                            "message": f"Opposite {hedge_netting.position_side} position is open",
                        }

                # NEW: Check accumulation cooldown
                position_side = "LONG" if signal.action == "buy" else "SHORT"
                position_key = (signal.symbol, position_side)

                existing_quantity = self._get_existing_position_quantity(position_key)

                if (
                    existing_quantity > 0
                    and position_key in self.last_accumulation_time
                ):
                    from shared.constants import ACCUMULATION_COOLDOWN_SECONDS

                    elapsed = time.time() - self.last_accumulation_time[position_key]

                    if elapsed < ACCUMULATION_COOLDOWN_SECONDS:
                        remaining = ACCUMULATION_COOLDOWN_SECONDS - elapsed
                        self.logger.warning(
                            "EXECUTE DROPPED | strategy=%s symbol=%s decision_id=%s "
                            "reason=accumulation_cooldown remaining_sec=%.0f existing_qty=%s",
                            signal.strategy_id,
                            signal.symbol,
                            signal.decision_id or "unknown",
                            remaining,
                            existing_quantity,
                        )
                        span.set_attribute("signal.rejected", True)
                        span.set_attribute("rejection.reason", "accumulation_cooldown")
                        span.set_status(trace.Status(trace.StatusCode.OK))
                        await self._emit_execution_event_from_signal(
                            signal,
                            event_type="rejected",
                            reason="accumulation_cooldown",
                            extra={"remaining_sec": int(remaining)},
                            rejection_source="stale_signal",
                        )
                        return {
                            "status": "rejected",
                            "reason": "accumulation_cooldown",
                            "message": f"Accumulation cooldown active ({remaining:.0f}s/{ACCUMULATION_COOLDOWN_SECONDS}s)",
                        }

                # Log signal processing
                self.logger.info(
                    f"⚙️  PROCESSING SIGNAL: {signal.strategy_id} | "
                    f"{signal.symbol} {signal.action.upper()}"
                )

                # Process the signal
                result = await self.process_signal(signal)

                # If processing was successful, execute the order with distributed lock
                # Signal processors can return "success" or "executed" - both are valid for order execution
                signal_status = result.get("status")
                if signal_status in ("success", "executed"):
                    self.logger.info(
                        f"✅ SIGNAL VALIDATED: {signal.strategy_id} | "
                        f"Converting to order for {signal.symbol} | "
                        f"Processing status: {signal_status}"
                    )

                    # FIX: Pass the processed order_params to _signal_to_order
                    order_params = result.get("order_params")
                    if (
                        hedge_netting
                        and hedge_netting.policy == "net"
                        and hedge_netting.quantity > 0
                    ):
                        order_params = dict(order_params or {})
                        order_params.update(
                            {
                                "amount": hedge_netting.quantity,
                                "reduce_only": True,
                                "position_side": hedge_netting.position_side,
                                "position_id": hedge_netting.owner_position_id,
                                "netting_owner_strategy_id": hedge_netting.owner_strategy_id,
                                "closed_by_strategy_id": signal.strategy_id,
                                "netting_skipped_quantity": hedge_netting.skipped_quantity,
                            }
                        )
                        netting_saved_fee_estimate_total.labels(
                            symbol=signal.symbol
                        ).inc(
                            hedge_netting.quantity
                            * max(signal.current_price, 0.0)
                            * 0.001
                        )
                        result["netting_skipped_quantity"] = (
                            hedge_netting.skipped_quantity
                        )
                    await self._refresh_notional_margin(signal.symbol)
                    order = self._signal_to_order(signal, order_params)

                    if (
                        not order.reduce_only
                        and stop_floor.exchange is not None
                        and order.symbol in stop_floor._inputs
                    ):
                        try:
                            stop_contract = await stop_floor.resolve_stop(
                                order.symbol,
                                order.position_side or "",
                                stop_loss=order.stop_loss,
                                stop_loss_pct=order.stop_loss_pct,
                                reference_price=order.target_price,
                                strategy_id=signal.strategy_id,
                                timeframe=signal.timeframe,
                            )
                            order.stop_loss = stop_contract["stop_price"]
                            order.stop_loss_pct = stop_contract["stop_pct"]
                            order.strategy_metadata["stop_contract"] = stop_contract
                        except (ValueError, TypeError) as exc:
                            self.logger.warning(
                                "EXECUTE DROPPED | symbol=%s strategy=%s "
                                "reason=stop_contract_invalid detail=%s",
                                order.symbol,
                                signal.strategy_id,
                                exc,
                            )
                            order.mark_rejected(
                                source="validation",
                                reason=f"stop_contract_invalid: {exc}",
                            )
                            return {
                                "status": "rejected",
                                "reason": "stop_contract_invalid",
                                "message": str(exc),
                                "rejection_source": "validation",
                            }

                    # Store signal for strategy position creation later
                    self.order_to_signal[order.order_id] = signal

                    # Store signal received time for latency tracking
                    order.meta = order.meta or {}
                    order.meta["signal_received_at"] = signal_received_at

                    # Generate unique signal fingerprint for deduplication across replicas
                    # This prevents multiple pods from processing the same signal
                    signal_fingerprint = self._generate_signal_fingerprint(signal)

                    self.logger.info(
                        f"🔐 ACQUIRING DISTRIBUTED LOCK: signal_{signal_fingerprint}"
                    )
                    # Execute order with distributed lock to ensure consensus
                    # Lock key includes signal fingerprint to prevent duplicate processing
                    try:
                        execution_result = (
                            await distributed_lock_manager.execute_with_lock(
                                f"signal_{signal_fingerprint}",
                                self._execute_order_with_consensus,
                                order,
                            )
                        )
                    except LockHeldError:
                        self.logger.info(
                            f"🔒 LOCK ACQUISITION FAILED: {signal.strategy_id} | "
                            f"Signal already being processed by another pod - SKIPPING"
                        )
                        signals_processed.labels(
                            status="skipped_duplicate", action=signal.action
                        ).inc()
                        span.set_attribute("signal.skipped", True)
                        span.set_attribute("skip.reason", "lock_acquisition_failed")
                        span.set_status(trace.Status(trace.StatusCode.OK))
                        return {
                            "status": "skipped_duplicate",
                            "reason": "processed_by_another_pod",
                            "message": "Signal already being processed by another pod",
                            "signal_fingerprint": signal_fingerprint,
                        }
                    except LockUnavailableError as lock_error:
                        self.trading_idle.tick("lease_unavailable")
                        self.logger.warning(
                            "EXECUTE DROPPED | reason=lease_unavailable "
                            "strategy=%s symbol=%s decision_id=%s error=%s",
                            signal.strategy_id,
                            signal.symbol,
                            signal.decision_id or "unknown",
                            lock_error,
                        )
                        signals_processed.labels(
                            status="lock_unavailable", action=signal.action
                        ).inc()
                        span.set_attribute("signal.skipped", True)
                        span.set_attribute("skip.reason", "lock_unavailable")
                        span.set_status(
                            trace.Status(trace.StatusCode.ERROR, str(lock_error))
                        )
                        return {
                            "status": "lock_unavailable",
                            "reason": "lease_unavailable",
                            "message": "Lease service unavailable within latency budget",
                            "signal_fingerprint": signal_fingerprint,
                        }
                    except Exception as lock_error:
                        if "Failed to acquire lock" not in str(lock_error):
                            raise
                        signals_processed.labels(
                            status="skipped_duplicate", action=signal.action
                        ).inc()
                        return {
                            "status": "skipped_duplicate",
                            "reason": "processed_by_another_pod",
                            "message": "Signal already being processed by another pod",
                            "signal_fingerprint": signal_fingerprint,
                        }

                    result["execution_result"] = execution_result
                    _exec_status = execution_result.get("status", "unknown")
                    if _exec_status in (
                        "error",
                        "rejected",
                        "cancelled",
                        "failed",
                        "rolled_back",
                        "rollback_failed",
                    ):
                        if (
                            _exec_status == "rejected"
                            and execution_result.get("rejection_source")
                            in _RISK_REJECTION_SOURCES
                        ):
                            # Pre-execution risk refusal: nothing reached the
                            # exchange. Keep the risk reason, not the gate note.
                            result["status"] = "risk_rejected"
                            result["reason"] = execution_result.get(
                                "reason", "risk_rejected"
                            )
                            if execution_result.get("message"):
                                result["message"] = execution_result["message"]
                        else:
                            result["status"] = "exchange_failed"
                    else:
                        result["status"] = "executed"

                    # NEW: Update last accumulation time if order was executed successfully
                    if execution_result.get("status") in (
                        "filled",
                        "partially_filled",
                        "NEW",
                    ):
                        self.trading_idle.order_submitted()
                        if TE_EXCHANGE_TRUTH_STORE_ENABLED == "on":
                            self.last_accumulation_time[position_key] = time.time()
                        elif position_key in self.position_manager.positions:
                            if (
                                self.position_manager.positions[position_key][
                                    "quantity"
                                ]
                                > 0
                            ):
                                self.last_accumulation_time[position_key] = time.time()

                    self.logger.info(
                        f"🎯 SIGNAL DISPATCH COMPLETE: {signal.strategy_id} | "
                        f"Execution status: {execution_result.get('status')} | "
                        f"Dispatch status: {result['status']}"
                    )
                    signals_processed.labels(
                        status=result["status"], action=signal.action
                    ).inc()
                elif signal_status == "rejected":
                    reason = str(result.get("reason", "other"))
                    if reason in (
                        "lease_unavailable",
                        "portfolio_exposure",
                        "insufficient_margin",
                        "cio_skip",
                        "no_signals",
                    ):
                        self.trading_idle.tick(reason)
                    self.logger.warning(
                        "EXECUTE DROPPED | strategy=%s symbol=%s decision_id=%s "
                        "reason=%s rejection_source=%s",
                        signal.strategy_id,
                        signal.symbol,
                        signal.decision_id or "unknown",
                        result.get("reason", "Unknown"),
                        result.get("rejection_source", "unknown"),
                    )
                    signals_processed.labels(
                        status="rejected", action=signal.action
                    ).inc()
                    await self._emit_execution_event_from_signal(
                        signal,
                        event_type="rejected",
                        reason=str(result.get("reason", "risk_or_signal_rejected"))[
                            :128
                        ],
                        # Per #651: the upstream `_execute_order_with_consensus`
                        # path (the only producer of result["status"]=="rejected"
                        # at this point) already populated the order's
                        # rejection fields. Use the dict's hint when present.
                        rejection_source=result.get("rejection_source"),
                        extra=(
                            {"rejection_message": str(result["message"])[:256]}
                            if result.get("message")
                            else None
                        ),
                    )
                else:
                    self.logger.warning(
                        f"⚠️  SIGNAL VALIDATION FAILED: {signal.strategy_id} | "
                        f"Status: {signal_status} | Reason: {result.get('reason', 'Unknown')}"
                    )
                    signals_processed.labels(
                        status="failed", action=signal.action
                    ).inc()

                span.set_attribute("dispatch.status", result.get("status", "unknown"))
                span.set_status(trace.Status(trace.StatusCode.OK))
                return result

            except Exception as e:
                self.logger.error(
                    f"❌ DISPATCH ERROR: {signal.strategy_id if hasattr(signal, 'strategy_id') else 'Unknown'} | "
                    f"Error: {e}",
                    exc_info=True,
                )
                span.set_status(trace.Status(trace.StatusCode.ERROR, str(e)))
                span.record_exception(e)
                return {"status": "error", "error": str(e)}

    async def _apply_order_leverage(self, order: TradeOrder) -> bool:
        """Apply the leverage carried on `order` before it is sent to the exchange.

        Fixes #599: CIO's admission-time leverage decision (Signal.leverage)
        was silently dropped by the Signal contract and replaced with a
        hardcoded 10x set once at startup for every symbol. This uses the
        leverage actually carried on the order (originating from
        Signal.leverage), falling back to the configured, explicit default
        (`settings.te_default_leverage`) when the signal carried none — and
        logs that fallback so silent-default usage stays visible in
        production. Best-effort: a failure here never blocks order flow
        (Binance rejects leverage changes on symbols with an open position;
        the order then proceeds at whatever leverage is already set).
        """
        binance_client = (
            getattr(self.exchange, "client", None) if self.exchange else None
        )
        if order.simulate:
            return True

        target_leverage = order.leverage
        if target_leverage is None:
            target_leverage = self.settings.te_default_leverage
            self.logger.warning(
                "Signal for %s carried no leverage; using fallback "
                "target=%sx actual=unknown (TE_DEFAULT_LEVERAGE)",
                order.symbol,
                target_leverage,
            )

        if not binance_client:
            self.logger.warning(
                "Binance client unavailable for leverage management for %s: "
                "target=%sx actual=unknown",
                order.symbol,
                target_leverage,
            )
            leverage_mismatch.labels(symbol=order.symbol).set(1)
            leverage_change_failures_total.labels(
                symbol=order.symbol, code="no_client"
            ).inc()
            return True

        try:
            self.leverage_manager.binance_client = binance_client
            return await self.leverage_manager.ensure_leverage(
                order.symbol, target_leverage, force_refresh=True
            )
        except Exception as lev_exc:
            self.logger.warning(
                f"⚠️ Leverage application failed for {order.symbol} "
                f"(non-fatal, order proceeds with exchange's existing "
                f"leverage): {lev_exc}"
            )
            return False

    def _live_config_manager(self) -> Any:
        """The live trading-config manager: the one the API lifespan sets on the dispatcher, else the one the
        config routes hold (the one ``position_manager.get_position_size_limit`` uses); ``None`` when neither
        exists, in which case callers say that they fall back to the code defaults."""
        manager = getattr(self, "config_manager", None)
        if manager is not None:
            return manager
        try:
            from tradeengine.api_filter_routes import get_config_manager

            return get_config_manager()
        except Exception:
            return None

    @staticmethod
    def _config_side(order: Any) -> str:
        """The position side an order's config is resolved for: its hedge-mode ``position_side`` when it
        carries one (a sell that closes a LONG is the LONG's config), else the order side."""
        position_side = str(getattr(order, "position_side", None) or "").upper()
        if position_side in ("LONG", "SHORT"):
            return position_side
        return "LONG" if str(order.side).lower() in ("buy", "long") else "SHORT"

    async def check_leverage_bound(self, order: Any) -> tuple[bool, str]:
        """AC2 + AC3 of the leverage bound (FR64, P6.4) against the **resolved** config of the order's scope
        (strategy, symbol, side, then global), not the code defaults. Fails CLOSED on any error (#600)."""
        try:
            strategy_id: str | None = order.strategy_metadata.get("strategy_id")
            manager = self._live_config_manager()
            side = self._config_side(order)
            if manager is not None:
                resolved = await manager.get_config(
                    symbol=order.symbol, side=side, strategy_id=strategy_id
                )
            else:
                from tradeengine.defaults import get_default_parameters

                self.logger.warning(
                    "Leverage bound check for %s uses the code defaults: no config manager is available",
                    order.symbol,
                )
                resolved = get_default_parameters()
            # Open position leverages for AC3, each from the position's own resolved config.
            # Falls back to 10x if the lookup fails or no config manager is available.
            open_leverages: list[int] = []
            for pos in strategy_position_manager.get_all_open_strategy_positions():
                try:
                    pos_strategy = pos.get("strategy_id")
                    if manager is not None and pos_strategy:
                        pos_config = await manager.get_config(
                            symbol=pos.get("symbol", order.symbol),
                            side=pos.get("side", "LONG"),
                            strategy_id=pos_strategy,
                        )
                        open_leverages.append(int(pos_config.get("leverage", 10)))
                    else:
                        open_leverages.append(10)
                except Exception:
                    open_leverages.append(10)
            return self.leverage_bound_guard.check(order, resolved, open_leverages)
        except Exception as exc:
            # #600: was "failing open (order proceeds)" — bypassed FR64 AC2/AC3 (per-strategy bound +
            # portfolio aggregate cap) silently on any transient config-store hiccup. Fail CLOSED instead;
            # the caller records the rejection metric and audit-trail entry.
            self.logger.error(
                f"⛔ RISK REJECTION: Leverage bound guard raised an "
                f"unexpected error for {order.symbol} — failing CLOSED "
                f"(order rejected): {exc}"
            )
            return False, f"leverage_bound_guard_error: {exc}"

    async def resolve_trading_parameters(
        self, symbol: str, side: str | None = None
    ) -> dict[str, Any] | None:
        """The live trading parameters for a symbol (and side); ``None`` when the config is unreadable.

        Resolution is the config manager's own (symbol-side, symbol, global, defaults).
        """
        try:
            manager = self._live_config_manager()
            if manager is None:
                raise RuntimeError("no config manager is available")
            position_side = None
            if side:
                position_side = (
                    "LONG" if str(side).lower() in ("buy", "long") else "SHORT"
                )
            resolved = await manager.get_config(symbol=symbol, side=position_side)
            return resolved if isinstance(resolved, dict) else None
        except Exception as exc:
            self.logger.warning(
                "Could not resolve trading parameters for %s: %s", symbol, exc
            )
            return None

    async def resolve_max_position_size_usd(
        self, symbol: str, side: str | None = None
    ) -> float | None:
        """The ``max_position_size_usd`` in force for a symbol (and side), from the live config.

        ``None`` means the config could not be read and the caller falls back to the static settings.
        """
        parameters = await self.resolve_trading_parameters(symbol, side)
        raw = parameters.get("max_position_size_usd") if parameters else None
        if isinstance(raw, bool) or not isinstance(raw, int | float | str):
            return None
        try:
            value = float(raw)
        except ValueError:
            return None
        return value if value > 0 else None

    async def resolve_probe_mode(self, symbol: str, side: str | None = None) -> bool:
        """Whether ``probe_mode`` is on for a symbol (and side). Unreadable config means off."""
        parameters = await self.resolve_trading_parameters(symbol, side)
        return bool(parameters and parameters.get("probe_mode") is True)

    async def _live_price(self, symbol: str) -> float | None:
        try:
            price = float(await self.exchange.get_price(symbol))
        except Exception:
            return None
        return price if price > 0 else None

    def _notional_margin(self, symbol: str) -> tuple[float, str]:
        """The safety margin over MIN_NOTIONAL for a symbol and where it came from.

        Read from the cache that ``_refresh_notional_margin`` fills; ``FALLBACK_MARGIN`` (source
        ``fallback``) until a volatility estimate exists.
        """
        cached = getattr(self, "_margin_cache", {}).get(symbol)
        if cached is None:
            return FALLBACK_MARGIN, "fallback"
        return cached[0], "volatility"

    async def _refresh_notional_margin(self, symbol: str) -> None:
        """Re-derive the symbol's margin from the last hour of 1m closes (at most once a minute)."""
        cache = self.__dict__.setdefault("_margin_cache", {})
        cached = cache.get(symbol)
        if cached is not None and time.monotonic() - cached[1] < 60:
            return
        try:
            closes = await self.exchange.get_recent_closes(symbol, 60)
        except Exception as exc:
            self.logger.warning("No recent prices for the %s margin: %s", symbol, exc)
            return
        margin = volatility_margin(closes)
        if margin is not None:
            cache[symbol] = (margin, time.monotonic())

    def _minimum_quantity(self, symbol: str, price: float) -> float:
        """The shared minimum valid quantity for a symbol at a price (see ``minimum_order``)."""
        info = self.exchange.get_min_order_amount(symbol)
        margin, _ = self._notional_margin(symbol)
        return minimum_quantity(
            price=price,
            step=info["step_size"],
            min_qty=info["min_qty"],
            min_notional=info["min_notional"],
            margin=margin,
        )

    def _probe_quantity(self, symbol: str, price: float) -> float:
        """The probe quantity is the shared minimum valid quantity."""
        return self._minimum_quantity(symbol, price)

    async def probe_size(self, symbol: str) -> tuple[float, float] | None:
        """``(quantity, notional)`` of the symbol's smallest valid order at the live price, or ``None``."""
        price = await self._live_price(symbol)
        if price is None:
            return None
        await self._refresh_notional_margin(symbol)
        try:
            quantity = self._probe_quantity(symbol, price)
        except Exception as exc:
            self.logger.warning(
                "Could not compute the probe size for %s: %s", symbol, exc
            )
            return None
        return quantity, quantity * price

    async def resolve_risk_cap(
        self, symbol: str, side: str | None = None
    ) -> dict[str, Any]:
        """What ``/state`` reports as the size limit: the probe notional in probe mode, else the cap."""
        size = await self.probe_size(symbol)
        margin, source = self._notional_margin(symbol)
        order_minimum = (
            {
                "quantity": size[0],
                "notional": size[1],
                "margin": margin,
                "margin_source": source,
            }
            if size
            else None
        )
        if await self.resolve_probe_mode(symbol, side):
            return {
                "probe_mode": True,
                "max_position_size_usd": size[1] if size else None,
                "order_minimum": order_minimum,
            }
        return {
            "probe_mode": False,
            "max_position_size_usd": await self.resolve_max_position_size_usd(
                symbol, side
            ),
            "order_minimum": order_minimum,
        }

    async def _apply_probe_sizing(self, order: TradeOrder) -> dict[str, Any] | None:
        """In probe mode, size an entry order to the symbol's smallest valid order.

        Reduce-only orders and closes are exempt (and simulated ones, which never reach the exchange).
        The order is never left larger than the probe size; if the size cannot be computed the order is
        rejected rather than sent at its original size.
        """
        if order.reduce_only or order.simulate:
            return None
        if not await self.resolve_probe_mode(order.symbol, order.side):
            return None
        price = await self._live_price(order.symbol) or order.target_price
        if not price or price <= 0:
            return await self._reject_sizing(
                order, "probe_sizing_unavailable", "no price to size the probe order"
            )
        await self._refresh_notional_margin(order.symbol)
        try:
            quantity = self._probe_quantity(order.symbol, price)
        except Exception as exc:
            return await self._reject_sizing(
                order,
                "probe_sizing_unavailable",
                f"exchange limits unavailable ({exc})",
            )
        self.logger.warning(
            "SIZING CAP probe_mode: %s %s quantity %s -> %s (~$%.2f at %s)",
            order.symbol,
            order.side,
            order.amount,
            quantity,
            quantity * price,
            price,
        )
        order.amount = quantity
        sizing_cap_total.labels(cap="probe").inc()
        return None

    async def _apply_max_usd_cap(self, order: TradeOrder) -> dict[str, Any] | None:
        """Clamp an entry order's notional to ``max_position_size_usd``.

        Returns a rejection result when the order cannot be made to fit, otherwise ``None`` (the order
        may have had its quantity reduced in place). Reduce-only orders, closes and simulated orders are exempt. The
        quantity is only ever rounded DOWN to the exchange step; a quantity below the exchange minimum is
        rejected, never rounded up.
        """
        if order.reduce_only or order.simulate:
            # Simulated orders never reach the exchange.
            return None

        cap = await self.resolve_max_position_size_usd(order.symbol, order.side)
        if cap is None:
            cap = float(getattr(settings, "max_position_size_usd", 1000.0))

        price = order.target_price
        if not price or price <= 0:
            try:
                price = float(await self.exchange.get_price(order.symbol))
            except Exception:
                price = None
        if not price or price <= 0:
            return await self._reject_max_usd(
                order, f"no price to value the order against the ${cap:.2f} cap"
            )
        notional = order.amount * price
        if notional <= cap:
            return None

        await self._refresh_notional_margin(order.symbol)
        try:
            info = self.exchange.get_min_order_amount(order.symbol)
            step = Decimal(str(info["step_size"]))
            shared_minimum = self._minimum_quantity(order.symbol, price)
        except Exception as exc:
            return await self._reject_max_usd(
                order, f"exchange limits unavailable for the ${cap:.2f} cap ({exc})"
            )
        fitted = Decimal(str(cap)) / Decimal(str(price))
        if step > 0:
            fitted = (fitted / step).to_integral_value(rounding=ROUND_DOWN) * step
        quantity = float(fitted)
        if quantity <= 0 or quantity < shared_minimum:
            return await self._reject_max_usd(
                order,
                f"quantity {quantity} at ${price} cannot fit ${cap:.2f} above the minimum valid "
                f"quantity {shared_minimum}",
            )

        self.logger.warning(
            "SIZING CAP max_position_size_usd: %s %s notional $%.2f > $%.2f; quantity %s -> %s",
            order.symbol,
            order.side,
            notional,
            cap,
            order.amount,
            quantity,
        )
        order.amount = quantity
        sizing_cap_total.labels(cap="max_usd").inc()
        return None

    async def _apply_risk_sizing(self, order: TradeOrder) -> dict[str, Any] | None:
        fraction = getattr(settings, "te_risk_fraction", None)
        if (
            order.reduce_only
            or order.simulate
            or fraction is None
            or not order.stop_loss
        ):
            return None
        price = order.target_price or await self._live_price(order.symbol)
        if not price or price <= 0:
            return await self._reject_sizing(
                order, "risk_sizing_unavailable", "no entry price"
            )
        base = Decimal(
            str(
                self.position_manager.equity
                or self.position_manager.total_portfolio_value
            )
        )
        distance = abs(Decimal(str(price)) - Decimal(str(order.stop_loss)))
        cost = Decimal(str(getattr(settings, "te_expected_cost_per_unit", 0.0)))
        if base <= 0 or distance + cost <= 0:
            return await self._reject_sizing(
                order, "risk_sizing_unavailable", "invalid capital or stop distance"
            )
        budget = base * Decimal(str(fraction))
        risk_quantity = budget / (distance + cost)
        if risk_quantity >= Decimal(str(order.amount)):
            order.risk_at_stop = float(Decimal(str(order.amount)) * distance)
            order.risk_at_stop_net = float(
                Decimal(str(order.amount)) * (distance + cost)
            )
            return None
        await self._refresh_notional_margin(order.symbol)
        info = self.exchange.get_min_order_amount(order.symbol)
        step = Decimal(str(info["step_size"]))
        minimum = Decimal(str(self._minimum_quantity(order.symbol, float(price))))
        if step > 0:
            risk_quantity = (risk_quantity / step).to_integral_value(
                rounding=ROUND_DOWN
            ) * step
        if risk_quantity <= 0 or risk_quantity < minimum:
            return await self._reject_sizing(
                order,
                "risk_budget_below_minimum",
                "risk quantity is below exchange minimum",
            )
        order.amount = float(risk_quantity)
        order.risk_at_stop = float(risk_quantity * distance)
        order.risk_at_stop_net = float(risk_quantity * (distance + cost))
        sizing_cap_total.labels(cap="risk").inc()
        risk_at_stop_total.set(order.risk_at_stop_net)
        return None

    async def _apply_margin_precheck(self, order: TradeOrder) -> dict[str, Any] | None:
        if (
            order.reduce_only
            or order.simulate
            or not getattr(settings, "te_margin_precheck_enabled", False)
        ):
            return None
        price = order.target_price or await self._live_price(order.symbol)
        leverage = Decimal(
            str(order.leverage or getattr(settings, "te_default_leverage", 10))
        )
        available = Decimal(str(self.position_manager.available_margin or 0.0))
        required = Decimal(str(order.amount)) * Decimal(str(price or 0)) / leverage
        if required <= available:
            return None
        shortfall = required - available
        margin_shortfall_usd_total.inc(float(shortfall))
        if not price or price <= 0 or leverage <= 0:
            return await self._reject_sizing(
                order, "insufficient_margin", "missing price or leverage"
            )
        await self._refresh_notional_margin(order.symbol)
        info = self.exchange.get_min_order_amount(order.symbol)
        step = Decimal(str(info["step_size"]))
        fitted = available * leverage / Decimal(str(price))
        if step > 0:
            fitted = (fitted / step).to_integral_value(rounding=ROUND_DOWN) * step
        minimum = Decimal(str(self._minimum_quantity(order.symbol, float(price))))
        if fitted <= 0 or fitted < minimum:
            return await self._reject_sizing(
                order, "insufficient_margin", f"shortfall USD {shortfall}"
            )
        order.amount = float(fitted)
        sizing_cap_total.labels(cap="margin").inc()
        return None

    async def _apply_stop_floor_check(self, order: TradeOrder) -> dict[str, Any] | None:
        """Skip an entry whose derived stop floor is beyond the exchange's maximum placeable distance.

        A stop that cannot be placed at the floor would be clamped or flattened silently later; the order
        is refused up front with a labelled reason instead (petrosa-tradeengine#742). Only a derived floor
        is checked: the fixed fallback keeps its existing clamping behaviour.
        """
        if getattr(order, "reduce_only", False) or getattr(order, "simulate", False):
            return None
        try:
            contract = order_stop_contract(order)
            if contract is not None:
                if order.stop_loss_pct is None or not math.isclose(
                    order.stop_loss_pct, contract["stop_pct"], abs_tol=1e-12
                ):
                    raise ValueError("carried stop fraction differs from contract")
                refreshed = await stop_floor.resolve_stop(
                    order.symbol,
                    contract["side"],
                    stop_loss=contract["stop_price"],
                    reference_price=contract["reference_price"],
                    strategy_id=contract.get("strategy_id"),
                    timeframe=contract.get("timeframe"),
                )
                if not refreshed["placeable"]:
                    raise ValueError(
                        f"stop contract not placeable (original={contract['stop_price']} "
                        f"refreshed={refreshed['stop_price']})"
                    )
                tolerance = stop_contract_tolerance(
                    stop_floor.exchange, order.symbol, contract["stop_price"]
                )
                if stop_moved_beyond_tolerance(
                    contract["stop_price"], refreshed["stop_price"], tolerance
                ):
                    raise ValueError(
                        f"stop contract moved beyond tolerance (original={contract['stop_price']} "
                        f"refreshed={refreshed['stop_price']} tolerance={tolerance})"
                    )
                order.stop_loss = refreshed["stop_price"]
                order.stop_loss_pct = refreshed["stop_pct"]
                order.strategy_metadata["stop_contract"] = refreshed
                return None
        except (ValueError, TypeError) as exc:
            return await self._reject_sizing(order, "stop_contract_invalid", str(exc))
        floor = stop_floor.floor(
            order.symbol, strategy_id=(order.strategy_metadata or {}).get("strategy_id")
        )
        if floor.source != "derived" or floor.placeable:
            return None
        detail = (
            f"derived stop floor {floor.pct:.3f}% exceeds the maximum placeable distance "
            f"{floor.max_placeable_pct:.3f}% ({floor.log_line()})"
        )
        return await self._reject_sizing(order, "stop_floor_unplaceable", detail)

    async def _reject_max_usd(self, order: TradeOrder, detail: str) -> dict[str, Any]:
        """Reject an order that cannot be fitted under ``max_position_size_usd``."""
        return await self._reject_sizing(order, "max_position_size_usd", detail)

    async def _reject_sizing(
        self, order: TradeOrder, reason: str, detail: str
    ) -> dict[str, Any]:
        """Reject an order that a sizing rule could not size."""
        order.mark_rejected(source="risk_check", reason=reason)
        risk_rejections_total.labels(
            reason=reason, symbol=order.symbol, exchange=order.exchange
        ).inc()
        risk_checks_total.labels(
            check_type=reason,
            result="rejected",
            exchange=order.exchange,
        ).inc()
        self.logger.warning(
            "⛔ RISK REJECTION: %s for %s: %s", reason, order.symbol, detail
        )
        await self._emit_execution_event_from_order(
            order, {"status": "rejected"}, event_type="rejected", reason=reason
        )
        _record_orders_total("rejected", order.symbol, order.exchange)
        return {
            "status": "rejected",
            "reason": reason,
            "message": detail,
            "rejection_source": "risk_check",
        }

    async def _reject_manual_halt(self, order: TradeOrder) -> dict[str, Any]:
        order.mark_rejected(source="risk_check", reason="manual_halt")
        risk_rejections_total.labels(
            reason="manual_halt", symbol=order.symbol, exchange=order.exchange
        ).inc()
        risk_checks_total.labels(
            check_type="manual_halt",
            result="rejected",
            exchange=order.exchange,
        ).inc()
        self.logger.warning(
            "EXECUTE DROPPED | symbol=%s side=%s reason=manual_halt",
            order.symbol,
            order.side,
        )
        await self._emit_execution_event_from_order(
            order,
            {"status": "rejected"},
            event_type="rejected",
            reason="manual_halt",
        )
        _record_orders_total("rejected", order.symbol, order.exchange)
        return {
            "status": "rejected",
            "reason": "manual_halt",
            "rejection_source": "risk_check",
        }

    async def _execute_order_with_consensus(self, order: TradeOrder) -> dict[str, Any]:
        """Execute order with distributed consensus"""
        try:
            if is_manual_halt_active() and not order.reduce_only:
                return await self._reject_manual_halt(order)

            # The USD cap runs first so every later check sees the quantity that will be sent.
            # Probe sizing first (smallest valid order), then the optional USD ceiling on the result.
            for sizing in (
                self._apply_probe_sizing,
                self._apply_risk_sizing,
                self._apply_max_usd_cap,
                self._apply_margin_precheck,
                self._apply_stop_floor_check,
            ):
                sizing_rejection = await sizing(order)
                if sizing_rejection is not None:
                    return sizing_rejection

            # Check risk limits with distributed state
            risk_checks_total.labels(
                check_type="position_limits",
                result="checking",
                exchange=order.exchange,
            ).inc()

            if not await self.position_manager.check_position_limits(order):
                # Per #651: map the position_manager's structured
                # rejection_reason into the P6.2 Literal[rejection_source]
                # vocabulary so the audit-trail carries dashboard-queryable
                # data. position_manager.rejection_reason is set by
                # check_position_limits via attribute mutation.
                pm_reason = (
                    getattr(self.position_manager, "rejection_reason", None)
                    or "position_limits_exceeded"
                )
                pm_source_map: dict[
                    str,
                    Literal[
                        "risk_check",
                        "exchange",
                        "stale_signal",
                        "whitelist",
                        "balance",
                        "validation",
                    ],
                ] = {
                    "symbol_not_allowed": "whitelist",
                    "insufficient_margin": "balance",
                    "refresh_failure": "risk_check",
                    "absolute_position_size": "risk_check",
                    "position_size_pct": "risk_check",
                    "portfolio_exposure": "risk_check",
                    "algo_order_limits": "risk_check",
                }
                rej_source = pm_source_map.get(pm_reason, "risk_check")
                order.mark_rejected(source=rej_source, reason=pm_reason)
                risk_rejections_total.labels(
                    reason=pm_reason,
                    symbol=order.symbol,
                    exchange=order.exchange,
                ).inc()
                risk_checks_total.labels(
                    check_type="position_limits",
                    result="rejected",
                    exchange=order.exchange,
                ).inc()
                self.logger.warning(
                    f"⛔ RISK REJECTION: Position limits exceeded for {order.symbol} "
                    f"(source={rej_source}, reason={pm_reason})"
                )
                await self._emit_execution_event_from_order(
                    order,
                    {"status": "rejected"},
                    event_type="rejected",
                    reason=pm_reason,
                )
                _record_orders_total("rejected", order.symbol, order.exchange)
                return {
                    "status": "rejected",
                    "reason": pm_reason,
                    "rejection_source": rej_source,
                }

            risk_checks_total.labels(
                check_type="position_limits",
                result="passed",
                exchange=order.exchange,
            ).inc()

            risk_checks_total.labels(
                check_type="daily_loss_limits",
                result="checking",
                exchange=order.exchange,
            ).inc()

            if not await self.position_manager.check_daily_loss_limits():
                # Per #651: daily-loss is a risk_check rejection; mark the
                # order with the structured fields so the audit-trail row
                # carries the same data shape as position-limit rejects.
                order.mark_rejected(
                    source="risk_check",
                    reason="daily_loss_limits_exceeded",
                )
                risk_rejections_total.labels(
                    reason="daily_loss_limits_exceeded",
                    symbol=order.symbol,
                    exchange=order.exchange,
                ).inc()
                risk_checks_total.labels(
                    check_type="daily_loss_limits",
                    result="rejected",
                    exchange=order.exchange,
                ).inc()
                self.logger.warning(
                    f"⛔ RISK REJECTION: Daily loss limits exceeded for {order.symbol}"
                )
                await self._emit_execution_event_from_order(
                    order,
                    {"status": "rejected"},
                    event_type="rejected",
                    reason="daily_loss_limits_exceeded",
                )
                _record_orders_total("rejected", order.symbol, order.exchange)
                return {
                    "status": "rejected",
                    "reason": "daily_loss_limits_exceeded",
                    "rejection_source": "risk_check",
                }

            risk_checks_total.labels(
                check_type="daily_loss_limits",
                result="passed",
                exchange=order.exchange,
            ).inc()

            # -- AC2 + AC3: Leverage Bound check (FR64, P6.4) ----------------
            risk_checks_total.labels(
                check_type="leverage_bound",
                result="checking",
                exchange=order.exchange,
            ).inc()
            _lb_pass, _lb_reason = await self.check_leverage_bound(order)

            if not _lb_pass:
                _lb_code = _leverage_reason_code(_lb_reason)
                order.mark_rejected(source="leverage_bound", reason=_lb_reason)
                risk_rejections_total.labels(
                    reason=_lb_code, symbol=order.symbol, exchange=order.exchange
                ).inc()
                risk_checks_total.labels(
                    check_type="leverage_bound",
                    result="rejected",
                    exchange=order.exchange,
                ).inc()
                self.logger.warning(
                    f"RISK REJECTION: Leverage bound exceeded for {order.symbol} — {_lb_reason}"
                )
                await self._emit_execution_event_from_order(
                    order,
                    {"status": "rejected"},
                    event_type="rejected",
                    reason=_lb_code,
                )
                _record_orders_total("rejected", order.symbol, order.exchange)
                return {
                    "status": "rejected",
                    "reason": _lb_code,
                    "message": _lb_reason,
                    "rejection_source": "leverage_bound",
                }

            risk_checks_total.labels(
                check_type="leverage_bound",
                result="passed",
                exchange=order.exchange,
            ).inc()
            # -- End AC2+AC3 --------------------------------------------------

            # -- #599: apply the leverage carried on the order (originating
            # from Signal.leverage / CIO's leverage arbiter) before sending
            # the order to the exchange.
            leverage_ok = await self._apply_order_leverage(order)
            if not leverage_ok and self.settings.te_leverage_strict:
                order.mark_rejected(source="exchange", reason="leverage_mismatch")
                await self._emit_execution_event_from_order(
                    order,
                    {"status": "rejected"},
                    event_type="rejected",
                    reason="leverage_mismatch",
                )
                _record_orders_total("rejected", order.symbol, order.exchange)
                return {
                    "status": "rejected",
                    "reason": "leverage_mismatch",
                    "rejection_source": "exchange",
                }

            if (
                getattr(self.settings, "te_cost_filter_enabled", False) is True
                and not order.reduce_only
            ):
                move_bp = planned_move_bp(order)
                rates = commission_rates.get(order.symbol)
                entry_rate = (
                    rates["maker_rate"]
                    if self.settings.te_maker_entry_enabled
                    else rates["taker_rate"]
                )
                round_trip_cost_bp = float(entry_rate + rates["taker_rate"]) * 10_000
                ratio = cost_signal_ratio(move_bp, round_trip_cost_bp)
                self.logger.info(
                    "ORDER COST DIAGNOSTIC symbol=%s side=%s planned_move_bp=%s "
                    "round_trip_cost_bp=%.4f c/S=%s fee_source=%s",
                    order.symbol,
                    order.side,
                    move_bp,
                    round_trip_cost_bp,
                    ratio,
                    rates["source"],
                )

            # #915: store the intent BEFORE the entry is sent. Without a durable record a restart between the
            # fill and the legs would leave the position unprotected, so when data-manager is down nothing is sent.
            if not await pending_entries_module.persist_entry_intent(
                self.oco_manager, order
            ):
                order.mark_rejected(
                    source="validation", reason="pending_entry_store_unavailable"
                )
                await self._emit_execution_event_from_order(
                    order,
                    {"status": "rejected"},
                    event_type="rejected",
                    reason="pending_entry_store_unavailable",
                )
                _record_orders_total("rejected", order.symbol, order.exchange)
                return {
                    "status": "rejected",
                    "reason": "pending_entry_store_unavailable",
                    "rejection_source": "validation",
                }
            try:
                if (
                    self.settings.te_maker_entry_enabled
                    and order.type == OrderType.MARKET.value
                    and not order.reduce_only
                    and self.exchange is not None
                    and hasattr(self.exchange, "get_best_entry_price")
                ):
                    result = await MakerEntryExecutor(
                        self.exchange,
                        self.settings.te_maker_entry_timeout_s,
                        self.settings.te_maker_entry_fallback,
                    ).execute(order)
                    order.target_price = (
                        result.get("intended_price") or order.target_price
                    )
                    order.strategy_metadata["maker_intended_price"] = result.get(
                        "intended_price"
                    )
                    order.strategy_metadata["entry_mode"] = result.get(
                        "entry_mode", "maker"
                    )
                    await self.order_manager.track_order(order, result)
                    result_status = str(result.get("status", "")).lower()
                    event_type: ExecutionEventType = (
                        "filled"
                        if result_status == "filled"
                        else "partial_fill"
                        if result_status == "partially_filled"
                        else "rejected"
                    )
                    await self._emit_execution_event_from_order(
                        order,
                        result,
                        event_type=event_type,
                        reason=str(result.get("entry_mode", "maker_entry")),
                    )
                    if result.get("maker_unfilled"):
                        maker_entry_unfilled_total.labels(
                            symbol=order.symbol, side=order.side
                        ).inc()
                    if result.get("post_only_rejected") or result_status in {
                        "rejected",
                        "failed",
                    }:
                        maker_entry_post_only_rejection_total.labels(
                            symbol=order.symbol, side=order.side
                        ).inc()
                else:
                    self._register_pending_entry(order)
                    result = await self.execute_order(order)
            except Exception:
                # Lost submit: the order may or may not be on the exchange. The record stays "submitting"; recovery
                # looks the order up by client id and gives it legs if it was accepted.
                self.oco_manager.inline_registered.pop(
                    str(order.client_order_id or ""), None
                )
                raise
            await pending_entries_module.mark_entry_submitted(order, result)

            # #546: register the exchange order id -> Signal mapping the instant
            # we have an exchange order_id, synchronously and with no I/O in
            # between. This runs well before create_strategy_position()'s
            # persistence pipeline (seconds of latency / 5s timeouts observed
            # in prod), so the near-instant user-data-stream FILLED callback
            # (_on_user_data_fill) can resolve strategy_id/decision_id without
            # racing that slower path. Best-effort: never blocks order flow.
            self._register_pending_fill_signal(order, result)

            # Update position with distributed state management and create position record
            # Market orders return "NEW" status immediately, which is valid for risk management
            self.logger.info(
                f"🔍 ORDER RESULT CHECK: status={result.get('status') if result else None}, has_result={result is not None}"
            )

            if result and result.get("status") in ["filled", "partially_filled", "NEW"]:
                self.logger.info(
                    f"✅ ORDER STATUS VALID FOR POSITION UPDATE: {order.symbol}"
                )
                # CRITICAL FIX: Position update with retry logic
                position_updated = False
                max_retries = 3

                for attempt in range(max_retries):
                    try:
                        self.logger.info(
                            f"🔄 Updating position for {order.symbol} (attempt {attempt + 1}/{max_retries})"
                        )
                        await asyncio.wait_for(
                            self.position_manager.update_position(order, result),
                            timeout=10.0,  # Increased from 5s to 10s
                        )
                        self.logger.info(
                            f"✅ Position updated | event=position_updated | symbol={order.symbol} | "
                            f"order_id={order.order_id} | position_id={result.get('position_id')}"
                        )
                        position_updated = True
                        self.logger.info(
                            f"🔍 DEBUG: position_updated={position_updated}, breaking from retry loop"
                        )
                        break  # Success, exit retry loop
                    except TimeoutError:
                        if attempt < max_retries - 1:
                            backoff = 2**attempt
                            self.logger.warning(
                                f"⏱️ Position update timed out for {order.symbol} "
                                f"(attempt {attempt + 1}/{max_retries}), retrying in {backoff}s..."
                            )
                            await asyncio.sleep(backoff)
                        else:
                            self.logger.error(
                                f"⏱️ Position update failed after {max_retries} attempts for {order.symbol} - ABORTING risk management"
                            )
                            return result  # Exit without placing risk management orders
                    except Exception as e:
                        if attempt < max_retries - 1:
                            backoff = 2**attempt
                            self.logger.warning(
                                f"❌ Position update failed for {order.symbol}: {e} "
                                f"(attempt {attempt + 1}/{max_retries}), retrying in {backoff}s..."
                            )
                            await asyncio.sleep(backoff)
                        else:
                            self.logger.error(
                                f"❌ Position update failed after {max_retries} attempts for {order.symbol}: {e} - ABORTING risk management"
                            )
                            return result  # Exit without placing risk management orders

                # Only create position record if position update succeeded
                self.logger.info(
                    f"🔍 DEBUG: Exited retry loop for {order.symbol}, position_updated={position_updated}"
                )
                self.logger.info(
                    f"🔍 DEBUG: About to check position_updated={position_updated} for {order.symbol}"
                )
                if position_updated:
                    self.logger.info(
                        f"🔍 DEBUG: ENTERED if position_updated block for {order.symbol}"
                    )
                    try:
                        if not order.reduce_only:
                            await asyncio.wait_for(
                                self.position_manager.create_position_record(
                                    order, result
                                ),
                                timeout=5.0,
                            )
                        self.logger.info(
                            f"✅ Position record created for {order.symbol}"
                        )
                    except TimeoutError:
                        self.logger.error(
                            f"⏱️ Position record creation timed out for {order.symbol} - continuing anyway"
                        )
                    except Exception as e:
                        self.logger.error(
                            f"❌ Position record creation failed for {order.symbol}: {e} - continuing anyway"
                        )

                    # Create strategy position for advanced analytics
                    try:
                        signal = self.order_to_signal.get(order.order_id)
                        if signal and not order.reduce_only:
                            strategy_position_id = await asyncio.wait_for(
                                strategy_position_manager.create_strategy_position(
                                    signal, order, result
                                ),
                                timeout=5.0,
                            )
                            self.logger.debug(
                                f"✅ Strategy position {strategy_position_id} created for {signal.strategy_id}"
                            )

                            # NEW: Map order to strategy position for OCO attribution
                            self.order_to_strategy_position[order.order_id] = (
                                strategy_position_id
                            )
                            if order.position_id:
                                self.strategy_position_to_position[
                                    strategy_position_id
                                ] = order.position_id
                            self.logger.debug(
                                f"📍 Mapped order {order.order_id} → strategy_position {strategy_position_id}"
                            )

                            # Clean up signal mapping
                            del self.order_to_signal[order.order_id]
                            # #546: strategy_positions now has this order's
                            # entry_order_id, so the early exchange_order_id_to_signal
                            # entry (if the WS fill callback hasn't already
                            # consumed/popped it) is no longer needed.
                            self._consume_pending_fill_signal(result)
                        else:
                            self.logger.warning(
                                f"⚠️  No signal found for order {order.order_id} - skipping strategy position creation"
                            )
                    except TimeoutError:
                        self.logger.error(
                            f"⏱️ Strategy position creation timed out for {order.symbol} - continuing anyway"
                        )
                    except Exception as e:
                        self.logger.error(
                            f"❌ Strategy position creation failed for {order.symbol}: {e} - continuing anyway"
                        )

                    # Only place risk management orders if position was successfully updated
                    self.logger.info(
                        f"🔍 DEBUG: About to place risk management orders for {order.symbol}"
                    )
                    self.logger.info(
                        f"🛡️ ATTEMPTING TO PLACE RISK MANAGEMENT ORDERS for {order.symbol} | position_updated={position_updated}"
                    )

                    # #371: Route CONDITIONAL/NEW entries to the deferred-OCO path.
                    # Returning a non-None result means "handled — skip the immediate
                    # OCO placement and the rollback-guarded block below."
                    deferred_result = await self._route_conditional_pending_to_defer(
                        order, result
                    )
                    if deferred_result is not None:
                        return deferred_result

                    try:
                        self.logger.info(
                            f"🔧 Calling _place_risk_management_orders() for {order.symbol}"
                        )
                        await asyncio.wait_for(
                            self._place_risk_management_orders(order, result),
                            timeout=10.0,  # Longer timeout for exchange API calls
                        )
                        self.logger.info(
                            f"✅ Risk management orders placed for {order.symbol}"
                        )
                        await pending_entries_module.mark_legs_done(
                            order, {"legs": "inline"}
                        )
                    except Exception as e:
                        # #915: the durable row stays open until the rollback below is CONFIRMED (flat); a
                        # failed rollback parks it as needs_protection so a restart can still protect the position.
                        failure_context = getattr(e, "oco_failure_context", {})
                        exception_context = _exception_context(e)
                        failure_message = (
                            failure_context.get("failure_message")
                            or exception_context["message"]
                            or failure_context.get("reason")
                            or exception_context["exception_type"]
                        )
                        self.logger.error(
                            "[CRITICAL] OCO placement failed. Initiating atomic "
                            "rollback for symbol %s: leg=%s reason=%s "
                            "exception_type=%s exchange_code=%s sl_result=%s "
                            "tp_result=%s",
                            order.symbol,
                            failure_context.get("failure_leg", "unknown"),
                            failure_message,
                            failure_context.get(
                                "failure_exception_type",
                                exception_context["exception_type"],
                            ),
                            failure_context.get(
                                "exchange_code", exception_context["exchange_code"]
                            ),
                            failure_context.get("sl_result"),
                            failure_context.get("tp_result"),
                        )
                        # Atomic Rollback (AC2 / RC#2 of #424): close the position immediately
                        # via a MARKET reduceOnly order. When local state is incomplete
                        # (no position_id, filled_qty<=0) we fall back to Binance positionRisk
                        # so the position cannot be left unhedged on the exchange.
                        rollback_reason = "atomic_rollback_oco_failure"
                        rollback_position_id = getattr(order, "position_id", None)
                        filled_qty: float = 0.0
                        try:
                            # Prefer the executed amount from result; fall back to the order
                            # amount when result.amount is missing or zero.
                            result_qty = result.get("amount", 0.0)
                            if isinstance(result_qty, str):
                                try:
                                    result_qty = float(result_qty)
                                except (ValueError, TypeError):
                                    result_qty = 0.0
                            filled_qty = (
                                float(result_qty)
                                if result_qty and result_qty > 0
                                else float(order.amount or 0.0)
                            )

                            if filled_qty <= 0:
                                # RC#2: re-derive from Binance positionRisk before skipping —
                                # the exchange is ground truth, the local result dict is not.
                                derived_qty = await self._fetch_binance_position_qty(
                                    order.symbol, order.position_side
                                )
                                if derived_qty > 0:
                                    self.logger.warning(
                                        f"⚠️ filled_qty non-positive ({filled_qty}); derived "
                                        f"rollback qty {derived_qty} from Binance positionRisk for {order.symbol}"
                                    )
                                    filled_qty = derived_qty
                                else:
                                    self.logger.warning(
                                        f"⚠️ Skipping atomic rollback for {order.symbol}: "
                                        f"filled_qty={filled_qty} and Binance reports zero position"
                                    )
                                    result["status"] = "rolled_back_skipped"
                                    result["error"] = f"Risk management failure: {e}"
                                    result["rollback_skipped_reason"] = (
                                        f"non_positive_filled_qty_and_binance_zero: local={filled_qty}"
                                    )
                                    # Binance reports no position: nothing left to protect.
                                    await pending_entries_module.mark_dropped(
                                        order, "rollback_skipped_flat"
                                    )
                                    return result

                            # RC#2: close_position_with_cleanup reaches the exchange via
                            # (symbol, position_side, quantity); position_id is only used
                            # for OCO-cancel + local position-record cleanup, both of which
                            # short-circuit cleanly when it is absent.
                            rollback_result = await self.close_position_with_cleanup(
                                position_id=rollback_position_id or "",
                                symbol=order.symbol,
                                position_side=order.position_side,
                                quantity=filled_qty,
                                reason=rollback_reason,
                            )
                            # close_position_with_cleanup catches internal exch errors
                            # and returns status="failed"/"error" instead of raising —
                            # so we MUST inspect the return value, otherwise a real
                            # Binance failure would be reported as a successful rollback
                            # while the position stays open (defeats AC2 entirely).
                            if not rollback_result or not rollback_result.get(
                                "position_closed"
                            ):
                                rollback_status = (
                                    rollback_result.get("status", "unknown")
                                    if rollback_result
                                    else "no_result"
                                )
                                close_err = (
                                    rollback_result.get("error", "")
                                    if rollback_result
                                    else ""
                                )
                                raise RuntimeError(
                                    f"close_position_with_cleanup did not close position "
                                    f"(status={rollback_status}, error={close_err!r})"
                                )
                            self.logger.info(
                                f"✅ Atomic rollback successful for {order.symbol}"
                            )

                            # Log critical event to audit trail
                            if audit_logger.enabled:
                                audit_logger.log_trade(
                                    {
                                        "event": "atomic_rollback",
                                        "symbol": order.symbol,
                                        "position_id": rollback_position_id,
                                        "reason": "risk_management_failure",
                                        "error": str(e),
                                        "rollback_result": rollback_result,
                                    }
                                )

                            # rolled_back: full path with position_id (OCO + record cleared).
                            # rolled_back_partial: position closed on Binance but no local
                            # position record existed — surfaces the missing-link so ops
                            # can reconcile without leaving the position open.
                            result["status"] = (
                                "rolled_back"
                                if rollback_position_id
                                else "rolled_back_partial"
                            )
                            # #915: an accepted (NEW) or partial close does not prove the side is flat. The entry is
                            # dropped only after a FILLED close that covers filled_qty, else it stays open.
                            await pending_entries_module.settle_after_rollback(
                                order,
                                self.exchange,
                                rollback_result.get("close_result"),
                                filled_qty,
                            )

                        except Exception as rollback_error:
                            self.logger.error(
                                f"❌ CRITICAL: Atomic rollback FAILED for {order.symbol}: {rollback_error}"
                            )
                            result["status"] = "rollback_failed"
                            result["rollback_error"] = str(rollback_error)
                            # The position may still be open and unprotected: keep the durable row open.
                            await pending_entries_module.mark_needs_protection(
                                order, "rollback_failed"
                            )

                            # RC#2: surface to ops via metric + NATS alert so the
                            # unhedged-on-Binance state is observable. Both wrapped in
                            # try/except — the alert path must never break the caller.
                            reason_label = type(rollback_error).__name__
                            try:
                                atomic_rollback_failed_total.labels(
                                    symbol=order.symbol,
                                    reason=reason_label,
                                ).inc()
                            except Exception:
                                self.logger.debug(
                                    "atomic_rollback_failed metric inc failed",
                                    exc_info=True,
                                )
                            try:
                                await alert_publisher.publish(
                                    alert_name=f"rollback_failed.{order.symbol}",
                                    severity="critical",
                                    payload={
                                        "symbol": order.symbol,
                                        "position_side": order.position_side,
                                        "filled_qty": filled_qty,
                                        "rollback_reason": rollback_reason,
                                        "rollback_error": str(rollback_error),
                                        "oco_failure_error": str(e),
                                    },
                                )
                            except Exception:
                                self.logger.debug(
                                    "rollback_failed alert publish failed",
                                    exc_info=True,
                                )

                        # Return result with appropriate error status
                        result["error"] = f"Risk management failure: {e}"
                        return result

            return result

        except Exception as e:
            self.logger.error(f"Order execution with consensus error: {e}")
            return {"status": "error", "error": str(e)}

    async def _emit_execution_event_from_signal(
        self,
        signal: Signal,
        *,
        event_type: ExecutionEventType,
        reason: str,
        order_id: str = "",
        extra: dict[str, Any] | None = None,
        rejection_source: (
            Literal[
                "risk_check",
                "exchange",
                "stale_signal",
                "whitelist",
                "balance",
                "validation",
            ]
            | None
        ) = None,
        rejected_at: datetime | None = None,
    ) -> None:
        """Emit an execution.events.<strategy_id> message keyed off a Signal.

        Per #651 (P6.2 follow-up): when `rejection_source` is provided, the
        structured P6.2 rejection fields ride along in `extra` so the
        data-manager audit-trail captures them on the rejection row. The
        ExecutionEvent model on the subscriber side keeps unknown fields in
        its `payload` dict, so no contract bump is required.
        """
        merged_extra: dict[str, Any] = {
            "symbol": getattr(signal, "symbol", None),
            "side": getattr(signal, "action", None),
        }
        if extra:
            merged_extra.update(extra)
        if rejection_source is not None:
            ts = rejected_at or datetime.now(UTC)
            merged_extra["rejection_source"] = rejection_source
            merged_extra["rejection_reason"] = reason
            merged_extra["rejected_at"] = ts.isoformat()
        try:
            await execution_event_publisher.publish(
                event_type=event_type,
                strategy_id=signal.strategy_id,
                order_id=order_id,
                reason=reason,
                decision_id=signal.decision_id,
                extra=merged_extra,
                client_order_id=signal.client_order_id,  # petrosa_k8s#1127
            )
        except Exception as emit_err:
            self.logger.warning(
                "execution_event emit (signal-keyed) failed for %s: %s",
                signal.strategy_id,
                emit_err,
            )

        await self._feed_halt_detector(
            event_type=event_type,
            rejection_source=rejection_source,
            decision_id=signal.decision_id,
        )

    async def _emit_execution_event_from_order(
        self,
        order: TradeOrder,
        result: dict[str, Any],
        *,
        event_type: ExecutionEventType,
        reason: str,
    ) -> None:
        """Emit an execution.events.<strategy_id> message keyed off an executed TradeOrder.

        Per #651 (P6.2 follow-up): if the order has been through
        `TradeOrder.mark_rejected(...)` (i.e. `rejection_source` is set),
        the structured P6.2 rejection fields ride along in `extra` so the
        data-manager audit-trail captures them on the rejection row.
        """
        strategy_meta = order.strategy_metadata or {}
        strategy_id = strategy_meta.get("strategy_id") or "unknown"
        decision_id = strategy_meta.get("decision_id")
        # Prefer exchange order_id (Binance numeric id) when present; fall back to internal id.
        exchange_order_id = result.get("order_id") if isinstance(result, dict) else None
        order_id = str(exchange_order_id or order.order_id or "")

        fill_qty = None
        fill_price = None
        fee = None
        fee_asset = None
        fill_time: str | None = None
        pnl = None
        if isinstance(result, dict):
            # Binance fills carry total filled qty; partial_fill needs this to be meaningful.
            fill_qty = result.get("amount") or result.get("filled") or None
            fill_price = result.get("fill_price") or result.get("average_price")
            fee = result.get("fees")
            fee_asset = result.get("fee_asset")
            if fee_asset is None:
                fills = result.get("fills") or []
                if isinstance(fills, list):
                    for fill in fills:
                        if isinstance(fill, dict) and fill.get("commissionAsset"):
                            fee_asset = fill.get("commissionAsset")
                            break
            raw_fill_time = result.get("fill_time") or result.get("timestamp")
            if raw_fill_time is not None:
                if isinstance(raw_fill_time, datetime):
                    ts = (
                        raw_fill_time
                        if raw_fill_time.tzinfo
                        else raw_fill_time.replace(tzinfo=UTC)
                    )
                    fill_time = ts.astimezone(UTC).isoformat()
                elif isinstance(raw_fill_time, int | float):
                    # Binance transactTime is ms epoch; simulator may emit ISO already.
                    epoch = float(raw_fill_time)
                    if epoch > 1e12:
                        epoch /= 1000.0
                    fill_time = datetime.fromtimestamp(epoch, tz=UTC).isoformat()
                else:
                    fill_time = str(raw_fill_time)
            pnl = result.get("pnl")

        extra: dict[str, Any] = {
            "symbol": order.symbol,
            "side": order.side,
            "qty": order.amount,
            # petrosa_k8s#1130: lets CIO's execution.events.> listener tell a
            # position-closing fill from a position-opening one without
            # guessing from event_type alone (both use "filled").
            "reduce_only": getattr(order, "reduce_only", None),
        }
        for key in (
            "netting_owner_strategy_id",
            "closed_by_strategy_id",
            "netting_skipped_quantity",
        ):
            if strategy_meta.get(key) is not None:
                extra[key] = strategy_meta[key]
        if event_type in ("filled", "partial_fill"):
            # Hedge mode: a BUY can open a LONG or close a SHORT (petrosa-tradeengine#743)
            ps = position_side_of(getattr(order, "position_side", None))
            if ps is not None:
                extra["position_side"] = ps
        entry_mode = result.get("entry_mode") or strategy_meta.get("entry_mode")
        liquidity = result.get("liquidity")
        if liquidity is None:
            liquidity = "maker" if result.get("maker") is True else "taker"
        if entry_mode is not None:
            extra["entry_mode"] = entry_mode
        extra["liquidity"] = liquidity
        if fill_qty is not None:
            extra["fill_qty"] = fill_qty
            extra["fill_quantity"] = fill_qty
        if fill_price is not None:
            extra["fill_price"] = fill_price
            # PnL calculator in data-manager reads `price`; keep both keys in sync.
            extra["price"] = fill_price
        if fill_time is not None:
            extra["fill_time"] = fill_time
        if fee is not None:
            extra["fee"] = fee
        if fee_asset is not None:
            extra["fee_asset"] = fee_asset
        if pnl is not None:
            extra["pnl"] = pnl
        elif event_type in ("filled", "partial_fill"):
            # Explicit null so audit consumers can distinguish "unknown" from omitted.
            extra["pnl"] = None
        if event_type in ("filled", "partial_fill"):
            cost_fields = build_cost_fields(
                order, result, mark_price=result.get("mark_price")
            )
            extra.update(cost_fields)
            order_type = str(order.type).lower()
            role = "entry"
            if order.reduce_only:
                role = (
                    "stop_loss"
                    if order_type in {"stop", "stop_market"}
                    else "take_profit"
                    if order_type in {"take_profit", "take_profit_market"}
                    else "manual_close"
                )
            record_fill_metrics(
                order_id,
                cost_fields,
                role=role,
                side=str(order.side),
                liquidity=liquidity,
            )
        if order.rejection_source is not None:
            extra["rejection_source"] = order.rejection_source
            extra["rejection_reason"] = order.rejection_reason
            if order.rejected_at is not None:
                extra["rejected_at"] = order.rejected_at.isoformat()
        try:
            await execution_event_publisher.publish(
                event_type=event_type,
                strategy_id=strategy_id,
                order_id=order_id,
                reason=reason,
                decision_id=decision_id,
                timestamp=(datetime.fromisoformat(fill_time) if fill_time else None),
                extra=extra,
                client_order_id=order.client_order_id,  # petrosa_k8s#1127
            )
        except Exception as emit_err:
            self.logger.warning(
                "execution_event emit (order-keyed) failed for %s: %s",
                order.order_id,
                emit_err,
            )

        await self._feed_halt_detector(
            event_type=event_type,
            rejection_source=order.rejection_source,
            decision_id=decision_id,
        )

    async def _feed_halt_detector(
        self,
        *,
        event_type: ExecutionEventType,
        rejection_source: str | None,
        decision_id: str | None,
    ) -> None:
        """Hand one execution event off to the halt-suspected detector.

        Best-effort: never raises into the caller — the order / rejection
        path tolerates an unhealthy observability subsystem.
        """
        try:
            if event_type == "rejected":
                await halt_suspected_detector.on_rejection(
                    rejection_source=rejection_source,
                    decision_id=decision_id,
                )
            elif event_type in ("placed", "filled", "partial_fill"):
                await halt_suspected_detector.on_completion()
        except Exception as exc:
            self.logger.warning(
                "halt_suspected_detector hook failed for event_type=%s: %s",
                event_type,
                exc,
            )

    def _signal_to_order(
        self, signal: Signal, order_params: dict[str, Any] | None = None
    ) -> TradeOrder:
        """Convert a signal to a trade order with dynamic minimum amounts"""
        import uuid

        # Use parameters from signal, but allow overrides from processed order_params
        current_signal = signal.model_copy()
        if order_params:
            if "position_size_pct" in order_params:
                current_signal.position_size_pct = float(
                    order_params["position_size_pct"]
                )
            if "stop_loss_pct" in order_params:
                current_signal.stop_loss_pct = float(order_params["stop_loss_pct"])
            if "take_profit_pct" in order_params:
                current_signal.take_profit_pct = float(order_params["take_profit_pct"])
            if "side" in order_params:
                current_signal.action = order_params["side"]

        # Calculate order amount based on signal quantity or dynamic minimum
        amount = (
            float(order_params["amount"])
            if order_params and "amount" in order_params
            else self._calculate_order_amount(current_signal)
        )

        # Generate unique position ID for tracking
        position_id = str(uuid.uuid4())

        # Determine position side for hedge mode (buy=LONG, sell=SHORT)
        position_side = (
            order_params.get("position_side")
            if order_params and order_params.get("position_side")
            else "LONG"
            if current_signal.action == "buy"
            else "SHORT"
        )

        # Collect all signal parameters for position tracking
        strategy_metadata = {
            "signal_id": current_signal.signal_id or current_signal.id,
            "strategy_id": current_signal.strategy_id,
            "strategy_mode": current_signal.strategy_mode.value,
            "source": current_signal.source,
            "strategy": current_signal.strategy,
            "timeframe": current_signal.timeframe,
            "confidence": current_signal.confidence,
            "strength": current_signal.strength.value,
            "indicators": current_signal.indicators,
            "rationale": current_signal.rationale,
            "llm_reasoning": current_signal.llm_reasoning,
            "metadata": current_signal.metadata,
            "meta": current_signal.meta,
            "decision_id": current_signal.decision_id,
            "signal_price": current_signal.current_price,
            "current_price": current_signal.current_price,
            "signal_timestamp": current_signal.timestamp.isoformat(),
        }
        if order_params:
            for key in (
                "netting_owner_strategy_id",
                "closed_by_strategy_id",
                "netting_skipped_quantity",
            ):
                if order_params.get(key) is not None:
                    strategy_metadata[key] = order_params[key]

        # CRITICAL DEBUG: Log TP/SL values from signal
        self.logger.info(
            f"🔍 SIGNAL TO ORDER CONVERSION | Symbol: {current_signal.symbol} | "
            f"Signal SL: {current_signal.stop_loss} | Signal TP: {current_signal.take_profit} | "
            f"Signal SL_pct: {current_signal.stop_loss_pct} | Signal TP_pct: {current_signal.take_profit_pct}"
        )

        # Create the order
        order = TradeOrder(
            order_id=f"order_{current_signal.strategy_id}_{datetime.now(UTC).timestamp()}",
            symbol=current_signal.symbol,
            side=current_signal.action,
            type=current_signal.order_type.value,
            amount=amount,
            target_price=current_signal.current_price,
            stop_loss=current_signal.stop_loss,
            take_profit=current_signal.take_profit,
            stop_loss_pct=current_signal.stop_loss_pct,
            take_profit_pct=current_signal.take_profit_pct,
            conditional_price=current_signal.conditional_price,
            conditional_direction=current_signal.conditional_direction,
            conditional_timeout=current_signal.conditional_timeout,
            iceberg_quantity=current_signal.iceberg_quantity,
            client_order_id=current_signal.client_order_id,
            status=OrderStatus.PENDING,
            reduce_only=bool(order_params and order_params.get("reduce_only")),
            filled_amount=0.0,
            average_price=0.0,
            time_in_force=current_signal.time_in_force.value,
            position_size_pct=current_signal.position_size_pct,
            leverage=current_signal.leverage,
            created_at=current_signal.timestamp,
            updated_at=current_signal.timestamp,
            simulate=(
                current_signal.meta.get("simulate", False)
                if current_signal.meta
                else False
            ),
            # Hedge mode position tracking
            position_id=(order_params.get("position_id") if order_params else None)
            or position_id,
            position_side=position_side,
            exchange="binance",
            strategy_metadata=strategy_metadata,
        )

        return order

    def _calculate_order_amount(self, signal: Signal) -> float:
        """Calculate order amount ensuring MIN_NOTIONAL is met and supporting position_size_pct"""
        try:
            # Import here to avoid circular imports
            from tradeengine.api import binance_exchange

            # Calculate minimum amount needed to meet MIN_NOTIONAL
            current_price = signal.current_price or 0
            margin, _ = self._notional_margin(signal.symbol)
            min_amount = binance_exchange.calculate_min_order_amount(
                signal.symbol, current_price, margin=margin
            )

            # Determine whether to use percentage or fixed quantity
            # 1. Use quantity IF it's provided AND pct is missing (None)
            # This allows legacy fixed-quantity signals and the test suite to work.
            if (
                signal.quantity
                and signal.quantity > 0
                and signal.position_size_pct is None
            ):
                if signal.quantity < min_amount:
                    self.logger.warning(
                        f"Signal quantity {signal.quantity} is below minimum {min_amount} "
                        f"for {signal.symbol} at ${current_price:.2f}. Using minimum."
                    )
                    amount = min_amount
                else:
                    amount = signal.quantity
            # 2. Otherwise use position_size_pct IF it's provided
            elif signal.position_size_pct and signal.position_size_pct > 0:
                total_portfolio_value = self.position_manager.total_portfolio_value
                if total_portfolio_value > 0 and current_price > 0:
                    # amount = (total_value * pct) / price
                    calculated_amount = (
                        total_portfolio_value * signal.position_size_pct
                    ) / current_price

                    if calculated_amount < min_amount:
                        self.logger.warning(
                            f"Calculated amount {calculated_amount} from {signal.position_size_pct:.2%} size "
                            f"is below minimum {min_amount}. Using minimum."
                        )
                        amount = min_amount
                    else:
                        amount = calculated_amount
                        self.logger.info(
                            f"Amount calculated from position_size_pct ({signal.position_size_pct:.2%}): {amount}"
                        )
                else:
                    self.logger.warning(
                        f"Cannot calculate amount from pct: portfolio_value={total_portfolio_value}, price={current_price}. Using minimum."
                    )
                    amount = min_amount
            # 3. Fallback to quantity if it exists but pct logic failed/was skipped
            elif signal.quantity and signal.quantity > 0:
                amount = max(signal.quantity, min_amount)
            else:
                # Use calculated minimum
                amount = min_amount

            self.logger.info(
                f"Order amount final for {signal.symbol}: amount={amount}, "
                f"signal_qty={signal.quantity}, signal_pct={signal.position_size_pct}, "
                f"min_required={min_amount}, current_price={current_price}"
            )

            return amount

        except Exception as e:
            self.logger.error(
                f"Error calculating order amount for {signal.symbol}: {e}",
                exc_info=True,
            )
            # Fallback: Calculate amount to meet minimum notional with safety margin
            # Use a $110 target notional, which is above the $100 MIN_NOTIONAL for BTCUSDT
            current_price = signal.current_price or 0

            if current_price > 0:
                # Target $110 notional value to avoid MIN_NOTIONAL rejections
                fallback_amount = 110.0 / current_price
                self.logger.warning(
                    f"Using fallback amount {fallback_amount} for {signal.symbol} "
                    f"(target notional: $110.00 at ${current_price:.2f})"
                )
                return fallback_amount
            else:
                # No reliable price available; cannot safely compute an amount
                # that satisfies MIN_NOTIONAL. Abort rather than sending an
                # almost certainly invalid order size.
                self.logger.error(
                    f"Cannot calculate valid order amount for {signal.symbol}: "
                    f"no current price available in fallback path"
                )
                raise ValueError(
                    f"Cannot calculate order amount for {signal.symbol} without a valid price"
                )

    async def execute_order(self, order: TradeOrder) -> dict[str, Any]:
        """Execute a trading order with detailed logging"""
        import time

        start_time = time.time()

        if is_manual_halt_active() and not order.reduce_only:
            return await self._reject_manual_halt(order)

        with tracer.start_as_current_span("dispatcher.execute_order") as span:
            # Add business context attributes to span
            span.set_attribute("order.id", order.order_id or "unknown")
            span.set_attribute("order.symbol", order.symbol)
            span.set_attribute("order.side", order.side)
            span.set_attribute("order.type", order.type)
            span.set_attribute("order.quantity", order.amount)
            if order.target_price:
                span.set_attribute("order.price", order.target_price)
            if order.position_side:
                span.set_attribute("order.position_side", order.position_side)
            span.set_attribute("order.simulate", order.simulate)

            try:
                # Enhanced logging for order execution
                self.logger.debug(
                    f"🔨 EXECUTING ORDER: {order.symbol} {order.side.upper()} "
                    f"{order.amount} @ {order.target_price} | "
                    f"Type: {order.type} | ID: {order.order_id}"
                )

                # Log order
                if audit_logger.enabled:
                    audit_logger.log_order(order.model_dump())

                # Execute order on Binance exchange
                if order.simulate:
                    # Simulated order - just track locally
                    self.logger.debug(
                        f"🎭 SIMULATION MODE: Order {order.order_id} simulated"
                    )
                    result = {"status": "pending", "simulated": True}
                    await self.order_manager.track_order(order, result)
                else:
                    # Real order - execute on Binance
                    if self.exchange:
                        try:
                            self.logger.info(
                                f"📤 SENDING TO BINANCE: {order.symbol} {order.side} "
                                f"{order.amount} @ {order.target_price}"
                            )
                            result = await self.exchange.execute(order)
                            await self.order_manager.track_order(order, result)

                            # Log success with details
                            self.logger.debug(
                                f"✅ BINANCE ORDER EXECUTED: {order.symbol} {order.side} | "
                                f"Status: {result.get('status')} | "
                                f"Order ID: {result.get('order_id', 'N/A')} | "
                                f"Fill Price: {result.get('fill_price', 'N/A')} | "
                                f"Result: {result}"
                            )
                        except Exception as exchange_error:
                            self.logger.error(
                                f"❌ BINANCE EXCHANGE ERROR: {order.symbol} {order.side} | "
                                f"Error: {exchange_error} | Order ID: {order.order_id}",
                                exc_info=True,
                            )
                            # Per #651: an exchange-thrown exception is a
                            # rejection_source="exchange" outcome — mark the
                            # order so the audit-trail row carries the P6.2
                            # structured fields.
                            order.mark_rejected(
                                source="exchange",
                                reason=str(exchange_error)[:200],
                            )
                            result = {"status": "error", "error": str(exchange_error)}
                            await self.order_manager.track_order(order, result)
                    else:
                        # No exchange provided, just track locally
                        self.logger.warning(
                            f"⚠️  NO EXCHANGE CONFIGURED: Order {order.order_id} tracked locally only"
                        )
                        result = {"status": "pending", "no_exchange": True}
                        await self.order_manager.track_order(order, result)

                # Per #651: if the exchange's wrapper returned a "failed"
                # status (binance.py:_format_error_result) without raising,
                # treat that as an exchange-side rejection too — only mark
                # if not already marked by the except clause above.
                if (
                    result is not None
                    and result.get("status") == "failed"
                    and order.rejection_source is None
                ):
                    order.mark_rejected(
                        source="exchange",
                        reason=str(result.get("error", "exchange_failed"))[:200],
                    )

                # Log result
                if audit_logger.enabled:
                    audit_logger.log_order(
                        {
                            "order": order.model_dump(),
                            "result": result,
                        }
                    )

                self.logger.debug(
                    f"📊 ORDER EXECUTION COMPLETE: {order.order_id} | Status: {result.get('status')}"
                )

                # Track order execution metrics
                execution_time = time.time() - start_time
                order_execution_time.labels(
                    symbol=order.symbol, side=order.side
                ).observe(execution_time)
                orders_executed.labels(
                    symbol=order.symbol,
                    side=order.side,
                    status=result.get("status", "unknown"),
                ).inc()

                # Track business metrics
                order_status = result.get("status", "unknown")

                # Emit order execution by type metric
                orders_executed_by_type.labels(
                    order_type=order.type,
                    side=order.side,
                    symbol=order.symbol,
                    exchange=order.exchange,
                ).inc()

                # Calculate and emit order latency (signal → execution)
                if order.meta and "signal_received_at" in order.meta:
                    signal_latency = time.time() - order.meta["signal_received_at"]
                    order_execution_latency_seconds.labels(
                        symbol=order.symbol,
                        order_type=order.type,
                        exchange=order.exchange,
                    ).observe(signal_latency)

                    self.logger.debug(
                        f"📊 ORDER LATENCY: {signal_latency:.3f}s from signal receipt to execution complete"
                    )

                # Track order failures
                if order_status in ["error", "rejected", "cancelled"]:
                    failure_reason = result.get("error", "unknown")
                    order_failures_total.labels(
                        symbol=order.symbol,
                        order_type=order.type,
                        failure_reason=str(failure_reason)[
                            :50
                        ],  # Truncate long error messages
                        exchange=order.exchange,
                    ).inc()

                # #569: record the terminal routing decision. "error" ==
                # exchange raised/returned an error status; "rejected" ==
                # exchange rejected/cancelled the order; anything else
                # (filled/partial/new/pending/accepted/open/working) counts
                # as "accepted" — the order reached and was taken by the
                # exchange (or simulator).
                if order_status == "error":
                    _record_orders_total("error", order.symbol, order.exchange)
                elif order_status in ("rejected", "cancelled", "canceled"):
                    _record_orders_total("rejected", order.symbol, order.exchange)
                else:
                    _record_orders_total("accepted", order.symbol, order.exchange)

                self.execution_observability.record_order(
                    side=order.side,
                    order_type=order.type,
                    outcome=(
                        "error"
                        if order_status == "error"
                        else "rejected"
                        if order_status in ("rejected", "cancelled", "canceled")
                        else "accepted"
                    ),
                    duration_seconds=execution_time,
                )

                # Update span with execution result
                span.set_attribute("order.status", result.get("status", "unknown"))
                if result.get("order_id"):
                    span.set_attribute("order.exchange_id", result.get("order_id"))
                if result.get("fill_price"):
                    span.set_attribute("order.fill_price", result.get("fill_price"))
                span.set_status(trace.Status(trace.StatusCode.OK))

                # Emit execution.events.<strategy_id> for order lifecycle (#586 AC2/AC4).
                # Mapping Binance/exchange statuses onto our four-event vocabulary.
                exch_status_raw = str(result.get("status", "")).lower()
                mapped_event: ExecutionEventType | None = None
                emit_reason = ""
                if exch_status_raw in ("filled",):
                    mapped_event = "filled"
                    emit_reason = "binance_filled"
                elif exch_status_raw in ("partially_filled", "partial", "partial_fill"):
                    mapped_event = "partial_fill"
                    fq = result.get("amount") or 0
                    emit_reason = f"partial_{fq}_of_{order.amount}"
                elif exch_status_raw in (
                    "new",
                    "pending",
                    "accepted",
                    "open",
                    "working",
                ):
                    mapped_event = "placed"
                    emit_reason = (
                        "binance_accepted" if not order.simulate else "simulated_placed"
                    )
                elif exch_status_raw in (
                    "rejected",
                    "expired",
                    "cancelled",
                    "canceled",
                    "failed",
                    "error",
                ):
                    mapped_event = "rejected"
                    err = result.get("error")
                    emit_reason = f"exchange_{exch_status_raw}" + (
                        f": {str(err)[:80]}" if err else ""
                    )

                if mapped_event is not None:
                    await self._emit_execution_event_from_order(
                        order,
                        result,
                        event_type=mapped_event,
                        reason=emit_reason,
                    )
                return result

            except Exception as e:
                self.logger.error(
                    f"❌ ORDER EXECUTION FAILED: {order.order_id} | Error: {e}",
                    exc_info=True,
                )
                if audit_logger.enabled:
                    audit_logger.log_error(
                        {
                            "error": str(e),
                            "order": order.model_dump(),
                            "endpoint": "execute_order",
                        }
                    )
                span.set_status(trace.Status(trace.StatusCode.ERROR, str(e)))
                span.record_exception(e)
                await self._emit_execution_event_from_order(
                    order,
                    {"status": "error", "error": str(e)},
                    event_type="rejected",
                    reason=f"order_execution_exception: {str(e)[:80]}",
                )
                _record_orders_total("error", order.symbol, order.exchange)
                self.execution_observability.record_order(
                    side=order.side,
                    order_type=order.type,
                    outcome="error",
                    duration_seconds=time.time() - start_time,
                )
                return {"status": "error", "error": str(e)}

    def _register_pending_fill_signal(
        self, order: TradeOrder, result: dict[str, Any] | None
    ) -> None:
        """Register exchange_order_id -> Signal the instant an exchange
        order_id is known (#546).

        Synchronous, no I/O — runs immediately after ``execute_order``
        returns, well before ``create_strategy_position()``'s persistence
        pipeline (which can take seconds or time out under data-manager
        load) populates ``strategy_positions``. This lets the near-instant
        user-data-stream FILLED callback (``_on_user_data_fill``) resolve
        strategy_id/decision_id without racing that slower path. Best-effort:
        never raises into the order-execution flow.
        """
        try:
            exch_order_id = result.get("order_id") if isinstance(result, dict) else None
            pending_signal = self.order_to_signal.get(order.order_id)
            if not exch_order_id or pending_signal is None:
                return
            self.exchange_order_id_to_signal[str(exch_order_id)] = pending_signal
            if order.position_id:
                # #737: the position identity too, so a fill never finds "no position identity".
                positions = self.__dict__.setdefault(
                    "exchange_order_id_to_position", {}
                )
                positions[str(exch_order_id)] = order.position_id
                while len(positions) > 500:
                    positions.pop(next(iter(positions)))
            # Bounded FIFO eviction: entries are normally consumed (popped) by
            # _on_user_data_fill within seconds. This cap only guards against
            # unbounded growth for orders that never fill via the user-data
            # stream (rejected/cancelled/simulated orders).
            max_pending = 500
            while len(self.exchange_order_id_to_signal) > max_pending:
                self.exchange_order_id_to_signal.pop(
                    next(iter(self.exchange_order_id_to_signal))
                )
        except Exception as reg_err:
            self.logger.debug(
                "#546: exchange_order_id_to_signal registration failed for %s: %s",
                order.order_id,
                reg_err,
            )

    def _register_pending_entry(self, order: TradeOrder) -> None:
        """Register an entry order's position identity BEFORE it is placed (#737).

        Keyed by the client order id, which the exchange echoes (``c``) on every update, so the fill
        resolves its position with no dependence on how fast the REST response or the strategy position
        arrives. Reduce-only orders are not entries. Best-effort and synchronous: never blocks order flow.
        """
        try:
            if order.reduce_only or not order.client_order_id or not order.position_id:
                return
            pending = self.__dict__.setdefault("pending_entry_by_client_id", {})
            pending[str(order.client_order_id)] = {
                "position_id": order.position_id,
                "signal": self.order_to_signal.get(order.order_id),
            }
            while len(pending) > 500:
                pending.pop(next(iter(pending)))
        except Exception as exc:
            self.logger.debug("#737: pending entry registration failed: %s", exc)

    def _resolve_entry_position_id(
        self, order_id: str, client_order_id: str | None
    ) -> str | None:
        """The position an entry fill belongs to, from the strategy position or the early registrations."""
        from tradeengine.strategy_position_manager import strategy_position_manager

        position = (
            strategy_position_manager.get_strategy_position_by_entry_order_id(order_id)
            if strategy_position_manager is not None
            else None
        )
        if position and position.get("position_id"):
            return str(position["position_id"])
        by_exchange = getattr(self, "exchange_order_id_to_position", {}).get(order_id)
        if by_exchange:
            return by_exchange
        pending = getattr(self, "pending_entry_by_client_id", {}).get(
            str(client_order_id or "")
        )
        return str(pending["position_id"]) if pending else None

    def _on_user_data_trade(self, order_obj: dict[str, Any]) -> None:
        """Aggregate every TRADE of an entry order, partial fills included (#737)."""
        try:
            if bool(order_obj.get("R", False)) or order_obj.get("o", "") in (
                "STOP_MARKET",
                "TAKE_PROFIT_MARKET",
                "STOP",
                "TAKE_PROFIT",
            ):
                # #893: an exit fills in several trades; each adds its rp and trade id.
                if getattr(self, "oco_manager", None) is not None:
                    self.oco_manager.note_exit_trade(order_obj)
                return
            fills = getattr(self.position_manager, "entry_fills", None)
            if isinstance(fills, EntryFillAggregator):
                fills.record(
                    str(order_obj.get("i", "")),
                    order_obj.get("t"),
                    order_obj.get("L"),
                    order_obj.get("l"),
                    order_obj.get("n"),
                    order_obj.get("N"),
                )
        except Exception as exc:
            self.logger.debug("#737: trade aggregation failed: %s", exc)

    def _spawn(self, coroutine: Any) -> None:
        """Run a coroutine in the background, keeping a reference so it is not collected."""
        task = asyncio.create_task(coroutine)
        tasks = self.__dict__.setdefault("_background_tasks", set())
        tasks.add(task)
        task.add_done_callback(tasks.discard)

    async def _finish_fill_when_linked(self, order_obj: dict[str, Any]) -> None:
        """Wait (bounded) for an entry fill's position identity, then handle the fill (#737).

        The fill handler runs inside the user-data stream, so it never waits there. The wait is short
        polling up to ``te_entry_link_wait_seconds``; after it the fill is handled anyway (position row
        written by the position record, which merges the aggregated fills). The `filled` event has
        already been published by the first pass; this pass only writes the position.
        """
        wait = float(
            getattr(getattr(self, "settings", None), "te_entry_link_wait_seconds", 10.0)
        )
        order_id = str(order_obj.get("i", ""))
        deadline = time.monotonic() + wait
        while time.monotonic() < deadline:
            if self._resolve_entry_position_id(order_id, order_obj.get("c")):
                break
            await asyncio.sleep(0.2)
        await self._on_user_data_fill(order_obj, _deferred=True)

    def _consume_pending_fill_signal(self, result: dict[str, Any] | None) -> None:
        """Drop the early exchange_order_id_to_signal entry once
        create_strategy_position() has populated strategy_positions for this
        order (#546) — the fast-path map is no longer needed and would
        otherwise sit until the bounded-retry/FIFO-cap logic clears it.
        """
        exch_order_id = result.get("order_id") if isinstance(result, dict) else None
        if exch_order_id:
            self.exchange_order_id_to_signal.pop(str(exch_order_id), None)

    def _request_leg_sync(
        self, symbol: str | None, position_side: str | None, reason: str
    ) -> None:
        """#651: schedule a protective-leg sync for one side (non-blocking)."""
        manager = getattr(self, "protective_leg_manager", None)
        if manager is None:
            return
        try:
            self.execution_observability.record_protective_leg_action()
            manager.request_sync(symbol, position_side, reason=reason)
        except Exception:
            self.logger.debug("#651: leg sync request failed", exc_info=True)

    def _on_exchange_position_change(self, keys: list[tuple[str, str]]) -> None:
        """#651: user-data ACCOUNT_UPDATE changed these (symbol, side) positions."""
        for symbol, side in keys:
            self._request_leg_sync(symbol, side, "account_update")

    async def _on_protective_leg_replaced(
        self, symbol: str, position_side: str, kind: str, old_id: str, new_id: str
    ) -> None:
        """#651: a leg was resized/migrated/deduplicated (its algoId changed).

        Re-point the strategy-position and durable position records at the new
        id; otherwise /positions/stops-health would see a stale id and re-arm
        the side with a second, full-size leg.
        """
        field = "sl_order_id" if kind == "SL" else "tp_order_id"
        for spid, pos in list(
            getattr(strategy_position_manager, "strategy_positions", {}).items()
        ):
            if str(pos.get(field) or "") != str(old_id):
                continue
            try:
                await strategy_position_manager.set_strategy_position_orders(
                    strategy_position_id=spid,
                    **{field: str(new_id)},
                )
            except Exception as exc:
                self.logger.warning(
                    "#651: could not re-point %s of strategy position %s: %s",
                    field,
                    spid,
                    exc,
                )
        risk_field = "stop_loss_order_id" if kind == "SL" else "take_profit_order_id"
        for pair in self.oco_manager.active_oco_pairs.get(
            f"{symbol}_{position_side}", []
        ):
            position_id = str(pair.get("position_id") or "")
            if (
                str(pair.get(field) or "") != str(new_id)
                or not position_id
                or position_id.startswith("reconciled")
            ):
                continue
            try:
                await self.position_manager.update_position_risk_orders(
                    position_id, **{risk_field: str(new_id)}
                )
            except Exception as exc:
                self.logger.warning(
                    "#651: could not re-point %s of position %s: %s",
                    risk_field,
                    position_id,
                    exc,
                )

    def _exit_fill_values(
        self, order_obj: dict[str, Any]
    ) -> tuple[
        float | None,
        float | None,
        float | None,
        str | None,
        bool,
        dict[str, float] | None,
    ]:
        """``(quantity, average price, fee, fee asset, complete, fee by asset)`` of a filled exit (#973).

        All its trades count: ``l``, ``L`` and ``n`` of the FILLED update belong to the last trade only.
        When the trades seen do not cover the order's cumulative quantity (a lost message), the exchange's own cumulative quantity and
        average price are used and the fee is None: unknown, not the part that was seen.
        """

        def _number(value: Any) -> float | None:
            try:
                return float(value)
            except (TypeError, ValueError):
                return None

        cumulative = _number(order_obj.get("z"))
        last = _number(order_obj.get("l"))
        totals_of = getattr(
            getattr(self, "oco_manager", None), "exit_fill_totals", None
        )
        totals = totals_of(order_obj.get("i"), cumulative) if totals_of else None
        if isinstance(totals, dict):
            return (
                totals["quantity"],
                totals["entry_price"],
                totals["commission_total"],
                totals["commission_asset"] or order_obj.get("N"),
                True,
                totals["commission_by_asset"],
            )
        one_trade = not cumulative or not last or math.isclose(last, cumulative)
        return (
            cumulative or last,
            _number(order_obj.get("ap")) or _number(order_obj.get("L")),
            _number(order_obj.get("n")) if one_trade else None,
            order_obj.get("N"),
            one_trade,
            None,
        )

    async def _record_reduce_only_fill(self, order_obj: dict[str, Any]) -> None:
        """Persist a conditional/reduce-only FILLED event immediately.

        The OCO poll remains the reconciliation owner, but the user-data
        stream is the first source that sees many fills. The position manager's
        exit-order idempotency makes both observations safe.
        """
        manager = getattr(self, "position_manager", None)
        oco_manager = getattr(self, "oco_manager", None)
        if manager is None or oco_manager is None:
            return
        order_id = str(order_obj.get("i", ""))
        pair_match: dict[str, Any] | None = None
        pairs_by_key = getattr(oco_manager, "active_oco_pairs", {})
        for pairs in pairs_by_key.values():
            candidates = pairs if isinstance(pairs, list) else [pairs]
            for pair in candidates:
                if order_id in {
                    str(pair.get("sl_order_id", "")),
                    str(pair.get("tp_order_id", "")),
                }:
                    pair_match = pair
                    break
            if pair_match is not None:
                break
        if not pair_match or not pair_match.get("position_id"):
            return

        quantity, price, fee, fee_asset, _, fee_by_asset = self._exit_fill_values(
            order_obj
        )
        if fee is None and order_obj.get("n") is None:
            fee = 0.0  # the exchange leaves ``n`` out when it charged no commission
        order_type = str(order_obj.get("o", "")).upper()
        close_reason = "take_profit" if "TAKE_PROFIT" in order_type else "stop_loss"
        timestamp = order_obj.get("T")
        exit_time = datetime.now(UTC)
        if isinstance(timestamp, int | float):
            exit_time = datetime.fromtimestamp(
                timestamp / 1000 if timestamp > 1e12 else timestamp, tz=UTC
            )
        await manager.record_position_close(
            position_id=str(pair_match["position_id"]),
            exit_price=price,
            exit_qty=quantity or float(order_obj.get("q") or 0.0),
            exit_order_id=order_id,
            exit_time=exit_time,
            close_reason=close_reason,
            commission=fee,
            trade_id=str(order_obj.get("t", "")) or None,
            fee_asset=fee_asset,
            **_mixed_fee("commission_by_asset", fee_by_asset),
        )

    async def _emit_untracked_protective_fill(
        self,
        order_obj: dict[str, Any],
        exit_rp: tuple[float, str, Any, list[str]] | None = None,
    ) -> None:
        """Publish a triggered protective fill whose MARKET order is untracked.

        ``exit_rp`` is the order's summed ``rp`` and every trade id (#893); without it the update's own
        ``rp`` and ``t`` (one trade) are used.
        """
        if not isinstance(exit_rp, tuple):
            exit_rp = None
        from tradeengine.strategy_position_manager import strategy_position_manager

        symbol = str(order_obj.get("s", ""))
        position_side = position_side_of(order_obj.get("ps"))
        if strategy_position_manager is None or not symbol or not position_side:
            return

        positions = [
            pos
            for pos in strategy_position_manager.get_all_open_strategy_positions()
            if pos.get("symbol") == symbol and pos.get("side") == position_side
        ]
        if not positions:
            return
        position = positions[0]

        def _number(value: Any) -> float | None:
            try:
                return float(value)
            except (TypeError, ValueError):
                return None

        quantity, fill_price, fee, fee_asset, complete, fee_by_asset = (
            self._exit_fill_values(order_obj)
        )
        if fill_price is None or quantity is None:
            return
        pnl = exit_rp[0] if exit_rp else _number(order_obj.get("rp"))
        timestamp = order_obj.get("T")
        fill_time = datetime.now(UTC)
        if isinstance(timestamp, int | float):
            fill_time = datetime.fromtimestamp(
                timestamp / 1000 if timestamp > 1e12 else timestamp, tz=UTC
            )

        await execution_event_publisher.publish(
            event_type="filled",
            strategy_id=str(position.get("strategy_id") or "unknown"),
            order_id=str(order_obj.get("i", "")),
            reason="protective_leg_triggered_fill",
            decision_id=position.get("decision_id"),
            timestamp=fill_time,
            client_order_id=position.get("client_order_id"),
            idempotency_key=f"exit_fill:{order_obj.get('i')}",
            extra={
                # #975: with a trade missing, the summed rp is a part of the result: unknown, not that part.
                "pnl": pnl if complete else None,
                **(
                    {}
                    if complete
                    else {"pnl_unavailable_reason": "incomplete_exit_trades"}
                ),
                "symbol": symbol,
                "side": order_obj.get("S"),
                "position_side": position_side,
                "fill_price": fill_price,
                "price": fill_price,
                "fill_quantity": quantity,
                "fill_qty": quantity,
                "fee": fee,
                "fee_asset": fee_asset,
                "fee_status": "known" if fee is not None else "unknown",
                "trade_id": (
                    (exit_rp[2] if exit_rp else None)
                    or str(order_obj.get("t", ""))
                    or None
                ),
                "trade_ids": (
                    (exit_rp[3] or None)
                    if exit_rp
                    else (
                        [str(order_obj["t"])]
                        if order_obj.get("t") not in (None, "")
                        else None
                    )
                ),
                "algo_id": order_obj.get("a"),
                "reduce_only": True,
                "close_reason": "protective_leg_triggered",
                **_mixed_fee_fields(fee_by_asset),
            },
        )

    async def _on_user_data_fill(
        self, order_obj: dict[str, Any], *, _deferred: bool = False
    ) -> None:
        """Publish a `filled` execution event for an entry fill (#531).

        Invoked by ExchangeTruthStore when an ORDER_TRADE_UPDATE reports a
        FILLED status. The raw Binance `o` payload carries neither strategy_id
        nor decision_id, so they are recovered from the strategy position that
        owns this entry order id. SL/TP exit fills are handled separately by
        the OCO close path (``_emit_oco_exit_filled_event``) and are skipped
        here when reduce_only is set, to avoid a duplicate `filled` event.

        Best-effort: never raises into the truth-store callback.
        """
        try:
            symbol = order_obj.get("s", "")
            order_id = str(order_obj.get("i", ""))
            side = order_obj.get("S", "")
            is_reduce_only = bool(order_obj.get("R", False))
            order_type = order_obj.get("o", "")

            # SL/TP exits are reduce-only and/or STOP/TAKE_PROFIT order types;
            # the OCO close path already emits their `filled` event. Skip here
            # so a single exit does not produce two `filled` events.
            if is_reduce_only or order_type in (
                "STOP_MARKET",
                "TAKE_PROFIT_MARKET",
                "STOP",
                "TAKE_PROFIT",
            ):
                # #891: keep the exchange realized profit so the OCO exit event can use it.
                if getattr(self, "oco_manager", None) is not None:
                    self.oco_manager.note_exit_trade(order_obj)
                if (
                    is_reduce_only
                    and order_type == "MARKET"
                    and not any(
                        order_id
                        in {
                            str(pair.get("sl_order_id", "")),
                            str(pair.get("tp_order_id", "")),
                        }
                        for pairs in getattr(
                            getattr(self, "oco_manager", None), "active_oco_pairs", {}
                        ).values()
                        for pair in (pairs if isinstance(pairs, list) else [pairs])
                    )
                ):
                    await self._emit_untracked_protective_fill(
                        order_obj,
                        getattr(
                            getattr(self, "oco_manager", None),
                            "exit_rp",
                            lambda _id: None,
                        )(order_id),
                    )
                await self._record_reduce_only_fill(order_obj)
                # #651: a closing fill can shrink, flatten or (testnet
                # residual) invert the side — run the post-fill inversion
                # guard and a leg sync for it. Non-blocking.
                _leg_manager = getattr(self, "protective_leg_manager", None)
                if _leg_manager is not None:
                    _leg_manager.on_protective_fill(
                        symbol, order_obj.get("ps"), order_id
                    )
                # #534 (H6 of #977): a FILLED SL/TP leg is the exact signal the
                # 2s poll waits for. When the WS-wake flag is on, nudge the
                # OCO monitor so it re-polls immediately instead of waiting up
                # to 2s. The poll still owns the cancel/close decision, so this
                # only shortens latency and cannot double-cancel. Best-effort.
                if settings.te_oco_ws_wake_enabled:
                    try:
                        self.oco_manager.notify_oco_leg_fill(symbol, order_id)
                    except Exception as wake_err:
                        self.logger.debug(
                            "#534: OCO wake nudge failed for %s: %s",
                            order_id,
                            wake_err,
                        )
                self.logger.debug(
                    "#531: skipping user-data fill for reduce-only/SL-TP order "
                    "%s (%s) — OCO path owns its filled event",
                    order_id,
                    order_type,
                )
                return

            # Recover strategy_id + decision_id, preferring the synchronous
            # exchange_order_id_to_signal map (#546) registered the instant
            # execute_order() returns — this beats the near-instant WS FILLED
            # delivery racing ahead of create_strategy_position()'s slower,
            # I/O-bound persistence pipeline (which populates
            # strategy_positions only after it completes, and can take
            # seconds or time out — see #546 root cause). Fall back to the
            # strategy-position lookup (covers callbacks that fire after
            # create_strategy_position already finished), then to one short
            # bounded retry for the residual sub-second window where even the
            # early map has not landed yet.
            from tradeengine.strategy_position_manager import (
                strategy_position_manager,
            )

            intended_hint: dict[str, float | None] = {}

            def _resolve_from_signal_map() -> tuple[str, str | None] | None:
                sig = self.exchange_order_id_to_signal.pop(order_id, None)
                if sig is None:
                    return None
                # The price the decision was taken at: what the fill's slippage is measured against (#561)
                intended_hint["price"] = (
                    getattr(sig, "target_price", None)
                    if str(order_type).upper() == "LIMIT"
                    and getattr(sig, "target_price", None)
                    else getattr(sig, "current_price", None)
                )
                return (sig.strategy_id or "unknown", sig.decision_id)

            def _resolve_from_strategy_position() -> tuple[str, str | None] | None:
                if strategy_position_manager is None:
                    return None
                pos = strategy_position_manager.get_strategy_position_by_entry_order_id(
                    order_id
                )
                if not pos:
                    return None
                return (pos.get("strategy_id", "unknown"), pos.get("decision_id"))

            def _pending_entry() -> dict[str, Any] | None:
                return getattr(self, "pending_entry_by_client_id", {}).get(
                    str(order_obj.get("c") or "")
                )

            def _resolve_from_pending_entry() -> tuple[str, str | None] | None:
                # #961: registered under the client order id BEFORE the order is sent, so it is there even
                # when the fill beats the REST reply. Not consumed: the deferred pass resolves it again.
                sig = (_pending_entry() or {}).get("signal")
                if sig is None or not getattr(sig, "decision_id", None):
                    return None
                intended_hint.setdefault(
                    "price",
                    getattr(sig, "target_price", None)
                    if str(order_type).upper() == "LIMIT"
                    and getattr(sig, "target_price", None)
                    else getattr(sig, "current_price", None),
                )
                return (sig.strategy_id or "unknown", sig.decision_id)

            def _best_resolution() -> tuple[str, str | None] | None:
                # Prefer whichever source has a non-None decision_id; a tuple
                # with decision_id=None is still "truthy" in Python, so a
                # plain `or` chain would wrongly short-circuit on it.
                from_signal = _resolve_from_signal_map()
                if from_signal is not None and from_signal[1] is not None:
                    return from_signal
                from_position = _resolve_from_strategy_position()
                if from_position is not None and from_position[1] is not None:
                    return from_position
                from_pending = _resolve_from_pending_entry()
                if from_pending is not None:
                    return from_pending
                return from_signal or from_position

            strategy_id = "unknown"
            decision_id: str | None = None
            resolved = _best_resolution()
            if resolved is None or resolved[1] is None:
                # #546: sub-second residual race — the exchange REST response
                # (and thus both lookup sources) may not have landed yet even
                # though the WS FILLED event already arrived. One short,
                # bounded wait covers this without risking indefinite delay
                # of a best-effort callback.
                await asyncio.sleep(0.25)
                retried = _best_resolution()
                if retried is not None:
                    resolved = retried
            if resolved is not None:
                strategy_id, decision_id = resolved

            attribution_origin: str | None = None
            if not decision_id:
                # #961: once per fill (the deferred pass repeats the lookup, not the report).
                attribution_origin = (
                    "pending_entry_without_signal"
                    if _pending_entry() is not None
                    else "unregistered"
                )
                if not _deferred:
                    unattributed_entry_fills_total.labels(
                        origin=attribution_origin
                    ).inc()
                    self.logger.warning(
                        "#531: entry fill for order %s (%s) has no decision_id (%s) — the "
                        "`filled` event will be dropped by the data-manager consumer.",
                        order_id,
                        strategy_id,
                        attribution_origin,
                    )

            # Binance ORDER_TRADE_UPDATE fill fields:
            #   L = last filled price, z = cumulative filled qty,
            #   n = commission, N = commission asset, rp = realized pnl,
            #   T = transaction time (ms epoch).
            #   c = original client order ID (petrosa_k8s#1127).
            def _to_float(v: Any) -> float | None:
                try:
                    return float(v)
                except (TypeError, ValueError):
                    return None

            fill_price = _to_float(order_obj.get("L")) or _to_float(order_obj.get("ap"))
            cumulative_qty = _to_float(order_obj.get("z"))
            fill_qty = (
                _to_float(order_obj.get("l"))
                or cumulative_qty
                or _to_float(order_obj.get("q"))
            )
            fee = _to_float(order_obj.get("n"))
            fee_asset = order_obj.get("N")
            trade_id = str(order_obj.get("t", order_obj.get("trade_id", "")))
            pnl = _to_float(order_obj.get("rp"))
            fill_time = None
            raw_ts = order_obj.get("T")
            if isinstance(raw_ts, int | float):
                epoch = float(raw_ts)
                if epoch > 1e12:
                    epoch /= 1000.0
                fill_time = datetime.fromtimestamp(epoch, tz=UTC).isoformat()

            entry_position = (
                strategy_position_manager.get_strategy_position_by_entry_order_id(
                    order_id
                )
            )
            client_order_id = order_obj.get("c")
            position_id = self._resolve_entry_position_id(order_id, client_order_id)
            if not position_id and not _deferred:
                # The fill beat every registration (no client order id, REST response not back yet):
                # never skip the write. The `filled` event goes out now; the position write is redone
                # once the position identity exists (#737).
                self._spawn(self._finish_fill_when_linked(order_obj))
            idempotency_key = f"{order_id}:{trade_id}" if trade_id else order_id
            # The position takes the economics of ALL the order's fills: VWAP price, summed fee (#737).
            fills = getattr(
                getattr(self, "position_manager", None), "entry_fills", None
            )
            aggregate = (
                fills.record(order_id, trade_id, fill_price, fill_qty, fee, fee_asset)
                if isinstance(fills, EntryFillAggregator)
                else None
            )
            if position_id and hasattr(self, "position_manager"):
                persist_task = asyncio.create_task(
                    self.position_manager.persist_entry_fill(
                        {
                            "position_id": position_id,
                            # #961: an unresolved fill must not overwrite the row's strategy with "unknown"
                            **(
                                {"strategy_id": strategy_id, "decision_id": decision_id}
                                if decision_id
                                else {}
                            ),
                            "symbol": symbol,
                            "position_side": (
                                entry_position.get("side")
                                if entry_position
                                else ("LONG" if side == "BUY" else "SHORT")
                            ),
                            "entry_price": (
                                aggregate["entry_price"] if aggregate else fill_price
                            ),
                            "quantity": cumulative_qty or fill_qty,
                            "commission": fee,
                            "entry_commission": fee,
                            "commission_total": (
                                aggregate["commission_total"]
                                if aggregate
                                and aggregate["commission_total"] is not None
                                else fee
                            ),
                            "commission_asset": (
                                aggregate["commission_asset"] or fee_asset
                                if aggregate
                                else fee_asset
                            ),
                            "fee_asset": fee_asset,
                            "entry_trade_ids": (
                                aggregate["trade_ids"]
                                if aggregate
                                else ([trade_id] if trade_id else [])
                            ),
                            "entry_order_id": order_id,
                            "trade_id": trade_id,
                            "order_id": order_id,
                            "entry_time": fill_time,
                            # The exchange NAME: the client object is not JSON serializable, so every entry
                            # fill failed to persist (#755)
                            "exchange": exchange_name_of(
                                (entry_position or {}).get("exchange")
                            ),
                            "idempotency_key": idempotency_key,
                            "status": "open",
                        }
                    )
                )
                try:
                    await asyncio.wait_for(
                        asyncio.shield(persist_task),
                        timeout=float(
                            getattr(
                                getattr(self.position_manager, "settings", None),
                                "te_entry_persist_timeout_seconds",
                                1.0,
                            )
                        ),
                    )
                except TimeoutError:
                    self.logger.error(
                        "Entry fill persistence exceeded its callback timeout; continuing"
                    )
            elif not position_id and _deferred:
                self.logger.error(
                    "Entry fill %s has no position identity; position write skipped",
                    order_id,
                )

            if _deferred:
                return  # the `filled` event was published by the first pass

            extra: dict[str, Any] = {
                "symbol": symbol,
                "side": side,
                "position_id": position_id,
                "trade_id": trade_id,
                "commission": fee,
                "commission_asset": fee_asset,
            }
            # Hedge mode: Binance sends the position side as ``ps`` (petrosa-tradeengine#743)
            ps = position_side_of(order_obj.get("ps"))
            if ps is not None:
                extra["position_side"] = ps
            if fill_price is not None:
                extra["fill_price"] = fill_price
                extra["price"] = fill_price
            if fill_qty is not None:
                extra["fill_quantity"] = fill_qty
                extra["fill_qty"] = fill_qty
            if fee is not None:
                extra["fee"] = fee
                extra["fee_status"] = "known"
            else:
                extra["fee_status"] = "unknown"
            if fee_asset is not None:
                extra["fee_asset"] = fee_asset
            if fill_time is not None:
                extra["fill_time"] = fill_time
            extra["pnl"] = pnl  # entry fills usually have rp=0; keep explicit
            if attribution_origin:
                extra["attribution_origin"] = attribution_origin  # #961
            # Cost telemetry of the fill (#561): slippage against the price the signal carried. The live
            # entries are user-data-stream fills, so this is where it has to be emitted.
            telemetry = fill_cost_fields(
                symbol=symbol,
                side=str(side),
                order_type=str(order_type),
                fill_price=fill_price,
                quantity=fill_qty,
                fee=fee,
                fee_asset=fee_asset,
                intended_price=intended_hint.get("price"),
            )
            extra.update(telemetry)
            record_fill_metrics(
                order_id,
                telemetry,
                role="entry",
                side=str(side),
                liquidity="maker" if order_obj.get("m") else "taker",
            )

            await execution_event_publisher.publish(
                event_type="filled",
                strategy_id=strategy_id,
                order_id=order_id,
                reason="user_data_stream_fill",
                decision_id=decision_id,
                extra=extra,
                client_order_id=order_obj.get("c"),  # petrosa_k8s#1127
                idempotency_key=idempotency_key,
            )
        except Exception as emit_err:
            self.logger.warning(
                "#531: failed to publish user-data `filled` event: %s",
                emit_err,
            )

    @staticmethod
    def _stop_floor_state(symbol: str | None = None) -> dict[str, Any]:
        """The stop-loss floors that shape every stop actually placed, and their sources (#738).

        ``min_sl_distance_pct`` (percent, from ``TE_MIN_SL_DISTANCE_PCT``) is how far from the LIVE market a stop
        must sit; a closer one is widened to it. ``min_sl_entry_distance_pct`` (a fraction, from
        ``MIN_SL_DISTANCE_PCT``, #724) is the floor on a percentage stop's distance from the entry. The source
        is ``env`` when the variable is set and ``fallback`` when the built-in default applies.

        With a ``symbol`` the floor is the one in force for it (petrosa-tradeengine#742): ``derived`` from the
        volatility and the exchange filters, ``fallback`` (the fixed value) when an input is missing, ``env`` when
        pinned; ``stop_floor`` carries sigma_1h, H, q and the parts. The value stays in PERCENT (6.0 = 6%), as
        before; ``min_sl_entry_distance_pct`` is a fraction.
        """
        from shared.config import Settings
        from shared.constants import MIN_SL_DISTANCE_PCT

        def source(name: str) -> str:
            return "env" if os.environ.get(name, "").strip() else "fallback"

        state = {
            "min_sl_distance_pct": float(Settings().te_min_sl_distance_pct),
            "min_sl_distance_source": source("TE_MIN_SL_DISTANCE_PCT"),
            "min_sl_entry_distance_pct": float(MIN_SL_DISTANCE_PCT),
            "min_sl_entry_distance_source": source("MIN_SL_DISTANCE_PCT"),
        }
        if symbol:
            state.update(stop_floor.floor(symbol).as_state())
        return state

    def _exposure_caps_state(self) -> dict[str, Any] | None:
        """The volatility-derived caps with their sources; None when they cannot be read."""
        try:
            state = self.position_manager.exposure_caps_state()
            return state if isinstance(state, dict) else None
        except Exception as exc:  # /state must never fail on this
            self.logger.warning("Exposure caps unavailable: %s", exc)
            return None

    def get_cio_state(self, symbol: str) -> dict[str, Any]:
        """
        Aggregates real-time state data for the CIO TriggerContext.
        Ground-truth only, no fabrication.
        """
        from shared.config import settings

        portfolio_data = self.position_manager.get_cio_portfolio_summary(symbol)
        # Per-symbol notional (USD) of the open positions: the held pairs, for the CIO's drawdown basket and
        # the volatility-derived exposure caps (petrosa_k8s#1239, rules 5 and 11)
        try:
            by_symbol = self.position_manager.get_notional_by_symbol()
            if isinstance(by_symbol, dict):
                portfolio_data = {
                    **portfolio_data,
                    "net_notional_by_symbol": {
                        s: v["net"] for s, v in by_symbol.items()
                    },
                    "gross_notional_by_symbol": {
                        s: v["gross"] for s, v in by_symbol.items()
                    },
                }
        except Exception as exc:  # /state must never fail on this
            self.logger.warning("Per-symbol notional unavailable: %s", exc)
        active_orders = self.order_manager.get_active_orders()

        # Calculate symbol-specific order count
        symbol_orders_count = sum(1 for o in active_orders if o.get("symbol") == symbol)

        # Build ground-truth state object. The capital fields are also exposed
        # at the top level for lightweight consumers of /state.
        capital_fields = {
            "capital_base": self.position_manager.capital_base,
            "equity": self.position_manager.equity,
            "available_margin": self.position_manager.available_margin,
            "capital_base_as_of": (
                self.position_manager.capital_base_as_of.isoformat()
                if self.position_manager.capital_base_as_of
                else None
            ),
            "gross_notional": self.position_manager.get_notional_summary()[0],
            "net_notional": self.position_manager.get_notional_summary()[1],
            "risk_at_stop_gross": self.position_manager.get_risk_at_stop(gross=True),
            "risk_at_stop_net": self.position_manager.get_risk_at_stop(gross=False),
            "risk_at_stop_total": self.position_manager.get_risk_at_stop(gross=False),
        }
        policy = getattr(settings, "te_hedge_netting_policy", "allow_both")
        same_symbol_offset = offset_notional(
            strategy_position_manager.get_all_open_strategy_positions(), symbol
        )
        return {
            **capital_fields,
            "hedge_netting_policy": policy,
            "same_symbol_offset_notional": same_symbol_offset,
            "portfolio": portfolio_data,
            "risk_limits": {
                "max_drawdown_pct": settings.max_daily_loss_pct,  # Closest mapping in shared/config
                "max_orders_global": getattr(settings, "max_algo_orders", 10),
                "max_orders_per_symbol": getattr(
                    settings, "max_algo_orders_per_symbol", 2
                ),
                "max_position_size_usd": getattr(
                    settings, "max_position_size_usd", 1000.0
                ),
                **self._stop_floor_state(symbol),
                "exposure_caps": self._exposure_caps_state(),
            },
            "env_stats": {
                "global_drawdown_pct": max(-self.position_manager.get_daily_pnl(), 0.0)
                / max(self.position_manager.total_portfolio_value, 1.0),
                "open_orders_global": len(active_orders),
                "open_orders_symbol": symbol_orders_count,
                "available_capital_usd": self.position_manager.total_portfolio_value,
                **capital_fields,
            },
        }

    def get_signal_summary(self) -> dict[str, Any]:
        """Get signal processing summary"""
        return self.signal_aggregator.get_signal_summary()

    def set_strategy_weight(self, strategy_id: str, weight: float) -> None:
        """Set weight for a strategy"""
        self.signal_aggregator.set_strategy_weight(strategy_id, weight)

    def get_positions(self) -> dict[str, Any]:
        """Get all positions"""
        return self.position_manager.get_positions()

    def get_position(self, symbol: str) -> dict[str, Any] | None:
        """Get specific position"""
        return self.position_manager.get_position(symbol)

    def get_portfolio_summary(self) -> dict[str, Any]:
        """Get portfolio summary"""
        return self.position_manager.get_portfolio_summary()

    def get_active_orders(self) -> list[dict[str, Any]]:
        """Get all active orders"""
        return self.order_manager.get_active_orders()

    def get_conditional_orders(self) -> list[dict[str, Any]]:
        """Get all conditional orders"""
        return self.order_manager.get_conditional_orders()

    def get_order_history(self) -> list[dict[str, Any]]:
        """Get order history"""
        return self.order_manager.get_order_history()

    def get_order_summary(self) -> dict[str, Any]:
        """Get order summary"""
        return self.order_manager.get_order_summary()

    def get_order(self, order_id: str) -> dict[str, Any] | None:
        """Get specific order"""
        return self.order_manager.get_order(order_id)

    def cancel_order(self, order_id: str) -> bool:
        """Cancel an order"""
        return self.order_manager.cancel_order(order_id)

    async def get_account_info(self) -> dict[str, Any]:
        """Get account information"""
        try:
            # This would integrate with the exchange to get real account info
            # For now, return a placeholder
            return {
                "account_type": "simulated",
                "balances": {
                    "BTC": {"free": "0.1", "locked": "0.0"},
                    "USDT": {"free": "5000.0", "locked": "0.0"},
                },
                "total_balance_usdt": 5000.0,
                "positions": self.get_positions(),
                "pnl": {
                    "total": 0.0,
                    "daily": self.position_manager.get_daily_pnl(),
                    "unrealized": self.position_manager.get_total_unrealized_pnl(),
                },
                "risk_metrics": {
                    "max_position_size": 0.1,
                    "max_daily_loss": 100.0,
                    "current_exposure": self.position_manager._calculate_portfolio_exposure(),
                },
            }
        except Exception as e:
            self.logger.error(f"Error getting account info: {e}")
            return {"error": str(e)}

    async def get_price(self, symbol: str) -> float:
        """Get current price for a symbol"""
        try:
            # This would integrate with price feeds
            # For now, return a placeholder
            base_prices = {
                "BTCUSDT": 45000.0,
                "ETHUSDT": 3000.0,
                "ADAUSDT": 0.5,
            }
            return base_prices.get(symbol, 100.0)
        except Exception as e:
            self.logger.error(f"Error getting price for {symbol}: {e}")
            return 0.0

    def get_metrics(self) -> dict[str, Any]:
        """Get system metrics"""
        return {
            "positions_count": len(self.get_positions()),
            "active_orders_count": len(self.get_active_orders()),
            "conditional_orders_count": len(self.get_conditional_orders()),
            "daily_pnl": self.position_manager.get_daily_pnl(),
            "total_unrealized_pnl": self.position_manager.get_total_unrealized_pnl(),
        }

    async def _route_conditional_pending_to_defer(
        self, order: TradeOrder, result: dict[str, Any]
    ) -> dict[str, Any] | None:
        """#371: Route CONDITIONAL+NEW entries to the deferred-OCO path.

        Returns:
            - None  → caller should proceed with immediate OCO placement (default path)
            - dict  → the (possibly mutated) result; caller must return it immediately
                      and skip the rollback-guarded block. A CONDITIONAL+NEW order has
                      no live exchange position yet, so defer-path failures must NOT
                      trigger atomic MARKET rollback against a non-existent position.
        """
        if not self.oco_manager._is_conditional_pending_entry(order, result):
            return None

        entry_oid = str(result.get("order_id") or "")
        if not entry_oid:
            # Exchange accepted a CONDITIONAL but returned no order_id.
            # Surface loudly — silent return would leave the eventual fill
            # unprotected by SL/TP.
            self.logger.error(
                f"[CRITICAL] CONDITIONAL entry for {order.symbol} returned "
                f"status=NEW but no order_id — cannot defer OCO. "
                f"Position will be UNPROTECTED if the entry triggers. "
                f"result={result}"
            )
            result["status"] = "deferred_oco_failed"
            result["error"] = (
                "Missing entry_order_id for CONDITIONAL — OCO cannot be deferred"
            )
            return result

        try:
            await self.oco_manager.defer_oco_until_filled(order, entry_oid)
            self.logger.info(
                f"⏸️ Skipping immediate risk-management placement for {order.symbol}: "
                f"entry is CONDITIONAL/NEW, OCO deferred until FILLED"
            )
            return result
        except Exception as defer_err:
            # Defer-path failure: log loudly but DO NOT trigger rollback.
            # The CONDITIONAL is on the exchange in NEW state; closing it
            # requires cancel_order, not market-close.
            self.logger.error(
                f"[CRITICAL] Failed to defer OCO for CONDITIONAL "
                f"{order.symbol} (entry {entry_oid}): {defer_err}. "
                f"Eventual fill will be UNPROTECTED unless operator intervenes."
            )
            result["status"] = "deferred_oco_failed"
            result["error"] = f"defer_oco_until_filled raised: {defer_err}"
            return result

    async def _reanchor_entry_price_if_stale(
        self, symbol: str, entry_price: float
    ) -> float:
        """Re-anchor a stale entry/reference price to live market (#501 AC2).

        Returns the live market price when ``entry_price`` deviates beyond the
        symbol's PERCENT_PRICE band; otherwise returns ``entry_price`` unchanged.
        Any resolution failure is non-fatal — the original ``entry_price`` is
        preserved so this guard can never make the fill path worse.
        """
        if entry_price <= 0 or self.exchange is None:
            return entry_price
        try:
            live_price = float(await self.exchange._get_current_price(symbol))
        except Exception as ref_err:  # pragma: no cover - defensive
            self.logger.warning(
                f"⚠️ #501 re-anchor: could not resolve live price for "
                f"{symbol}: {ref_err}. Keeping entry_price {entry_price}."
            )
            return entry_price
        if live_price <= 0:
            return entry_price

        # Resolve the PERCENT_PRICE band; default to ±10% if unavailable.
        mult_up, mult_down = 1.10, 0.90
        try:
            band = self.exchange.get_percent_price_filter(symbol)
            mult_up = float(band.get("multiplierUp", mult_up))
            mult_down = float(band.get("multiplierDown", mult_down))
        except Exception:  # pragma: no cover - defensive
            pass

        upper = live_price * mult_up
        lower = live_price * mult_down
        if entry_price > upper or entry_price < lower:
            deviation_pct = abs(entry_price - live_price) / live_price * 100.0
            self.logger.warning(
                f"⚠️ #501 STALE ANCHOR: entry_price {entry_price} for {symbol} "
                f"deviates {deviation_pct:.2f}% from live market {live_price} "
                f"(band {lower:.6f}–{upper:.6f}). Re-anchoring SL/TP reference "
                f"to live market price."
            )
            return live_price
        return entry_price

    async def _place_risk_management_orders(
        self, order: TradeOrder, result: dict[str, Any]
    ) -> None:
        """Place stop loss and take profit orders with OCO behavior after successful position execution"""
        try:
            # ENTRY LOG - Always log when this method is called
            self.logger.info(
                f"🔧 ENTERING _place_risk_management_orders | Symbol: {order.symbol} | "
                f"SL: {order.stop_loss} | TP: {order.take_profit} | "
                f"Exchange: {self.exchange is not None} | Reduce_only: {order.reduce_only}"
            )

            if not self.exchange:
                self.logger.warning(
                    "No exchange configured, cannot place risk management orders"
                )
                return

            # Only place risk management orders for position-opening orders (not reduce_only)
            if order.reduce_only:
                self.logger.debug(
                    "Skipping risk management orders for reduce_only order"
                )
                return

            # AC1 (#460): check-before-place — skip if exchange already has a protective order
            if self.user_data_consumer is not None:
                _PROTECTIVE_TYPES = frozenset(
                    {"STOP_MARKET", "STOP", "TAKE_PROFIT_MARKET", "TAKE_PROFIT"}
                )
                requested_side = str(order.position_side or "").upper()
                if requested_side not in {"LONG", "SHORT", "BOTH"}:
                    requested_side = (
                        "LONG" if str(order.side).lower() == "buy" else "SHORT"
                    )
                existing_protective = [
                    o
                    for o in self.user_data_consumer.store.get_open_orders(order.symbol)
                    if o.order_type.upper() in _PROTECTIVE_TYPES
                    and str(getattr(o, "position_side", "BOTH") or "BOTH").upper()
                    in {requested_side, "BOTH"}
                ]
                if existing_protective:
                    order_placement_skipped_total.labels(reason="already_armed").inc()
                    self.logger.info(
                        f"⏭️ Skipping protective order placement for {order.symbol}: "
                        f"exchange already has {len(existing_protective)} armed protective "
                        f"order(s) ({[o.order_type for o in existing_protective]}). "
                        "Skipping to prevent duplicates."
                    )
                    return

            # Ensure entry_price is a float for OCO math and logging
            # Fallback to order.target_price if fill_price is missing or zero
            entry_price_raw = result.get("fill_price")

            def is_zero(val: Any) -> bool:
                if not val:
                    return True
                try:
                    return float(val) == 0
                except (ValueError, TypeError):
                    return True

            if is_zero(entry_price_raw):
                entry_price_raw = result.get("price")
            if is_zero(entry_price_raw):
                entry_price_raw = order.target_price

            try:
                entry_price = (
                    float(entry_price_raw) if entry_price_raw is not None else 0.0
                )
            except (ValueError, TypeError):
                self.logger.warning(
                    f"⚠️ Could not cast entry_price '{entry_price_raw}' to float"
                )
                entry_price = 0.0

            contracted_stop = order_stop_contract(order)
            if contracted_stop is not None:
                entry_price = contracted_stop["reference_price"]

            # #501 AC2: re-anchor a STALE reference price to live market.
            # The old code only fell back to live market when entry_price <= 0.
            # A non-zero-but-stale signal price (order.target_price =
            # signal.current_price) would still be preferred, so all downstream
            # SL/TP percentages were computed off a suspect anchor. Force the
            # live-market fallback whenever the resolved entry_price deviates
            # beyond the symbol's PERCENT_PRICE band from the current market.
            if (
                entry_price > 0
                and self.exchange is not None
                and contracted_stop is None
            ):
                entry_price = await self._reanchor_entry_price_if_stale(
                    order.symbol, entry_price
                )

            # MIN SL DISTANCE FLOOR: enforce a minimum safe distance against
            # premature stop-outs from strategy anomalies or micro-volatility.
            from shared.constants import MIN_SL_DISTANCE_PCT

            if (
                order.stop_loss_pct is not None
                and order.stop_loss_pct > 0
                and order.stop_loss_pct < MIN_SL_DISTANCE_PCT
            ):
                self.logger.warning(
                    f"⚠️ SL FLOOR: stop_loss_pct {order.stop_loss_pct * 100:.3f}% is below "
                    f"floor {MIN_SL_DISTANCE_PCT * 100:.3f}% for {order.symbol}. "
                    f"Overriding to floor."
                )
                order.stop_loss_pct = MIN_SL_DISTANCE_PCT
                # Drop any precomputed absolute stop_loss so it gets recomputed
                # from the floored percentage below.
                order.stop_loss = None

            # If an absolute stop_loss was provided directly, enforce the floor
            # on its implied distance from entry as well.
            if (
                order.stop_loss
                and order.stop_loss > 0
                and entry_price > 0
                and (
                    (order.side == "buy" and order.stop_loss < entry_price)
                    or (order.side != "buy" and order.stop_loss > entry_price)
                )
            ):
                implied_pct = abs(entry_price - order.stop_loss) / entry_price
                if implied_pct < MIN_SL_DISTANCE_PCT:
                    self.logger.warning(
                        f"⚠️ SL FLOOR: stop_loss {order.stop_loss} implies "
                        f"{implied_pct * 100:.3f}% distance from entry {entry_price} "
                        f"for {order.symbol}, below floor {MIN_SL_DISTANCE_PCT * 100:.3f}%. "
                        f"Overriding to floor."
                    )
                    order.stop_loss_pct = MIN_SL_DISTANCE_PCT
                    order.stop_loss = None

            # CRITICAL FIX: Calculate absolute prices from percentages if missing
            if not order.stop_loss and order.stop_loss_pct and entry_price > 0:
                if order.side == "buy":  # LONG
                    order.stop_loss = entry_price * (1 - order.stop_loss_pct)
                else:  # SHORT
                    order.stop_loss = entry_price * (1 + order.stop_loss_pct)
                self.logger.info(
                    f"Calculated stop_loss price: {order.stop_loss} from {order.stop_loss_pct * 100}%"
                )

            if not order.take_profit and order.take_profit_pct and entry_price > 0:
                if order.side == "buy":  # LONG
                    order.take_profit = entry_price * (1 + order.take_profit_pct)
                else:  # SHORT
                    order.take_profit = entry_price * (1 - order.take_profit_pct)
                self.logger.info(
                    f"Calculated take_profit price: {order.take_profit} from {order.take_profit_pct * 100}%"
                )

            # SL/TP DIRECTION VALIDATION (#479): always enforce position-side-correct
            # protective price BEFORE OCO placement. Three robustness gaps the
            # 2026-06-18 BNB/LTC/LINK incident exposed:
            #   1. The old guard required entry_price > 0, but fresh MARKET orders
            #      return result.fill_price=None and target_price=None — entry_price
            #      collapses to 0 and every check below it short-circuits.
            #   2. The old guard used order.side ("buy"/"sell"); position_side is
            #      the unambiguous source of truth ("LONG"/"SHORT").
            #   3. The old guard only corrected when stop_loss_pct was provided;
            #      strategies that send absolute SL with no pct hint slipped through
            #      with a warning, shipping the wrong-side price to the exchange.
            position_side_for_check: str | None = None
            if order.position_side:
                _ps_raw = str(order.position_side).upper()
                if _ps_raw in ("LONG", "SHORT"):
                    position_side_for_check = _ps_raw
            if position_side_for_check is None:
                position_side_for_check = (
                    "SHORT" if (order.side or "").lower() == "sell" else "LONG"
                )

            reference_price = entry_price
            if reference_price <= 0 and self.exchange is not None:
                try:
                    reference_price = float(
                        await self.exchange._get_current_price(order.symbol)
                    )
                except Exception as ref_err:
                    self.logger.warning(
                        f"⚠️ Could not resolve reference price for "
                        f"{order.symbol} direction check: {ref_err}"
                    )
                    reference_price = 0.0

            if reference_price > 0:
                from tradeengine.risk.sl_tp_direction import (
                    correct_protective_price,
                )

                try:
                    if contracted_stop is not None:
                        sl_safety_floor_pct = contracted_stop["min_distance_pct"] / 100
                    else:
                        floor_in_force = stop_floor.floor(
                            order.symbol,
                            strategy_id=(order.strategy_metadata or {}).get(
                                "strategy_id"
                            ),
                        )
                        sl_safety_floor_pct = floor_in_force.fraction
                        self.logger.info(floor_in_force.log_line())
                except Exception:
                    sl_safety_floor_pct = 0.06

                if order.stop_loss and order.stop_loss > 0:
                    sl_corr = correct_protective_price(
                        kind="SL",
                        position_side=position_side_for_check,  # type: ignore[arg-type]
                        requested_price=float(order.stop_loss),
                        requested_pct=order.stop_loss_pct,
                        reference_price=reference_price,
                        min_distance_pct=sl_safety_floor_pct,
                    )
                    if sl_corr.was_corrected:
                        if contracted_stop is not None:
                            raise ValueError(
                                "stop contract requires direction correction"
                            )
                        self.logger.warning(
                            f"⚠️ SL DIRECTION FIX ({position_side_for_check}): "
                            f"{sl_corr.reason}"
                        )
                        order.stop_loss = sl_corr.price

                if order.take_profit and order.take_profit > 0:
                    tp_corr = correct_protective_price(
                        kind="TP",
                        position_side=position_side_for_check,  # type: ignore[arg-type]
                        requested_price=float(order.take_profit),
                        requested_pct=order.take_profit_pct,
                        reference_price=reference_price,
                        min_distance_pct=0.0,
                    )
                    if tp_corr.was_corrected:
                        self.logger.warning(
                            f"⚠️ TP DIRECTION FIX ({position_side_for_check}): "
                            f"{tp_corr.reason}"
                        )
                        order.take_profit = tp_corr.price

                # MARKET-SIDE STOP VALIDATION (#551): correct_protective_price
                # only guarantees the SL is on the correct side of ENTRY. Once
                # the market crosses entry (position underwater), that same stop
                # can sit on the WRONG side of the LIVE market → Binance -2021
                # "immediately trigger" → OCO cancels the surviving leg →
                # position left NAKED (XLMUSDT SHORT 2026-08-20). Re-anchor the
                # SL to the correct side of live market, or flatten if no stop
                # can be placed without immediate trigger.
                if order.stop_loss and order.stop_loss > 0:
                    from tradeengine.risk.sl_tp_direction import (
                        enforce_market_side_stop,
                    )

                    market_price = 0.0
                    try:
                        market_price = float(
                            await self.exchange._get_current_price(order.symbol)
                        )
                    except Exception as mkt_err:
                        self.logger.warning(
                            f"⚠️ #551: could not resolve live market for "
                            f"{order.symbol} market-side SL check: {mkt_err}"
                        )

                    if market_price > 0:
                        mkt_decision = enforce_market_side_stop(
                            position_side=position_side_for_check,  # type: ignore[arg-type]
                            stop_price=float(order.stop_loss),
                            market_price=market_price,
                            min_distance_pct=sl_safety_floor_pct,
                        )
                        if mkt_decision.should_flatten:
                            self.logger.error(
                                f"🛑 #551 FLATTEN ESCALATION ({position_side_for_check}): "
                                f"{mkt_decision.reason}. Flattening reduce-only "
                                f"MARKET instead of shipping a guaranteed -2021 SL."
                            )
                            try:
                                flat_qty = float(
                                    result.get("amount") or order.amount or 0.0
                                )
                            except (TypeError, ValueError):
                                flat_qty = float(order.amount or 0.0)
                            if flat_qty > 0:
                                await self.close_position_with_cleanup(
                                    position_id=order.position_id or "",
                                    symbol=order.symbol,
                                    position_side=order.position_side or "",
                                    quantity=flat_qty,
                                    reason="sl_unplaceable_market_crossed_551",
                                )
                            else:
                                self.logger.error(
                                    f"🛑 #551: cannot flatten {order.symbol} — "
                                    f"no resolvable quantity (result.amount="
                                    f"{result.get('amount')}, order.amount="
                                    f"{order.amount}). Position may be naked."
                                )
                            # Do NOT proceed to OCO placement with an
                            # unplaceable stop.
                            return
                        if mkt_decision.was_reanchored:
                            if contracted_stop is not None:
                                raise ValueError(
                                    "stop contract invalidated by market movement"
                                )
                            self.logger.warning(
                                f"⚠️ SL MARKET-SIDE RE-ANCHOR "
                                f"({position_side_for_check}): {mkt_decision.reason}"
                            )
                            order.stop_loss = mkt_decision.price
            else:
                self.logger.warning(
                    f"⚠️ Skipping SL/TP direction check for {order.symbol}: "
                    f"no reference price available (entry={entry_price}, "
                    f"market fetch failed). Risk orders may be wrong-side."
                )

            # Check if both SL and TP are specified for OCO behavior
            if (
                order.stop_loss
                and order.stop_loss > 0
                and order.take_profit
                and order.take_profit > 0
            ):
                # Use OCO logic for paired SL/TP orders
                self.logger.info(f"🔄 PLACING OCO ORDERS FOR {order.symbol}")

                # Get the filled quantity with robust extraction
                # Market orders may return amount=0 when status is NEW (not yet filled)
                filled_quantity = result.get("amount", None)

                # Convert to float if it's a string
                if filled_quantity is not None and isinstance(filled_quantity, str):
                    try:
                        filled_quantity = float(filled_quantity)
                    except (ValueError, TypeError):
                        filled_quantity = None

                # Use order.amount if result amount is 0, None, or invalid
                if filled_quantity is None or filled_quantity <= 0:
                    filled_quantity = order.amount
                    self.logger.info(
                        f"Using order.amount ({order.amount}) for OCO - "
                        f"result amount was {result.get('amount')}"
                    )
                else:
                    self.logger.info(f"Using filled amount {filled_quantity} for OCO")

                # Final safety check
                if filled_quantity <= 0:
                    self.logger.error(
                        f"Cannot place OCO orders: invalid quantity {filled_quantity} "
                        f"(order.amount={order.amount}, result.amount={result.get('amount')})"
                    )
                    return

                # NEW: Get strategy context for OCO attribution
                strategy_position_id = self.order_to_strategy_position.get(
                    order.order_id
                )

                # Ensure entry_price is a float for OCO math and logging
                # Fallback to order.target_price if fill_price is missing or zero
                entry_price_raw = result.get("fill_price")

                def is_zero(val: Any) -> bool:
                    if not val:
                        return True
                    try:
                        return float(val) == 0
                    except (ValueError, TypeError):
                        return True

                if is_zero(entry_price_raw):
                    entry_price_raw = result.get("price")
                if is_zero(entry_price_raw):
                    entry_price_raw = order.target_price

                try:
                    entry_price = (
                        float(entry_price_raw) if entry_price_raw is not None else 0.0
                    )
                except (ValueError, TypeError):
                    self.logger.warning(
                        f"⚠️ Could not cast entry_price '{entry_price_raw}' to float"
                    )
                    entry_price = 0.0

                self.logger.info(
                    f"🎯 Placing OCO with strategy context: "
                    f"strategy_position_id={strategy_position_id}, entry_price={entry_price}"
                )

                contract_kwargs: dict[str, Any] = (
                    {"stop_contract": contracted_stop} if contracted_stop else {}
                )
                if pending_entries_module.is_tracked(order):
                    contract_kwargs["entry_client_order_id"] = order.client_order_id
                oco_result = await self.oco_manager.place_oco_orders(
                    position_id=order.position_id or "",
                    symbol=order.symbol,
                    position_side=order.position_side or "",
                    quantity=filled_quantity,
                    stop_loss_price=order.stop_loss or 0.0,
                    take_profit_price=order.take_profit or 0.0,
                    strategy_position_id=strategy_position_id,  # NEW
                    entry_price=entry_price,  # NEW
                    **contract_kwargs,
                )

                if oco_result["status"] == "success":
                    self.logger.info(
                        f"✅ OCO ORDERS PLACED SUCCESSFULLY FOR {order.symbol}"
                    )

                    # Update position record with OCO order IDs
                    if order.position_id:
                        await self.position_manager.update_position_risk_orders(
                            order.position_id,
                            stop_loss_order_id=oco_result.get("sl_order_id"),
                            take_profit_order_id=oco_result.get("tp_order_id"),
                        )

                    # AC3 of #424 (2026-05-30 OCO incident): also propagate
                    # the real Binance algo-order IDs into the
                    # strategy_position record so stops-health verification
                    # has the right values to check against the exchange.
                    # set_strategy_position_orders validates the IDs via
                    # RiskOrderIds, rejecting price-shaped strings.
                    if strategy_position_id:
                        try:
                            await (
                                strategy_position_manager.set_strategy_position_orders(
                                    strategy_position_id=strategy_position_id,
                                    sl_order_id=oco_result.get("sl_order_id"),
                                    tp_order_id=oco_result.get("tp_order_id"),
                                    stop_loss_price=oco_result.get(
                                        "stop_loss_price", order.stop_loss
                                    ),
                                    take_profit_price=oco_result.get(
                                        "take_profit_price", order.take_profit
                                    ),
                                )
                            )
                        except Exception as exc:
                            # Swallow validation/persistence errors here so
                            # OCO-placement success is not undone by a
                            # downstream record-keeping failure — but log
                            # loudly so the bad-id case stays visible.
                            self.logger.error(
                                "set_strategy_position_orders failed for %s: %s",
                                strategy_position_id,
                                exc,
                            )
                elif (
                    oco_result.get("error") == "duplicate_oco"
                    or oco_result.get("status") == "skipped_exchange_pair_exists"
                ):
                    # Position already has an active OCO pair — expected when multiple
                    # strategies accumulate into the same exchange position.
                    # The existing OCO protects the full exchange position; placing
                    # additional individual SL/TP orders would consume algo order slots
                    # and push towards the Binance 10-order-per-symbol limit.
                    # #651: the #550 exchange-truth dedup ("skipped_exchange_pair_
                    # exists") is the same situation. It used to fall through to
                    # the individual-order fallback below, which with explicit-
                    # quantity legs would stack a second full-size pair on the
                    # side. The leg manager resizes the existing pair to the new
                    # side quantity instead (sync requested in the finally below).
                    strategy_label = strategy_position_id or order.order_id or "unknown"
                    self.logger.info(
                        f"✅ OCO CONSOLIDATED: {order.symbol} "
                        f"({oco_result.get('exchange_position_key')}) already has "
                        f"{oco_result.get('active_pairs', 1)} active OCO pair(s). "
                        f"order={strategy_label} added to position without "
                        f"separate risk orders — existing OCO provides coverage."
                    )
                elif oco_result.get("status") == "skipped_no_position_on_exchange":
                    # AC3 of #445: OCOManager pre-check found no position on the
                    # exchange (rare in normal flow — usually a stale-state /
                    # post-restart situation). Falling back to individual SL/TP
                    # orders here would produce the same -4509 GTE loop the gate
                    # is preventing. Skip the fallback; the protective-order
                    # request was for a phantom position.
                    self.logger.warning(
                        f"OCO placement skipped for {order.symbol}: Binance "
                        f"reports no open position — skipping individual SL/TP "
                        f"fallback (AC3 of #445, prevents -4509 churn)"
                    )
                elif oco_result.get("position_naked") or oco_result.get(
                    "requires_remediation"
                ):
                    # #504 (inverse of #482): partial OCO failure — one leg
                    # posted then was atomically cancelled, leaving the
                    # position fully naked. Blindly falling back to
                    # _place_individual_risk_orders here retries BOTH legs with
                    # the SAME uncorrected prices (the exact loop that produced
                    # the 2026-07-16 -2021 storm and ended every time with a
                    # naked position). Instead we STOP the same-price retry and
                    # hand off to the exchange-authoritative naked-position
                    # remediator, whose periodic loop iterates Binance
                    # positionRisk directly (independent of local state) and
                    # will re-arm with corrected pricing or flatten after the
                    # grace window. We do NOT mark the position closed — the
                    # position is open and unprotected, and stops-health must
                    # reflect that reality (AC3) rather than a false
                    # position_closed.
                    self.logger.error(
                        "🚨 NAKED POSITION (partial OCO failure) for "
                        f"{order.symbol} {oco_result.get('position_side')}: "
                        "skipping same-price individual-order retry; handing "
                        "off to naked-position remediator for re-arm/flatten "
                        f"(#504). oco_result={oco_result}"
                    )
                    # Intentionally do NOT record risk-order IDs (there are
                    # none) and do NOT mark the position closed. The position
                    # is open and unprotected; leaving it without SL/TP order
                    # IDs is what lets /positions/stops-health report it as
                    # naked (AC3) instead of a false position_closed. The
                    # exchange-authoritative remediator's periodic loop takes
                    # it from here.
                elif oco_result.get("protected_sl_only"):
                    self.logger.warning(
                        "OCO TP failed after retry for %s; retaining accepted SL "
                        "and skipping individual-order fallback. oco_result=%s",
                        order.symbol,
                        oco_result,
                    )
                else:
                    self.logger.error(
                        f"❌ OCO ORDERS FAILED FOR {order.symbol}: {oco_result} - falling back to individual orders"
                    )
                    # Fallback to individual order placement
                    try:
                        await self._place_individual_risk_orders(order, result)
                    except Exception as fallback_error:
                        fallback_error.oco_failure_context = oco_result
                        raise

            elif order.stop_loss and order.stop_loss > 0:
                # Only stop loss specified
                await self._place_stop_loss_order(order, result)
            elif order.take_profit and order.take_profit > 0:
                # Only take profit specified
                await self._place_take_profit_order(order, result)

        except Exception as e:
            self.logger.error(
                f"Failed to place risk management orders: {e}", exc_info=True
            )
            # Re-raise to trigger atomic rollback in caller
            raise
        finally:
            # #651: every fill that reaches here changed the side size (an
            # entry, a consolidating add, or a reduce-only close). Converge the
            # explicit-quantity legs to the new side quantity.
            self._request_leg_sync(order.symbol, order.position_side, "risk_management")

    async def _place_individual_risk_orders(
        self, order: TradeOrder, result: dict[str, Any]
    ) -> None:
        """Fallback method to place individual SL/TP orders (non-OCO)"""
        try:
            # Place stop loss order if specified
            # #915: the "f" ids differ from the OCO leg ids, so a leg the failed OCO attempt left behind (or
            # cancelled) cannot make the exchange refuse the fallback leg.
            if order.stop_loss and order.stop_loss > 0:
                await self._place_stop_loss_order(order, result, leg_name="fsl")

            # Place take profit order if specified
            if order.take_profit and order.take_profit > 0:
                await self._place_take_profit_order(order, result, leg_name="ftp")
        except Exception as e:
            self.logger.error(
                f"Failed to place individual risk orders: {e}", exc_info=True
            )
            raise

    async def _place_stop_loss_order(
        self, order: TradeOrder, result: dict[str, Any], leg_name: str = "sl"
    ) -> None:
        """Place stop loss order"""
        try:
            from contracts.order import OrderStatus, TradeOrder

            # Get the filled quantity with robust extraction
            filled_quantity = result.get("amount", None)

            # Convert to float if it's a string
            if filled_quantity is not None and isinstance(filled_quantity, str):
                try:
                    filled_quantity = float(filled_quantity)
                except (ValueError, TypeError):
                    filled_quantity = None

            # Use order.amount if result amount is 0, None, or invalid
            if filled_quantity is None or filled_quantity <= 0:
                filled_quantity = order.amount
                self.logger.info(
                    f"Using order.amount ({order.amount}) for SL - "
                    f"result amount was {result.get('amount')}"
                )

            # Safety check
            if filled_quantity <= 0:
                self.logger.error(
                    f"Cannot place stop loss: invalid quantity {filled_quantity}"
                )
                return

            # Validate and adjust stop loss price against PERCENT_PRICE filter if exchange is available
            adjusted_stop_loss = order.stop_loss
            if self.exchange and order.stop_loss:
                try:
                    (
                        is_adjusted,
                        adjusted_price,
                        adjustment_msg,
                    ) = await self.exchange.validate_and_adjust_price_for_percent_filter(
                        order.symbol,
                        order.stop_loss,
                        "STOP_LOSS",
                        **(
                            {
                                "min_safe_distance_pct": order_stop_contract(order)[
                                    "min_distance_pct"
                                ]
                            }
                            if order_stop_contract(order)
                            else {}
                        ),
                    )
                    if order_stop_contract(order) and (
                        adjusted_price is None
                        or not math.isclose(
                            adjusted_price, order.stop_loss, abs_tol=1e-10
                        )
                    ):
                        raise ValueError("stop contract cannot be placed unchanged")
                    # AC4 of #424: adjuster returns (False, None, reason) when
                    # the requested SL cannot satisfy both PERCENT_PRICE and
                    # the safety floor (e.g. SL would land within 6% of
                    # market). Emit a structured rejection and SKIP the SL
                    # placement so we don't ship a guaranteed-to-trigger stop.
                    if adjusted_price is None:
                        self.logger.error(
                            f"⛔ STOP LOSS REFUSED for {order.symbol}: {adjustment_msg}"
                        )
                        order.mark_rejected(
                            source="validation",
                            reason="sl_unreachable_within_filter",
                        )
                        await self._emit_execution_event_from_order(
                            order,
                            {"status": "rejected", "error": adjustment_msg},
                            event_type="rejected",
                            reason="sl_unreachable_within_filter",
                        )
                        return {
                            "status": "rejected",
                            "reason": "sl_unreachable_within_filter",
                            "rejection_source": "validation",
                            "error": adjustment_msg,
                        }
                    if is_adjusted:
                        self.logger.warning(
                            f"🔧 STOP LOSS PRICE ADJUSTED: {adjustment_msg}"
                        )
                        adjusted_stop_loss = adjusted_price
                except Exception as validation_error:
                    # Log validation error but continue (fail open)
                    risk_checks_total.labels(
                        check_type="sl_price_validation",
                        result="bypassed",
                        exchange=order.exchange,
                    ).inc()
                    self.logger.warning(
                        f"Failed to validate stop loss price for {order.symbol}: {validation_error}. "
                        f"Proceeding with original price."
                    )

            # Create stop loss order
            stop_loss_order = TradeOrder(
                order_id=f"sl_{order.order_id}_{datetime.now(UTC).timestamp()}",
                symbol=order.symbol,
                side=(
                    "sell" if order.side == "buy" else "buy"
                ),  # Opposite side to close position
                type="stop",  # Stop market order
                amount=filled_quantity,
                stop_loss=adjusted_stop_loss,
                take_profit=None,  # Not applicable for stop loss order
                target_price=None,  # Market order when triggered
                position_id=order.position_id,
                position_side=order.position_side,
                exchange=order.exchange,
                strategy_metadata=order.strategy_metadata,
                reduce_only=True,  # This is a position-closing order
                status=OrderStatus.PENDING,
                created_at=datetime.now(UTC),
                updated_at=datetime.now(UTC),
                # Optional fields with defaults
                conditional_price=None,
                conditional_direction=None,
                conditional_timeout=None,
                iceberg_quantity=None,
                # #915: collision-safe leg id, found again by recovery (pending_entries.leg_client_id)
                client_order_id=pending_entries_module.leg_client_id(
                    order.client_order_id, leg_name
                )
                if pending_entries_module.is_tracked(order)
                else None,
                filled_amount=0.0,
                average_price=None,
                simulate=False,
                time_in_force="GTC",
                position_size_pct=None,
            )

            self.logger.info(
                f"📉 PLACING STOP LOSS: {order.symbol} {stop_loss_order.side} "
                f"{stop_loss_order.amount} @ {adjusted_stop_loss}"
            )

            # Execute stop loss order with retry and fallback logic
            if self.exchange:
                sl_result = await self._place_stop_loss_with_fallback(
                    stop_loss_order, order
                )
            else:
                sl_result = {"status": "error", "error": "No exchange configured"}

            # Check if order was successfully placed (NEW status for SL/TP orders)
            # SL/TP orders return "NEW" status when placed, not "filled"
            if sl_result.get("status") in [
                "filled",
                "partially_filled",
                "pending",
                "NEW",
            ]:
                self.logger.info(
                    f"✅ STOP LOSS PLACED: {order.symbol} | "
                    f"Order ID: {sl_result.get('order_id', 'N/A')} | "
                    f"Stop Price: {sl_result.get('stop_price', order.stop_loss)} | "
                    f"Status: {sl_result.get('status')}"
                )

                # Track the stop loss order
                await self.order_manager.track_order(stop_loss_order, sl_result)

                # Update position record with stop loss order ID
                if order.position_id:
                    await self.position_manager.update_position_risk_orders(
                        order.position_id, stop_loss_order_id=sl_result.get("order_id")
                    )
            else:
                error_msg = f"STOP LOSS FAILED AFTER ALL RETRIES: {order.symbol} | Status: {sl_result.get('status', 'N/A')} | Error: {sl_result.get('error', 'Unknown error')}"
                self.logger.error(f"❌ {error_msg}")
                raise Exception(error_msg)

        except Exception as e:
            self.logger.error(f"Failed to place stop loss order: {e}", exc_info=True)
            raise

    async def _place_take_profit_order(
        self, order: TradeOrder, result: dict[str, Any], leg_name: str = "tp"
    ) -> None:
        """Place take profit order"""
        try:
            from contracts.order import OrderStatus, TradeOrder

            # Get the filled quantity with robust extraction
            filled_quantity = result.get("amount", None)

            # Convert to float if it's a string
            if filled_quantity is not None and isinstance(filled_quantity, str):
                try:
                    filled_quantity = float(filled_quantity)
                except (ValueError, TypeError):
                    filled_quantity = None

            # Use order.amount if result amount is 0, None, or invalid
            if filled_quantity is None or filled_quantity <= 0:
                filled_quantity = order.amount
                self.logger.info(
                    f"Using order.amount ({order.amount}) for TP - "
                    f"result amount was {result.get('amount')}"
                )

            # Safety check
            if filled_quantity <= 0:
                self.logger.error(
                    f"Cannot place take profit: invalid quantity {filled_quantity}"
                )
                return

            # Validate and adjust take profit price against PERCENT_PRICE filter if exchange is available
            adjusted_take_profit = order.take_profit
            if self.exchange and order.take_profit:
                try:
                    (
                        is_adjusted,
                        adjusted_price,
                        adjustment_msg,
                    ) = await self.exchange.validate_and_adjust_price_for_percent_filter(
                        order.symbol, order.take_profit, "TAKE_PROFIT"
                    )
                    # AC4 of #424: the safety-floor refusal path also returns
                    # (False, None, reason). TPs don't trigger the safety
                    # floor by default (the floor is STOP-shaped only), but
                    # the new return shape requires handling None here too;
                    # skip TP placement in that case rather than crash.
                    if adjusted_price is None:
                        self.logger.error(
                            f"⛔ TAKE PROFIT REFUSED for {order.symbol}: {adjustment_msg}"
                        )
                        adjusted_take_profit = None
                    elif is_adjusted:
                        self.logger.warning(
                            f"🔧 TAKE PROFIT PRICE ADJUSTED: {adjustment_msg}"
                        )
                        adjusted_take_profit = adjusted_price
                except Exception as validation_error:
                    # Log validation error but continue (fail open)
                    risk_checks_total.labels(
                        check_type="tp_price_validation",
                        result="bypassed",
                        exchange=order.exchange,
                    ).inc()
                    self.logger.warning(
                        f"Failed to validate take profit price for {order.symbol}: {validation_error}. "
                        f"Proceeding with original price."
                    )

            # Create take profit order
            take_profit_order = TradeOrder(
                order_id=f"tp_{order.order_id}_{datetime.now(UTC).timestamp()}",
                symbol=order.symbol,
                side=(
                    "sell" if order.side == "buy" else "buy"
                ),  # Opposite side to close position
                type="take_profit",  # Take profit market order
                amount=filled_quantity,
                take_profit=adjusted_take_profit,
                target_price=None,  # Market order when triggered
                position_id=order.position_id,
                position_side=order.position_side,
                exchange=order.exchange,
                strategy_metadata=order.strategy_metadata,
                reduce_only=True,  # This is a position-closing order
                status=OrderStatus.PENDING,
                created_at=datetime.now(UTC),
                updated_at=datetime.now(UTC),
                # Optional fields with defaults
                stop_loss=None,
                conditional_price=None,
                conditional_direction=None,
                conditional_timeout=None,
                iceberg_quantity=None,
                # #915: collision-safe leg id, found again by recovery (pending_entries.leg_client_id)
                client_order_id=pending_entries_module.leg_client_id(
                    order.client_order_id, leg_name
                )
                if pending_entries_module.is_tracked(order)
                else None,
                filled_amount=0.0,
                average_price=None,
                simulate=False,
                time_in_force="GTC",
                position_size_pct=None,
            )

            self.logger.info(
                f"📈 PLACING TAKE PROFIT: {order.symbol} {take_profit_order.side} "
                f"{take_profit_order.amount} @ {adjusted_take_profit}"
            )

            # Execute take profit order — with -2021 fallback strategy per #372.
            # Symmetric to _place_stop_loss_with_fallback: if the market has
            # already crossed the original TP, retry with the TP moved 1% then
            # 2% closer to entry before giving up.
            if self.exchange:
                tp_result = await self._place_take_profit_with_fallback(
                    take_profit_order, order
                )
            else:
                tp_result = {"status": "error", "error": "No exchange configured"}

            # Check if order was successfully placed (NEW status for SL/TP orders)
            # SL/TP orders return "NEW" status when placed, not "filled"
            if tp_result.get("status") in [
                "filled",
                "partially_filled",
                "pending",
                "NEW",
            ]:
                # If the fallback adjusted the TP, surface the resolved price
                # so the log line matches the real on-exchange order rather
                # than the original (potentially stale) value.
                resolved_tp = tp_result.get("take_profit_price", order.take_profit)
                self.logger.info(
                    f"✅ TAKE PROFIT PLACED: {order.symbol} | "
                    f"Order ID: {tp_result.get('order_id', 'N/A')} | "
                    f"Take Profit Price: {resolved_tp} | "
                    f"Status: {tp_result.get('status')}"
                )

                # Track the take profit order
                await self.order_manager.track_order(take_profit_order, tp_result)

                # Update position record with take profit order ID
                if order.position_id:
                    await self.position_manager.update_position_risk_orders(
                        order.position_id,
                        take_profit_order_id=tp_result.get("order_id"),
                    )
            else:
                error_msg = f"TAKE PROFIT FAILED: {order.symbol} | Status: {tp_result.get('status', 'N/A')} | Error: {tp_result.get('error', 'Unknown error')}"
                self.logger.error(f"❌ {error_msg}")
                raise Exception(error_msg)

        except Exception as e:
            self.logger.error(f"Failed to place take profit order: {e}", exc_info=True)
            raise

    async def _fetch_binance_position_qty(
        self, symbol: str, position_side: str | None
    ) -> float:
        """Return |positionAmt| for (symbol, position_side) from Binance.

        Best-effort: returns 0.0 when the exchange has no get_position_info,
        the call raises, or the position is absent. Never raises into the
        caller — this is invoked from the rollback fallback where the
        observable contract is "give me a number; zero means skip".
        """
        if self.exchange is None or not hasattr(self.exchange, "get_position_info"):
            return 0.0
        try:
            raw = await self.exchange.get_position_info()
        except Exception:
            self.logger.warning(
                "get_position_info() failed during atomic-rollback fallback",
                exc_info=True,
            )
            return 0.0
        if not raw:
            return 0.0
        target_side = (position_side or "").upper()
        try:
            for pos in raw:
                if pos.get("symbol") != symbol:
                    continue
                side = str(pos.get("positionSide", "BOTH")).upper()
                try:
                    raw_amt = float(pos.get("positionAmt", 0))
                except (TypeError, ValueError):
                    continue
                # ONE-WAY mode returns positionSide="BOTH"; derive the effective
                # side from the sign of positionAmt (matches position_reconciler's
                # _normalise_side). A LONG rollback against a BOTH row with
                # negative positionAmt would otherwise send a sell reduceOnly on
                # the wrong direction.
                if side == "BOTH":
                    if raw_amt == 0:
                        continue
                    effective_side = "LONG" if raw_amt > 0 else "SHORT"
                    if target_side and effective_side != target_side:
                        continue
                elif side in ("LONG", "SHORT"):
                    if target_side and side != target_side:
                        continue
                qty = abs(raw_amt)
                if qty > 0:
                    return qty
        except TypeError:
            # #586 hardening: honor this method's "never raises" contract even
            # when ``raw`` is a truthy-but-non-iterable value (e.g. a
            # misconfigured mock, or an unexpected exchange response shape).
            self.logger.warning(
                "get_position_info() returned a non-iterable payload for %s",
                symbol,
            )
            return 0.0
        return 0.0

    async def _exchange_position_presence(
        self, symbol: str, position_side: str
    ) -> bool | None:
        """Best-effort answer to "does the exchange hold this position?".

        Returns ``True`` when a matching ``(symbol, position_side)`` position
        exists, ``False`` when the authoritative ExchangeTruthStore is ready
        and confidently reports its absence, and ``None`` when the answer is
        unknown (store not ready / not wired) — in which case callers must NOT
        block, to avoid skipping a legitimate close (#481 AC3).

        Only the truth store yields a definitive ``False``: the REST helper
        ``_fetch_binance_position_qty`` returns ``0.0`` for both "absent" and
        "lookup failed", so a REST zero is treated as unknown here rather than
        risk suppressing a real close on a transient API error.
        """
        store = getattr(getattr(self, "user_data_consumer", None), "store", None)
        if store is not None and getattr(store, "is_ready", False):
            positions = store.get_positions()
            return _has_matching_exchange_position(
                {"symbol": symbol, "side": position_side}, positions
            )
        return None

    async def _reconcile_close_residual(
        self, symbol: str, position_side: str, reason: str
    ) -> list[dict[str, Any]]:
        """Close exchange residuals that have no strategy-side position."""
        if self.exchange is None or not hasattr(self.exchange, "get_position_info"):
            return []
        try:
            raw_positions = await self.exchange.get_position_info()
        except Exception:
            self.logger.warning(
                "Close residual reconciliation lookup failed for %s",
                symbol,
                exc_info=True,
            )
            return []
        if not isinstance(raw_positions, list):
            return []

        local_positions = getattr(self.position_manager, "positions", {})
        if not isinstance(local_positions, dict):
            local_positions = {}
        residuals: list[dict[str, Any]] = []
        for raw in raw_positions:
            if not isinstance(raw, dict):
                continue
            if raw.get("symbol") != symbol:
                continue
            side = str(raw.get("positionSide", "BOTH")).upper()
            if side not in ("LONG", "SHORT"):
                continue
            try:
                quantity = abs(float(raw.get("positionAmt", 0) or 0))
            except (TypeError, ValueError):
                continue
            if quantity <= 1e-9:
                continue
            local = local_positions.get((symbol, side), {})
            if not isinstance(local, dict):
                local = {}
            try:
                local_quantity = abs(
                    float(local.get("quantity", local.get("amount", 0)) or 0)
                )
            except (TypeError, ValueError, AttributeError):
                local_quantity = 0.0
            if local_quantity > 1e-9:
                continue
            residual = {"symbol": symbol, "side": side, "quantity": quantity}
            residuals.append(residual)

        set_residual_positions_count(len(residuals))
        for residual in residuals:
            side = str(residual["side"])
            quantity = float(residual["quantity"])
            self.logger.critical(
                "RESIDUAL_DETECTED symbol=%s side=%s quantity=%s reason=%s",
                symbol,
                side,
                quantity,
                reason,
            )
            residual_order = TradeOrder(
                symbol=symbol,
                side="sell" if side == "LONG" else "buy",
                type=OrderType.MARKET,
                amount=quantity,
                target_price=None,
                stop_loss=None,
                take_profit=None,
                conditional_price=None,
                conditional_direction=None,
                conditional_timeout=None,
                iceberg_quantity=None,
                client_order_id=None,
                order_id=f"residual_close_{symbol}_{side}_{int(time.time())}",
                status=OrderStatus.PENDING,
                filled_amount=0.0,
                average_price=None,
                position_id=None,
                position_side=side,
                exchange="binance",
                reduce_only=True,
                time_in_force=TimeInForce.GTC,
                position_size_pct=None,
                simulate=False,
                updated_at=None,
            )
            try:
                result = await self.exchange.execute(residual_order)
                await alert_publisher.publish(
                    alert_name="residual_position_detected",
                    severity="critical",
                    payload={
                        "symbol": symbol,
                        "side": side,
                        "quantity": quantity,
                        "remediation_status": result.get("status", "unknown"),
                    },
                )
            except Exception:
                self.logger.error(
                    "Residual close failed for %s %s quantity=%s",
                    symbol,
                    side,
                    quantity,
                    exc_info=True,
                )
        return residuals

    async def close_position_with_cleanup(
        self,
        position_id: str,
        symbol: str,
        position_side: str,
        quantity: float,
        reason: str = "manual",
        cio_audited: bool = False,
        keep_side_protection: bool = False,
        client_order_id: str | None = None,
    ) -> dict[str, Any]:
        """
        Close a position and clean up all associated SL/TP orders (OCO cleanup)

        ``keep_side_protection`` (petrosa-tradeengine#1001): closing ONE of several positions on a side must not
        cancel the side's protective legs, which also cover the other positions. The legs are kept and the leg
        sync below (#651) resizes them to the side quantity left, as for a scale-out.

        Args:
            position_id: Unique identifier for the position
            symbol: Trading symbol (e.g., BTCUSDT)
            position_side: LONG or SHORT
            quantity: Position size to close
            reason: Reason for closing (manual, sl_triggered, tp_triggered, etc.)

        Returns:
            Dict with closing result and cleanup status
        """
        try:
            self.logger.info("🔄 CLOSING POSITION WITH OCO CLEANUP")
            self.logger.info(f"Position ID: {position_id}")
            self.logger.info(f"Symbol: {symbol}")
            self.logger.info(f"Position Side: {position_side}")
            self.logger.info(f"Quantity: {quantity}")
            self.logger.info(f"Reason: {reason}")

            # Step 1: Cancel associated OCO orders first
            oco_cancelled = False
            exchange_position_key = f"{symbol}_{position_side}"
            if keep_side_protection:
                self.logger.info(
                    "Keeping the %s protective legs: they also cover other positions; "
                    "the leg sync resizes them after the close",
                    exchange_position_key,
                )
            elif exchange_position_key in self.oco_manager.active_oco_pairs:
                self.logger.info(
                    f"🔄 CANCELLING OCO ORDERS FOR POSITION {exchange_position_key}"
                )
                oco_cancelled = await self.oco_manager.cancel_oco_pair(
                    position_id="", symbol=symbol, position_side=position_side
                )
                if oco_cancelled:
                    self.logger.info("✅ OCO ORDERS CANCELLED SUCCESSFULLY")
                else:
                    self.logger.warning("⚠️  FAILED TO CANCEL OCO ORDERS")

            # Step 1b (#481 AC3): do not emit a close order for a position the
            # exchange no longer holds. The 2026-06-18 thrash loop fired
            # reduceOnly closes against ghost strategy positions with no
            # exchange counterpart. Stale OCO legs are still cancelled above
            # (harmless cleanup); only the wasteful MARKET close is suppressed.
            if os.getenv("TE_CLOSE_GUARD_ENABLED", "1") == "1":
                presence = await self._exchange_position_presence(symbol, position_side)
                if presence is False:
                    self.logger.warning(
                        "⛔ CLOSE BLOCKED (#481 AC3): exchange reports no open "
                        "%s position for %s — refusing to emit reduceOnly close "
                        "(reason=%s). Ghost strategy row will be evicted by the "
                        "#480 reconciler.",
                        position_side,
                        symbol,
                        reason,
                    )
                    strategy_close_blocked_no_exchange_position_total.labels(
                        symbol=symbol, side=position_side
                    ).inc()
                    # #651: the side is flat — clear any legs left on it.
                    self._request_leg_sync(symbol, position_side, f"close:{reason}")
                    return {
                        "position_closed": False,
                        "oco_cancelled": oco_cancelled,
                        "close_result": None,
                        "status": "skipped_no_exchange_position",
                    }

            # Step 1c (#481 AC5): fail-safe thrash circuit-breaker. Block a
            # close when un-audited closes on this symbol have exceeded the
            # per-window cap (default 2 in 10 min). Audited closes (a close
            # tied to a CIO decision) never trip or get blocked by the breaker.
            if not cio_audited and self.thrash_breaker.should_block(symbol):
                self.logger.error(
                    "🛑 THRASH CIRCUIT OPEN (#481 AC5): %s exceeded %d un-audited "
                    "close(s) within %d min — blocking further churn "
                    "(reason=%s).",
                    symbol,
                    self.thrash_breaker.max_cycles,
                    self.thrash_breaker.window_minutes,
                    reason,
                )
                dispatcher_thrash_circuit_open_total.labels(symbol=symbol).inc()
                return {
                    "position_closed": False,
                    "oco_cancelled": oco_cancelled,
                    "close_result": None,
                    "status": "skipped_thrash_circuit_open",
                }
            # Record the allowed close so it counts toward the window.
            self.thrash_breaker.record_close(symbol, cio_audited=cio_audited)

            # Step 1d (#586): clamp the requested closing quantity to the live
            # Binance positionAmt before emission. In hedge mode Binance drops
            # ``reduceOnly`` from the wire request whenever ``positionSide``
            # is set (the API rejects the combination — see #547/#586
            # investigation), so side+positionSide only fixes *direction* —
            # the exchange applies NO server-side cap on the closing
            # quantity. A stale or duplicate ``quantity`` (e.g. two
            # independent close triggers racing on the same position, or a
            # delayed close firing after the position was already partially
            # reduced elsewhere) would otherwise overshoot the live position
            # and flip its sign — the exact un-armable "malformed position"
            # terminal state #547 documents. Gated by the same
            # TE_CLOSE_GUARD_ENABLED flag as the presence check above (an
            # operator disabling the close-guard disables both together).
            #
            # A confident live quantity is required to act: the
            # ExchangeTruthStore (when ready) is authoritative and a
            # confident 0 there means "skip, truly flat". The REST fallback
            # (`_fetch_binance_position_qty`) is ambiguous at 0 by its own
            # documented contract (absent-vs-lookup-failed) so a REST 0 is
            # treated as UNKNOWN here — same "unknown must not block a
            # legitimate close" rule `_exchange_position_presence` already
            # applies (#481 AC3). Only a confident reading ever clamps or
            # skips; on unknown, the pre-clamp `quantity` is used unchanged.
            if os.getenv("TE_CLOSE_GUARD_ENABLED", "1") == "1":
                live_qty: float | None = None
                store = getattr(
                    getattr(self, "user_data_consumer", None), "store", None
                )
                if store is not None and getattr(store, "is_ready", False):
                    snap = store.get_positions().get((symbol, position_side))
                    live_qty = abs(snap.quantity) if snap is not None else 0.0
                else:
                    rest_qty = await self._fetch_binance_position_qty(
                        symbol, position_side
                    )
                    live_qty = rest_qty if rest_qty > 0 else None

                if live_qty is not None:
                    if live_qty <= 0:
                        self.logger.warning(
                            "⛔ CLOSE SKIPPED (#586): live Binance %s position "
                            "for %s is confidently flat — refusing to emit a "
                            "close that would overshoot into a sign-inverted "
                            "position (requested qty=%s, reason=%s).",
                            position_side,
                            symbol,
                            quantity,
                            reason,
                        )
                        close_qty_clamped_total.labels(
                            symbol=symbol,
                            side=position_side,
                            outcome="skipped_flat",
                        ).inc()
                        # #651: the side is flat — clear any legs left on it.
                        self._request_leg_sync(symbol, position_side, f"close:{reason}")
                        return {
                            "position_closed": False,
                            "oco_cancelled": oco_cancelled,
                            "close_result": None,
                            "status": "skipped_flat_position",
                        }
                    if quantity > live_qty:
                        self.logger.warning(
                            "⚠️ CLOSE QTY CLAMPED (#586): requested %s > live "
                            "Binance %s %s positionAmt %s — clamping to live "
                            "qty to prevent sign-inversion overshoot "
                            "(reason=%s).",
                            quantity,
                            symbol,
                            position_side,
                            live_qty,
                            reason,
                        )
                        close_qty_clamped_total.labels(
                            symbol=symbol, side=position_side, outcome="clamped"
                        ).inc()
                        quantity = live_qty

            # Step 2: Close the position
            position_closed = False
            try:
                # Determine order side for closing (opposite of position)
                close_side = "sell" if position_side == "LONG" else "buy"

                # Create closing order
                close_order = TradeOrder(
                    symbol=symbol,
                    side=close_side,
                    type=OrderType.MARKET,
                    amount=quantity,
                    target_price=None,
                    stop_loss=None,
                    take_profit=None,
                    conditional_price=None,
                    conditional_direction=None,
                    conditional_timeout=None,
                    iceberg_quantity=None,
                    # A stable id (petrosa-tradeengine#1001) lets a retry find the first order instead of
                    # sending a second one.
                    client_order_id=client_order_id,
                    order_id=f"close_{position_id}_{int(time.time())}",
                    status=OrderStatus.PENDING,
                    filled_amount=0.0,
                    average_price=None,
                    position_id=None,
                    position_side=position_side,
                    exchange="binance",
                    reduce_only=True,  # This is a position-closing order
                    time_in_force=TimeInForce.GTC,
                    position_size_pct=None,
                    simulate=False,
                    updated_at=None,
                )

                self.logger.info(
                    f"📤 CLOSING POSITION: {symbol} {close_side} {quantity}"
                )

                # Execute closing order
                if self.exchange:
                    close_result = await self.exchange.execute(close_order)
                else:
                    raise ValueError("Exchange not configured")

                if close_result.get("status") in ["NEW", "FILLED", "PARTIALLY_FILLED"]:
                    position_closed = True
                    self.logger.info("✅ POSITION CLOSED SUCCESSFULLY")
                    self.logger.info(f"  Order ID: {close_result.get('order_id')}")
                    self.logger.info(f"  Status: {close_result.get('status')}")
                else:
                    self.logger.error(f"❌ FAILED TO CLOSE POSITION: {close_result}")

            except Exception as e:
                self.logger.error(f"❌ ERROR CLOSING POSITION: {e}")

            # #651: the close shrank or flattened the side — resize or cancel
            # its explicit-quantity legs (the follow-up passes absorb
            # positionRisk lag after the MARKET fill).
            self._request_leg_sync(symbol, position_side, f"close:{reason}")

            if position_closed:
                await self._reconcile_close_residual(symbol, position_side, reason)

            # Step 3: Persist the actual exchange fill. Do not mark a row
            # closed from the requested quantity or a zero placeholder price.
            if position_closed and position_id:
                try:
                    fill_price = close_result.get("fill_price")
                    if fill_price is None:
                        fill_price = close_result.get("average_price")
                    if fill_price is None:
                        fill_price = close_result.get("price")
                    filled_qty = close_result.get("amount")
                    if filled_qty is None:
                        filled_qty = close_result.get("filled_amount", quantity)
                    # #1025: ``execute`` sums ``fees`` over ``fills``: the exit fee only if they cover the fill.
                    fee_known = not fills_fee_problem(
                        close_result.get("fills"), close_result.get("executed_qty")
                    )
                    await self.position_manager.record_position_close(
                        position_id=position_id,
                        exit_price=float(fill_price)
                        if fill_price is not None
                        else None,
                        exit_qty=float(filled_qty or quantity),
                        exit_order_id=str(close_result.get("order_id", "")) or None,
                        exit_time=close_result.get("timestamp") or datetime.now(UTC),
                        close_reason=reason,
                        commission=close_result.get("fees") if fee_known else None,
                        trade_id=str(close_result.get("trade_id", "")) or None,
                        fee_asset=close_result.get("fee_asset") if fee_known else None,
                        closed_by_strategy_id=close_result.get("strategy_id"),
                    )
                    self.logger.info("✅ POSITION RECORD UPDATED")
                except Exception as e:
                    self.logger.error(f"❌ ERROR UPDATING POSITION RECORD: {e}")

            return {
                "position_closed": position_closed,
                "oco_cancelled": oco_cancelled,
                "close_result": close_result if position_closed else None,
                "status": "success" if position_closed else "failed",
            }

        except Exception as e:
            self.logger.error(
                f"❌ ERROR IN POSITION CLOSE WITH CLEANUP: {e}", exc_info=True
            )
            return {
                "position_closed": False,
                "oco_cancelled": False,
                "close_result": None,
                "status": "error",
                "error": str(e),
            }

    async def handle_cio_position_lifecycle_action(
        self,
        action: str,
        strategy_id: str,
        decision_payload: dict[str, Any],
    ) -> dict[str, Any]:
        """Handle a CIO in-position governance command (petrosa_k8s#1130).

        Consumer side of the ``cio.position.<action>.<strategy_id>`` NATS
        subject family (petrosa-cio router.py `_POSITION_ACTIONS`). The
        subject carries ``strategy_id`` — the published ``DecisionResult``
        JSON payload has no ``strategy_id``/``position_id`` field of its own
        (see cio/models/decision.py), so ``strategy_id`` MUST come from the
        subject, never from the payload.

        Idempotent: if no open strategy position exists for ``strategy_id``
        (already closed by an OCO trigger, a prior duplicate delivery, or a
        race with a concurrent manual close), this is a no-op per action —
        matches the "race condition" acceptance criterion.

        Args:
            action: one of "exit_now", "scale_out", "modify_stops"
                (``ActionType`` values from petrosa-cio, lower-cased).
            strategy_id: extracted from the NATS subject.
            decision_payload: best-effort ``json.loads`` of the message body
                (the serialized ``DecisionResult``). Never required to be
                present/complete — every field access is defensive.

        Returns:
            Summary dict with one entry per affected strategy position id.
        """
        results: dict[str, Any] = {"action": action, "strategy_id": strategy_id}
        open_rows = [
            p
            for p in strategy_position_manager.get_strategy_positions_by_strategy(
                strategy_id
            )
            # #1008: a partly closed row still has a remainder to close
            if p.get("status") in ("open", "partially_closed")
        ]
        positions = open_rows
        # petrosa-tradeengine#1001: an exit_now that names a position closes only that one. Without an id every
        # open position of the strategy is closed, as before. The id is the position id, the strategy position id
        # or the client order id CIO registered.
        target = decision_payload.get("position_id") if action == "exit_now" else None
        if isinstance(target, str) and target.strip():
            target = target.strip()
            results["position_id"] = target

            def _named(rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
                return [
                    p
                    for p in rows
                    if target
                    in (
                        p.get("position_id"),
                        p.get("strategy_position_id"),
                        p.get("client_order_id"),
                    )
                ]

            positions = _named(open_rows)
            if not positions and await pending_entries_module.fill_client_order_ids(
                open_rows
            ):
                # #1010: rows reloaded before the id was kept; matched without waiting for a restart
                positions = _named(open_rows)
            if not positions:
                self.logger.warning(
                    "cio_position_action.unknown_position_id action=%s strategy_id=%s "
                    "position_id=%s (no open position with this id — no-op)",
                    action,
                    strategy_id,
                    target,
                )
                results["positions_affected"] = 0
                return results
        if not positions:
            self.logger.info(
                "cio_position_action.no_open_position action=%s strategy_id=%s "
                "(already closed or race with concurrent close — no-op)",
                action,
                strategy_id,
            )
            results["positions_affected"] = 0
            return results

        affected: list[dict[str, Any]] = []
        for pos in positions:
            strategy_position_id = pos["strategy_position_id"]
            try:
                if action == "exit_now":
                    affected.append(
                        await self._cio_exit_once(
                            strategy_id,
                            pos,
                            decision_payload,
                            named="position_id" in results,
                        )
                    )
                elif action == "scale_out":
                    affected.append(
                        await self._cio_scale_out(strategy_id, pos, decision_payload)
                    )
                elif action == "modify_stops":
                    affected.append(
                        await self._cio_modify_stops(strategy_id, pos, decision_payload)
                    )
                else:
                    self.logger.warning(
                        "cio_position_action.unknown_action action=%s strategy_id=%s "
                        "strategy_position_id=%s — ignoring",
                        action,
                        strategy_id,
                        strategy_position_id,
                    )
            except Exception as e:
                self.logger.error(
                    "cio_position_action.failed action=%s strategy_id=%s "
                    "strategy_position_id=%s error=%s",
                    action,
                    strategy_id,
                    strategy_position_id,
                    e,
                    exc_info=True,
                )
                affected.append(
                    {"strategy_position_id": strategy_position_id, "status": "error"}
                )

        results["positions_affected"] = len(affected)
        results["details"] = affected
        return results

    async def _cio_exit_once(
        self,
        strategy_id: str,
        pos: dict[str, Any],
        decision_payload: dict[str, Any],
        *,
        named: bool,
    ) -> dict[str, Any]:
        """EXIT_NOW for one strategy position, on the exchange at most once (petrosa-tradeengine#1001).

        - The close order carries a stable client order id derived from the strategy position id
          (:func:`cio_exit_client_order_id`). Before any order is sent the exchange is asked for that id: an order
          already there (sent before a timeout, a restart or a lost reply) is used, and no second order is sent.
          A lookup that fails sends nothing.
        - Every exit_now, named or close-all, claims the position first, so a concurrent exit is a no-op. The
          claim is kept once a close is known; an unknown outcome keeps it for ``_CIO_EXIT_UNKNOWN_HOLD_SECONDS``
          (the next attempt then asks the exchange again); a cancellation or an error frees it (try/finally).
        - A NAMED exit keeps the side's protective legs and books the filled quantity before the event publish.
        """
        strategy_position_id = pos["strategy_position_id"]
        claims: dict[str, Any] = self.__dict__.setdefault("_cio_exit_claimed", {})
        state = claims.get(strategy_position_id)
        held_until = state if isinstance(state, float) else None
        if (
            pos.get("status") not in ("open", "partially_closed")
            or state in ("closing", "closed")
            or (held_until is not None and time.monotonic() < held_until)
        ):
            self.logger.info(
                "cio_position_action.exit_already_requested strategy_id=%s "
                "strategy_position_id=%s state=%s (no-op)",
                strategy_id,
                strategy_position_id,
                state,
            )
            return {
                "strategy_position_id": strategy_position_id,
                "status": "already_requested",
            }
        if _remaining_quantity(pos) <= 0:
            # #1008: nothing left to close (or a quantity field that does not parse): never send the entry quantity
            self.logger.warning(
                "cio_exit_now.no_remainder strategy_position_id=%s entry_quantity=%r exit_quantity=%r (no order)",
                strategy_position_id,
                pos.get("entry_quantity"),
                pos.get("exit_quantity"),
            )
            return {
                "strategy_position_id": strategy_position_id,
                "status": "skipped_no_remainder",
                "position_closed": False,
            }
        claims[strategy_position_id] = "closing"
        booked_qty = _positive_number(pos.get("exit_quantity")) or 0.0
        cid = cio_exit_client_order_id(strategy_position_id, booked_qty)
        try:
            known, found = await self._find_cio_exit_order(pos, cid)
            if not known:
                claims[strategy_position_id] = (
                    time.monotonic() + _CIO_EXIT_UNKNOWN_HOLD_SECONDS
                )
                return {
                    "strategy_position_id": strategy_position_id,
                    "status": "order_lookup_failed",
                    "position_closed": False,
                }
            if found is not None and _exit_order_happened(found):
                # An earlier attempt already closed it: book it, send nothing.
                self.logger.warning(
                    "cio_exit_now.order_already_on_exchange strategy_position_id=%s "
                    "client_order_id=%s status=%s (no new order)",
                    strategy_position_id,
                    cid,
                    found.get("status"),
                )
                # Book (both modes), then tell CIO; the event goes out only once the row is booked.
                booked = await self._book_cio_exit(pos, found)
                if booked:
                    claims[strategy_position_id] = "closed"
                    await self._publish_cio_exit_filled(strategy_id, pos, found)
                else:
                    claims[strategy_position_id] = (
                        time.monotonic() + _CIO_EXIT_UNKNOWN_HOLD_SECONDS
                    )
                self._after_cio_exit(claims, pos)
                return {
                    "strategy_position_id": strategy_position_id,
                    "status": "already_on_exchange",
                    "position_closed": booked,
                }
            if booked_qty > 0:
                settled = await self._settle_earlier_cio_exits(pos, cid)
                if settled == "hold":
                    claims[strategy_position_id] = (
                        time.monotonic() + _CIO_EXIT_UNKNOWN_HOLD_SECONDS
                    )
                    return {
                        "strategy_position_id": strategy_position_id,
                        "status": "earlier_order_unsettled",
                        "position_closed": False,
                    }
                if settled == "closed":
                    claims[strategy_position_id] = "closed"
                    await self._publish_cio_exit_filled(strategy_id, pos, {})
                    self._after_cio_exit(claims, pos)
                    return {
                        "strategy_position_id": strategy_position_id,
                        "status": "booked_late_fill",
                        "position_closed": True,
                    }
                if _remaining_quantity(pos) <= 0:
                    return {
                        "strategy_position_id": strategy_position_id,
                        "status": "skipped_no_remainder",
                        "position_closed": False,
                    }
            if booked_qty > 0 and not await self._remember_cio_exit_id(pos, cid):
                # #1014: an id that is not stored would be forgotten after a restart: send nothing, ask again
                return {
                    "strategy_position_id": strategy_position_id,
                    "status": "remainder_id_not_stored",
                    "position_closed": False,
                }
            result = await self._cio_exit_now(
                strategy_id,
                pos,
                decision_payload,
                keep_side_protection=named,
                on_closed=self._book_cio_exit if named else None,
                client_order_id=cid,
            )
            if result.get("position_closed") and result.get("booked") is not False:
                claims[strategy_position_id] = "closed"
            elif result.get("position_closed"):
                # Accepted but no fill known yet (NEW ack): hold, then the lookup books the real fill.
                claims[strategy_position_id] = (
                    time.monotonic() + _CIO_EXIT_UNKNOWN_HOLD_SECONDS
                )
            elif str(result.get("status") or "").startswith("skipped"):
                claims.pop(strategy_position_id, None)  # no order was sent
            else:
                # The order may have reached the exchange (timeout, lost reply): hold, then ask again first.
                claims[strategy_position_id] = (
                    time.monotonic() + _CIO_EXIT_UNKNOWN_HOLD_SECONDS
                )
            self._after_cio_exit(claims, pos)
            return result
        finally:
            if claims.get(strategy_position_id) == "closing":
                claims.pop(strategy_position_id, None)

    def _after_cio_exit(self, claims: dict[str, Any], pos: dict[str, Any]) -> None:
        """A closed row never matches an exit again, so its claim is dropped (no leak). A row that is still open
        or partially_closed after a close is a partial fill (#1008): the claim is dropped so the next exit_now
        closes the remainder (new client order id), and the open remainder is logged as an error every time."""
        sp = pos["strategy_position_id"]
        if pos.get("status") == "closed":
            claims.pop(sp, None)
        elif pos.get("status") == "partially_closed":
            # held, so a retry inside the window is a no-op; after it the earlier orders are looked up first
            claims[sp] = time.monotonic() + _CIO_EXIT_UNKNOWN_HOLD_SECONDS
            self.logger.error(
                "cio_exit_now.partial_fill_remainder_open strategy_position_id=%s remaining=%s "
                "(an exit_now after the hold closes the remainder)",
                sp,
                _remaining_quantity(pos),
            )

    async def _remember_cio_exit_id(self, pos: dict[str, Any], cid: str) -> bool:
        """#1014: keep the client id of a remainder close on the row (and in data-manager) before the order is
        sent, so a restart still looks it up. False: it could not be stored, nothing may be sent."""
        ids = exit_client_order_ids(pos.get("exit_client_order_ids"))
        if cid in ids:
            return True
        ids.append(cid)
        if not await strategy_position_manager.store_exit_client_order_ids(
            pos["strategy_position_id"], ids
        ):
            self.logger.error(
                "cio_exit_now.remainder_id_not_stored strategy_position_id=%s (no order sent)",
                pos["strategy_position_id"],
            )
            return False
        pos["exit_client_order_ids"] = ids
        return True

    async def _settle_earlier_cio_exits(self, pos: dict[str, Any], cid: str) -> str:
        """#1008: before a remainder close is sent, ask the exchange about the earlier close orders of this row
        (the first one, whose id hashes no quantity, and the remainder ids sent since). "hold": one of them is
        still working or could not be asked, so nothing is sent. "closed": a late fill was booked and the row is
        done. "ok": whatever those orders filled is booked, the remainder (if any) may be sent.
        The remainder ids are read from the row (``exit_client_order_ids``, #1014), so they survive a restart.
        shortcut: the fee of a late fill is the last order's fee scaled to the late quantity."""
        sp = pos["strategy_position_id"]
        ids = [cio_exit_client_order_id(sp)]
        ids += exit_client_order_ids(pos.get("exit_client_order_ids"))
        total = 0.0
        last: dict[str, Any] | None = None
        for earlier in dict.fromkeys(i for i in ids if i != cid):
            known, order = await self._find_cio_exit_order(pos, earlier)
            if not known:
                return "hold"
            if order is None or not _exit_order_happened(order):
                continue
            if str(order.get("status") or "").upper() in ("NEW", "PARTIALLY_FILLED"):
                return "hold"
            total += _positive_number(order.get("executed_qty")) or 0.0
            last = order
        booked = float(pos.get("exit_quantity") or 0)
        late = total - booked
        if last is None or late <= _QTY_REL_TOL * max(total, 1.0):
            return "ok"
        executed = _positive_number(last.get("executed_qty")) or late
        fee = last.get("commission")  # 0 is a known fee, None an unknown one
        close = {
            **last,
            "status": "FILLED",
            "executed_qty": late,
            "commission": (
                None if fee is None else float(fee) * min(late / executed, 1.0)
            ),
        }
        self.logger.warning(
            "cio_exit_now.late_fill_booked strategy_position_id=%s quantity=%s",
            sp,
            late,
        )
        if not await self._book_cio_exit(pos, close):
            return "hold"
        return "closed" if pos.get("status") == "closed" else "ok"

    async def _find_cio_exit_order(
        self, pos: dict[str, Any], client_order_id: str
    ) -> tuple[bool, dict[str, Any] | None]:
        """(known, order): the exchange order sent with ``client_order_id``, or None when it has none.
        ``known`` is False when the exchange could not be asked: then nothing may be sent."""
        lookup = getattr(self.exchange, "get_order_by_client_id", None)
        if not callable(lookup):
            return (
                True,
                None,
            )  # an exchange without lookups (simulator) never received a close
        try:
            found = await lookup(pos["symbol"], client_order_id)
        except Exception as e:
            self.logger.error(
                "cio_exit_now.order_lookup_failed strategy_position_id=%s error=%s "
                "(nothing sent)",
                pos["strategy_position_id"],
                e,
            )
            return False, None
        return True, found if isinstance(found, dict) else None

    async def _book_cio_exit(self, pos: dict[str, Any], close: dict[str, Any]) -> bool:
        """Book a named exit's strategy row: only the filled quantity. FILLED with no quantity reported books the
        rest of the row; an unfilled or unmeasured partial fill books nothing (logged), and the claim still stops
        any second close. A full close is marked closed in memory even when the booking write fails."""
        strategy_position_id = pos["strategy_position_id"]
        status = str(close.get("status") or "").upper()
        if status in ("NEW", "PARTIALLY_FILLED"):
            # A market order's reply is often an ack (NEW, nothing filled yet): read the order again.
            known, again = await self._find_cio_exit_order(
                pos,
                cio_exit_client_order_id(
                    strategy_position_id,
                    _positive_number(pos.get("exit_quantity")) or 0.0,
                ),
            )
            if known and again is not None:
                # #1019: the first reply's fee (0.0 for an ack, a part for a partial fill) is not the fee of what
                # the second read reports. Without a fee there, the exit fee is unknown.
                fee_keys = ("commission", "commission_asset", "fees", "fee_asset")
                close = {k: v for k, v in close.items() if k not in fee_keys}
                close.update(again)
                status = str(close.get("status") or "").upper()
        filled = _positive_number(close.get("executed_qty"))
        if filled is None and status != "FILLED":
            self.logger.error(
                "cio_exit_one.not_booked strategy_position_id=%s status=%s "
                "(no filled quantity reported)",
                strategy_position_id,
                status,
            )
            return False
        exit_price = next(
            (
                _positive_number(close.get(k))
                for k in ("fill_price", "average_price", "avg_price", "price")
                if _positive_number(close.get(k)) is not None
            ),
            None,
        )
        booked_before = float(pos.get("exit_quantity") or 0)
        remaining_before = _remaining_quantity(pos)
        # #1022: without a looked-up ``commission``, ``fees`` is a sum over ``fills``: known only if they cover.
        fee = close.get("commission")
        if "commission" not in close and not fills_fee_problem(
            close.get("fills"), remaining_before if filled is None else filled
        ):
            fee = close.get("fees")
        try:
            await strategy_position_manager.close_strategy_position(
                strategy_position_id=strategy_position_id,
                exit_price=exit_price,
                exit_quantity=filled,
                close_reason="cio_exit_now",
                exit_order_id=str(close.get("order_id") or "") or None,
                pnl_unknown=exit_price is None,
                exit_fee=fee,
                exit_fee_asset=close.get("commission_asset", close.get("fee_asset")),
                trade_id=str(close.get("trade_id") or "") or None,
            )
        except Exception as e:
            self.logger.error(
                "cio_exit_one.mark_closed_failed strategy_position_id=%s error=%s",
                strategy_position_id,
                e,
            )
        full = filled is None or remaining_before - filled <= _QTY_REL_TOL * max(
            remaining_before, 1.0
        )
        if full:
            if pos.get("status") in ("open", "partially_closed"):
                pos["status"] = "closed"
        elif float(pos.get("exit_quantity") or 0) == booked_before:
            # #1008: the booking did not update the row (it failed): mirror it, partially_closed, never "closed"
            pos["exit_quantity"] = booked_before + (filled or 0.0)
            pos["status"] = "partially_closed"
        return True

    async def _publish_cio_exit_filled(
        self, strategy_id: str, pos: dict[str, Any], close: dict[str, Any]
    ) -> bool:
        """Publish the exit's ``filled`` event, retried on its own. Never raises: the close already happened."""
        strategy_position_id = pos["strategy_position_id"]
        delays = (*_CIO_EXIT_EVENT_RETRY_DELAYS, None)
        for delay in delays:
            try:
                sent = await execution_event_publisher.publish(
                    event_type="filled",
                    strategy_id=strategy_id,
                    order_id=str(close.get("order_id") or strategy_position_id),
                    reason="cio_exit_now",
                    decision_id=pos.get("decision_id"),
                    extra={
                        "symbol": pos["symbol"],
                        "side": exit_order_side(pos["side"]) or pos["side"],
                        "position_side": position_side_of(pos["side"]),
                        "reduce_only": True,
                        # #1008: only a fully booked row is "closed"; a partial fill says so.
                        "position_status": (
                            "partially_closed"
                            if pos.get("status") == "partially_closed"
                            else "closed"
                        ),
                    },
                    client_order_id=pos.get("client_order_id"),
                )
                if sent is not False:
                    return True
            except Exception as e:
                self.logger.warning(
                    "cio_exit_now.event_publish_failed strategy_position_id=%s error=%s",
                    strategy_position_id,
                    e,
                )
            if delay is not None:
                await asyncio.sleep(delay)
        self.logger.error(
            "cio_exit_now.event_not_published strategy_position_id=%s (the close itself is done)",
            strategy_position_id,
        )
        return False

    async def _cio_exit_now(
        self,
        strategy_id: str,
        pos: dict[str, Any],
        decision_payload: dict[str, Any],
        keep_side_protection: bool = False,
        on_closed: Callable[[dict[str, Any], dict[str, Any]], Awaitable[bool]]
        | None = None,
        client_order_id: str | None = None,
    ) -> dict[str, Any]:
        """EXIT_NOW: fully close one strategy position via the existing
        OCO-aware close path (cancels protective orders + market-closes).
        """
        strategy_position_id = pos["strategy_position_id"]
        # CIO addresses the virtual strategy position; persistence is keyed by
        # the exchange position created from the original signal.
        position_id = getattr(self, "strategy_position_to_position", {}).get(
            strategy_position_id
        )
        if not position_id:
            # #1028: a reloaded row whose id could not be filled at the restart gets one more try. No store
            # write here (it would delay the exit): the close writes the whole row.
            pending_entries_module.match_position_ids(
                [pos],
                list(
                    getattr(
                        getattr(self, "position_manager", None), "position_records", {}
                    ).values()
                ),
                list(strategy_position_manager.strategy_positions.values()),
            )
            position_id = pos.get("position_id") or strategy_position_id
        close_result = await self.close_position_with_cleanup(
            position_id=position_id,
            symbol=pos["symbol"],
            position_side=pos["side"],
            quantity=_remaining_quantity(pos),
            reason="cio_exit_now",
            cio_audited=True,
            **({"keep_side_protection": True} if keep_side_protection else {}),
            **({"client_order_id": client_order_id} if client_order_id else {}),
        )
        if close_result.get("position_closed"):
            close = close_result.get("close_result") or {}
            # Booking first: the row is closed before any publish.
            booked = True
            if on_closed is not None:
                booked = bool(await on_closed(pos, close))
            if booked:
                await self._publish_cio_exit_filled(strategy_id, pos, close)
            return {
                "strategy_position_id": strategy_position_id,
                "status": close_result.get("status"),
                "position_closed": True,
                "booked": booked,
            }
        return {
            "strategy_position_id": strategy_position_id,
            "status": close_result.get("status"),
            "position_closed": close_result.get("position_closed"),
        }

    async def _cio_scale_out(
        self, strategy_id: str, pos: dict[str, Any], decision_payload: dict[str, Any]
    ) -> dict[str, Any]:
        """SCALE_OUT: reduce-only partial close, protective OCO left intact.

        petrosa_k8s#1130 gap: the `DecisionResult` wire contract (petrosa-cio
        cio/models/decision.py) carries no scale-out fraction field, so there
        is nothing on the wire to size the partial close from. Falls back to
        a fixed, operator-tunable fraction of the current strategy position
        (``CIO_SCALE_OUT_DEFAULT_FRACTION``, default 0.5) until a follow-up
        ticket adds a fraction to the CIO->TE contract.
        """
        strategy_position_id = pos["strategy_position_id"]
        try:
            fraction = float(os.getenv("CIO_SCALE_OUT_DEFAULT_FRACTION", "0.5"))
        except (TypeError, ValueError):
            fraction = 0.5
        fraction = min(max(fraction, 0.01), 1.0)

        entry_quantity = float(pos["entry_quantity"])
        scale_qty = entry_quantity * fraction
        if scale_qty <= 0:
            return {
                "strategy_position_id": strategy_position_id,
                "status": "skipped_zero_qty",
            }

        close_side = "sell" if pos["side"] == "LONG" else "buy"
        partial_order = TradeOrder(
            symbol=pos["symbol"],
            side=close_side,
            type=OrderType.MARKET,
            amount=scale_qty,
            target_price=None,
            stop_loss=None,
            take_profit=None,
            conditional_price=None,
            conditional_direction=None,
            conditional_timeout=None,
            iceberg_quantity=None,
            client_order_id=None,
            order_id=f"scaleout_{strategy_position_id}_{int(time.time())}",
            status=OrderStatus.PENDING,
            filled_amount=0.0,
            average_price=None,
            position_id=None,
            position_side=pos["side"],
            exchange="binance",
            reduce_only=True,
            time_in_force=TimeInForce.GTC,
            position_size_pct=None,
            simulate=False,
            updated_at=None,
        )

        if not self.exchange:
            self.logger.error(
                "cio_scale_out.no_exchange strategy_id=%s strategy_position_id=%s",
                strategy_id,
                strategy_position_id,
            )
            return {
                "strategy_position_id": strategy_position_id,
                "status": "no_exchange",
            }

        try:
            exec_result = await self.exchange.execute(partial_order)
        except Exception as e:
            self.logger.error(
                "cio_scale_out.exchange_execute_failed strategy_id=%s "
                "strategy_position_id=%s error=%s",
                strategy_id,
                strategy_position_id,
                e,
            )
            return {"strategy_position_id": strategy_position_id, "status": "error"}

        if exec_result.get("status") not in ("NEW", "FILLED", "PARTIALLY_FILLED"):
            self.logger.error(
                "cio_scale_out.order_not_accepted strategy_id=%s result=%s",
                strategy_id,
                exec_result,
            )
            return {
                "strategy_position_id": strategy_position_id,
                "status": "order_rejected",
                "exchange_result": exec_result,
            }

        # #651: the partial close shrank the side — shrink its legs.
        self._request_leg_sync(pos["symbol"], pos["side"], "cio_scale_out")

        exit_price = float(
            exec_result.get("fill_price")
            or exec_result.get("price")
            or pos["entry_price"]
        )
        closure = await strategy_position_manager.close_strategy_position(
            strategy_position_id=strategy_position_id,
            exit_price=exit_price,
            exit_quantity=scale_qty,
            close_reason="cio_scale_out",
            exit_order_id=exec_result.get("order_id"),
            # #912: the exit fee reaches strategy P&L (fee_cost_usdt applies
            # the USDT-only rule inside close_strategy_position).
            exit_fee=exec_result.get("fees"),
            exit_fee_asset=exec_result.get("fee_asset"),
        )

        await execution_event_publisher.publish(
            event_type="filled",
            strategy_id=strategy_id,
            order_id=str(exec_result.get("order_id") or ""),
            reason="cio_scale_out",
            decision_id=pos.get("decision_id"),
            extra={
                "symbol": pos["symbol"],
                "side": exit_order_side(pos["side"]) or pos["side"],
                "position_side": position_side_of(pos["side"]),
                "fill_price": exit_price,
                "price": exit_price,
                "fill_quantity": scale_qty,
                "fill_qty": scale_qty,
                "reduce_only": True,
                "position_status": (closure or {}).get("position_status"),
            },
            client_order_id=(closure or {}).get("client_order_id"),
        )
        return {
            "strategy_position_id": strategy_position_id,
            "status": "scaled_out",
            "quantity": scale_qty,
            "fraction": fraction,
        }

    async def _cio_modify_stops(
        self, strategy_id: str, pos: dict[str, Any], decision_payload: dict[str, Any]
    ) -> dict[str, Any]:
        """MODIFY_STOPS: cancel the existing OCO pair and re-arm with new
        SL/TP prices computed from `DecisionResult.stop_loss_pct` /
        `take_profit_pct` (present on the wire, unlike the scale-out
        fraction) relative to this strategy position's entry price.
        """
        strategy_position_id = pos["strategy_position_id"]
        sl_pct = decision_payload.get("stop_loss_pct")
        tp_pct = decision_payload.get("take_profit_pct")
        if sl_pct is None and tp_pct is None:
            self.logger.info(
                "cio_modify_stops.nothing_to_do strategy_id=%s strategy_position_id=%s "
                "(no stop_loss_pct/take_profit_pct on decision payload)",
                strategy_id,
                strategy_position_id,
            )
            return {"strategy_position_id": strategy_position_id, "status": "no_op"}

        entry_price = float(pos["entry_price"])
        side = pos["side"]
        new_sl = pos.get("stop_loss_price")
        new_tp = pos.get("take_profit_price")
        try:
            if sl_pct is not None:
                sl_pct = float(sl_pct)
                new_sl = (
                    entry_price * (1 - sl_pct)
                    if side == "LONG"
                    else entry_price * (1 + sl_pct)
                )
            if tp_pct is not None:
                tp_pct = float(tp_pct)
                new_tp = (
                    entry_price * (1 + tp_pct)
                    if side == "LONG"
                    else entry_price * (1 - tp_pct)
                )
        except (TypeError, ValueError):
            self.logger.warning(
                "cio_modify_stops.invalid_pct strategy_id=%s sl_pct=%r tp_pct=%r",
                strategy_id,
                sl_pct,
                tp_pct,
            )
            return {
                "strategy_position_id": strategy_position_id,
                "status": "invalid_pct",
            }

        await self.oco_manager.cancel_oco_pair(
            position_id=strategy_position_id,
            symbol=pos["symbol"],
            position_side=side,
        )

        oco_result = await self.oco_manager.place_oco_orders(
            position_id=strategy_position_id,
            symbol=pos["symbol"],
            position_side=side,
            quantity=pos["entry_quantity"],
            stop_loss_price=new_sl or 0.0,
            take_profit_price=new_tp or 0.0,
            strategy_position_id=strategy_position_id,
            entry_price=entry_price,
        )

        # #651: the re-armed pair was sized from this strategy's entry; the
        # leg manager converges it to the whole side quantity.
        self._request_leg_sync(pos["symbol"], side, "cio_modify_stops")

        if oco_result.get("status") == "success":
            await strategy_position_manager.set_strategy_position_orders(
                strategy_position_id,
                sl_order_id=oco_result.get("sl_order_id"),
                tp_order_id=oco_result.get("tp_order_id"),
            )
            pos["stop_loss_price"] = new_sl
            pos["take_profit_price"] = new_tp
            self.logger.info(
                "cio_modify_stops.applied strategy_id=%s strategy_position_id=%s "
                "new_sl=%s new_tp=%s",
                strategy_id,
                strategy_position_id,
                new_sl,
                new_tp,
            )

        return {
            "strategy_position_id": strategy_position_id,
            "status": oco_result.get("status"),
            "stop_loss_price": new_sl,
            "take_profit_price": new_tp,
        }

    def _generate_signal_fingerprint(self, signal: Signal) -> str:
        """
        Generate a unique fingerprint for a signal to prevent duplicate processing
        across multiple replicas.

        The fingerprint includes:
        - Signal ID (if available)
        - Strategy ID
        - Symbol
        - Action (buy/sell)
        - Price (rounded to avoid floating point differences)
        - Timestamp (rounded to second to catch same-second duplicates)

        Args:
            signal: The trading signal

        Returns:
            A unique fingerprint string for distributed locking
        """
        import hashlib

        # Use signal_id if available (preferred)
        if signal.signal_id:
            return f"{signal.signal_id}_{signal.symbol}"

        # Fallback: Generate fingerprint from signal properties
        # Round price to 2 decimals to avoid floating point differences
        price_str = f"{signal.price:.2f}" if signal.price else "0"

        # Round timestamp to nearest second
        timestamp_str = ""
        if signal.timestamp:
            timestamp_str = f"{int(signal.timestamp.timestamp())}"

        # Combine key signal properties
        fingerprint_data = (
            f"{signal.strategy_id}|"
            f"{signal.symbol}|"
            f"{signal.action}|"
            f"{price_str}|"
            f"{timestamp_str}"
        )

        # Generate hash for shorter lock key
        fingerprint_hash = hashlib.sha256(fingerprint_data.encode()).hexdigest()[:12]

        return f"{signal.strategy_id}_{signal.symbol}_{fingerprint_hash}"

    async def _place_stop_loss_with_fallback(
        self, stop_loss_order: TradeOrder, original_order: TradeOrder
    ) -> dict[str, Any]:
        """
        Place stop loss order with fallback strategies for API errors

        Fallback strategy for APIError -2021 (Order would immediately trigger):
        1. Try original stop loss price
        2. If fails, adjust price to be safer (further from market)
        3. If still fails, place at market price with stop limit

        Args:
            stop_loss_order: The stop loss order to place
            original_order: The original position entry order

        Returns:
            Result dictionary with status and order details
        """
        try:
            # Attempt 1: Try with original stop loss price
            self.logger.info(
                f"🔄 Attempt 1: Placing SL at original price {original_order.stop_loss}"
            )
            from typing import cast

            sl_result = cast(
                dict[str, Any], await self.exchange.execute(stop_loss_order)
            )

            if sl_result.get("status") in [
                "filled",
                "partially_filled",
                "pending",
                "NEW",
            ]:
                sl_result["stop_price"] = original_order.stop_loss
                return sl_result

            # Check if it's the "would immediately trigger" error
            error_msg = str(sl_result.get("error", ""))
            if "-2021" in error_msg or "immediately trigger" in error_msg.lower():
                self.logger.warning(
                    f"⚠️  SL order would immediately trigger at {original_order.stop_loss}. "
                    f"Attempting fallback strategies..."
                )

                # Attempt 2: Adjust stop loss price to be safer (1% further from entry)
                # For LONG: Move SL down (lower price)
                # For SHORT: Move SL up (higher price)
                entry_price = (
                    original_order.target_price or original_order.stop_loss or 0
                )
                if entry_price <= 0:
                    self.logger.error(
                        "Cannot calculate adjusted SL: invalid entry price"
                    )
                    return sl_result

                is_long = original_order.side == "buy"
                if is_long:
                    # For LONG, move SL down by 1%
                    adjusted_sl = float(original_order.stop_loss) * 0.99
                else:
                    # For SHORT, move SL up by 1%
                    adjusted_sl = float(original_order.stop_loss) * 1.01

                self.logger.info(
                    f"🔄 Attempt 2: Placing SL at adjusted price {adjusted_sl} "
                    f"(original: {original_order.stop_loss})"
                )

                # Update stop loss order with adjusted price
                stop_loss_order.stop_loss = adjusted_sl
                sl_result = cast(
                    dict[str, Any], await self.exchange.execute(stop_loss_order)
                )

                if sl_result.get("status") in [
                    "filled",
                    "partially_filled",
                    "pending",
                    "NEW",
                ]:
                    self.logger.warning(
                        f"✅ SL placed at adjusted price {adjusted_sl} "
                        f"(moved from {original_order.stop_loss})"
                    )
                    sl_result["stop_price"] = adjusted_sl
                    return sl_result

                # Attempt 3: Use a wider adjustment (2% from entry)
                if is_long:
                    adjusted_sl = float(original_order.stop_loss) * 0.98
                else:
                    adjusted_sl = float(original_order.stop_loss) * 1.02

                self.logger.info(
                    f"🔄 Attempt 3: Placing SL at wider adjusted price {adjusted_sl}"
                )

                stop_loss_order.stop_loss = adjusted_sl
                sl_result = cast(
                    dict[str, Any], await self.exchange.execute(stop_loss_order)
                )

                if sl_result.get("status") in [
                    "filled",
                    "partially_filled",
                    "pending",
                    "NEW",
                ]:
                    self.logger.warning(
                        f"✅ SL placed at wider adjusted price {adjusted_sl} "
                        f"(moved from {original_order.stop_loss})"
                    )
                    sl_result["stop_price"] = adjusted_sl
                    return sl_result

                # If all attempts fail, log critical warning but return result
                self.logger.error(
                    f"❌ CRITICAL: All SL placement attempts failed for {original_order.symbol}. "
                    f"Position is NOT PROTECTED by stop loss!"
                )
                return sl_result

            # For other errors, return the original result
            return sl_result

        except Exception as e:
            self.logger.error(f"❌ Exception in SL fallback logic: {e}", exc_info=True)
            return {"status": "error", "error": str(e)}

    async def _place_take_profit_with_fallback(
        self, take_profit_order: TradeOrder, original_order: TradeOrder
    ) -> dict[str, Any]:
        """
        Place take profit order with fallback strategies for API errors (per #372).

        Mirrors the SL fallback pattern. Fallback strategy for APIError -2021
        (Order would immediately trigger), which happens when fast market moves
        have already crossed the planned TP before placement:

        1. Try the original TP price.
        2. If -2021, adjust TP 1% CLOSER to entry (LONG: lower TP; SHORT: higher TP).
        3. If still -2021, adjust TP 2% closer to entry.
        4. Cap at 2 adjustments — if all fail, return the last result so the caller
           can decide whether to leave the position without a TP.

        Args:
            take_profit_order: The take profit order to place.
            original_order: The original position entry order (provides side + entry
                target_price for context).

        Returns:
            Result dictionary with status and order details. On successful adjusted
            placement, the dict is annotated with `take_profit_price`.
        """
        try:
            from typing import cast

            self.logger.info(
                f"🔄 Attempt 1: Placing TP at original price {take_profit_order.take_profit}"
            )
            tp_result = cast(
                dict[str, Any], await self.exchange.execute(take_profit_order)
            )

            if tp_result.get("status") in [
                "filled",
                "partially_filled",
                "pending",
                "NEW",
            ]:
                tp_result["take_profit_price"] = take_profit_order.take_profit
                return tp_result

            error_msg = str(tp_result.get("error", ""))
            if "-2021" in error_msg or "immediately trigger" in error_msg.lower():
                self.logger.warning(
                    f"⚠️  TP order would immediately trigger at "
                    f"{take_profit_order.take_profit}. Attempting fallback strategies..."
                )

                original_tp = take_profit_order.take_profit
                if original_tp is None or float(original_tp) <= 0:
                    self.logger.error(
                        "Cannot calculate adjusted TP: invalid original TP price"
                    )
                    return tp_result

                # is_long indicates the ENTRY side. TP for a LONG entry is ABOVE
                # entry; if the market has rallied past it (would immediately
                # trigger as filled), we adjust TP DOWN (closer to entry).
                # Symmetrically: TP for a SHORT entry is BELOW entry; if the
                # market has fallen past it, we adjust TP UP (closer to entry).
                is_long = original_order.side == "buy"

                # Attempt 2: 1% adjustment toward entry.
                if is_long:
                    adjusted_tp = float(original_tp) * 0.99
                else:
                    adjusted_tp = float(original_tp) * 1.01

                self.logger.info(
                    f"🔄 Attempt 2: Placing TP at adjusted price {adjusted_tp} "
                    f"(original: {original_tp})"
                )

                take_profit_order.take_profit = adjusted_tp
                tp_result = cast(
                    dict[str, Any], await self.exchange.execute(take_profit_order)
                )

                if tp_result.get("status") in [
                    "filled",
                    "partially_filled",
                    "pending",
                    "NEW",
                ]:
                    self.logger.warning(
                        f"✅ TP placed at adjusted price {adjusted_tp} "
                        f"(moved from {original_tp})"
                    )
                    tp_result["take_profit_price"] = adjusted_tp
                    return tp_result

                # Attempt 3: 2% adjustment toward entry (cap per #372 AC).
                if is_long:
                    adjusted_tp = float(original_tp) * 0.98
                else:
                    adjusted_tp = float(original_tp) * 1.02

                self.logger.info(
                    f"🔄 Attempt 3: Placing TP at wider adjusted price {adjusted_tp}"
                )

                take_profit_order.take_profit = adjusted_tp
                tp_result = cast(
                    dict[str, Any], await self.exchange.execute(take_profit_order)
                )

                if tp_result.get("status") in [
                    "filled",
                    "partially_filled",
                    "pending",
                    "NEW",
                ]:
                    self.logger.warning(
                        f"✅ TP placed at wider adjusted price {adjusted_tp} "
                        f"(moved from {original_tp})"
                    )
                    tp_result["take_profit_price"] = adjusted_tp
                    return tp_result

                # All attempts failed — position will be SL-protected but
                # un-take-profited until a downstream re-attempt fires.
                self.logger.error(
                    f"❌ All TP placement attempts failed for {original_order.symbol}. "
                    f"Position is left without a take-profit order; SL still active."
                )
                return tp_result

            # For non -2021 errors, surface the original result unchanged so the
            # caller can distinguish "TP didn't fit the market" from "TP failed
            # for another reason" (e.g., margin, lot-size, account state).
            return tp_result

        except Exception as e:
            self.logger.error(f"❌ Exception in TP fallback logic: {e}", exc_info=True)
            return {"status": "error", "error": str(e)}

    async def shutdown(self) -> None:
        """Shutdown dispatcher and stop OCO monitoring"""
        try:
            self.logger.info("🔄 SHUTTING DOWN DISPATCHER")

            # Stop OCO monitoring
            await self.oco_manager.stop_monitoring()
            # #651: stop the protective-leg lifecycle loop
            _leg_manager = getattr(self, "protective_leg_manager", None)
            if _leg_manager is not None:
                await _leg_manager.stop()

            self.logger.info("✅ DISPATCHER SHUTDOWN COMPLETE")

        except Exception as e:
            self.logger.error(f"❌ ERROR DURING SHUTDOWN: {e}")
