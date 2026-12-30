"""
Position Tracking Metrics - hedge mode position tracking.

⚠️ CRITICAL: These metrics follow the exact same pattern as existing metrics in
dispatcher.py, api.py, and consumer.py. DO NOT modify the pattern or it will
break the observability stack.

Single export (#853): every business metric below is a `prometheus_client`
instrument exposed via the Prometheus scrape endpoint (pull model). The
`otel_*` instruments at the bottom of this module mirror them but are bound to a
no-op meter, so nothing is pushed over OTLP and Grafana Cloud holds one series
per metric. Call sites still call both; the `otel_*` calls do nothing.
"""

import time
from collections.abc import Callable
from functools import partial

from opentelemetry.metrics import NoOpMeter
from petrosa_otel import get_meter
from prometheus_client import Counter, Gauge, Histogram

from tradeengine.services.cost_telemetry import (
    fee_bp_last as tradeengine_fee_bp_last,
    fills_total as tradeengine_fills_total,
    slippage_bp as tradeengine_slippage_bp,
)

maker_entry_unfilled_total = Counter(
    "tradeengine_maker_entry_unfilled_total",
    "Maker entries that ended without a complete fill",
    ["symbol", "side"],
)
maker_entry_post_only_rejection_total = Counter(
    "tradeengine_maker_entry_post_only_rejection_total",
    "Post-only maker entries rejected by the exchange",
    ["symbol", "side"],
)

ledger_publish_total = Counter(
    "tradeengine_ledger_publish_total",
    "Exchange ledger publish cycles by result",
    ["result"],
)
ledger_publish_last_success_timestamp = Gauge(
    "tradeengine_ledger_publish_last_success_timestamp",
    "Unix timestamp of the last successful exchange ledger publish",
)

IDLE_CAUSES = (
    "lease_unavailable",
    "portfolio_exposure",
    "insufficient_margin",
    "no_signals",
    "cio_skip",
    "other",
)

trading_idle_seconds = Gauge(
    "tradeengine_trading_idle_seconds",
    "Seconds since the last submitted order, by current blocking cause",
    ["cause"],
)
trading_idle_seconds_total = Gauge(
    "tradeengine_trading_idle_seconds_total",
    "Cumulative idle seconds attributed to the blocking cause",
    ["cause"],
)


# A blocking cause not re-confirmed by a tick within this long goes stale and further idle
# time counts as no_signals (labelled fallback; rejections tick on every refused signal).
IDLE_CAUSE_STALE_SECONDS = 900.0


class TradingIdleTracker:
    """Track the current idle run and attribute each interval to its last cause.

    petrosa-tradeengine#860: both idle gauges are computed when Prometheus scrapes them
    (``set_function``), so the current run is visible without anyone calling ``observe()``,
    and every cause's series exists from the start, even while nothing reaches the engine
    (e.g. CIO's drawdown halt, when no request or rejection ever ticks the tracker); that quiet
    time is attributed to ``no_signals``, as after every submitted order.
    """

    def __init__(self, clock: Callable[[], float] = time.monotonic) -> None:
        self.clock = clock
        self._last_tick = clock()
        # Nothing has been rejected yet: idle time is "no signals" until a blocking cause ticks.
        self._cause = "no_signals"
        self._totals = dict.fromkeys(IDLE_CAUSES, 0.0)
        for cause in IDLE_CAUSES:
            trading_idle_seconds.labels(cause=cause).set_function(
                partial(self.current_seconds, cause)
            )
            trading_idle_seconds_total.labels(cause=cause).set_function(
                partial(self.total_seconds, cause)
            )

    @property
    def cause(self) -> str:
        return self._cause

    def _settle(self, now: float) -> None:
        """Move a stale blocking cause's run into its total and continue as no_signals."""
        if self._cause == "no_signals":
            return
        if now - self._last_tick > IDLE_CAUSE_STALE_SECONDS:
            self._totals[self._cause] += IDLE_CAUSE_STALE_SECONDS
            self._last_tick += IDLE_CAUSE_STALE_SECONDS
            self._cause = "no_signals"

    def current_seconds(self, cause: str) -> float:
        """Seconds of the current idle run when ``cause`` is the current cause, else 0."""
        self._settle(self.clock())
        if cause != self._cause:
            return 0.0
        return max(0.0, self.clock() - self._last_tick)

    def total_seconds(self, cause: str) -> float:
        """Idle seconds attributed to ``cause`` so far, including the current run."""
        return self._totals.get(cause, 0.0) + self.current_seconds(cause)

    def tick(self, cause: str, now: float | None = None) -> None:
        cause = cause if cause in IDLE_CAUSES else "other"
        current = self.clock() if now is None else now
        self._settle(current)
        self._totals[self._cause] += max(0.0, current - self._last_tick)
        self._cause = cause
        self._last_tick = current

    def observe(self, now: float | None = None) -> None:
        """Kept for callers; the gauges are computed at scrape time."""

    def order_submitted(self) -> None:
        """An order went out: the blocking cause is cleared, so further idle time is "no signals"
        until a rejection ticks a cause (the readiness alert excludes no_signals)."""
        current = self.clock()
        self._settle(current)
        self._totals[self._cause] += max(0.0, current - self._last_tick)
        self._cause = "no_signals"
        self._last_tick = current


binance_used_weight_1m = Gauge(
    "binance_used_weight_1m",
    "Binance request weight used during the current one-minute window",
    ["service"],
)

leverage_mismatch = Gauge(
    "tradeengine_leverage_mismatch",
    "Whether the exchange leverage differed from the target at the last check",
    ["symbol"],
)

leverage_change_failures_total = Counter(
    "tradeengine_leverage_change_failures_total",
    "Failed exchange leverage changes",
    ["symbol", "code"],
)

pending_entry_unprotected_total = Counter(
    "tradeengine_pending_entry_unprotected_total",
    "Pending entries held as needs_protection (legs unconfirmed), by reason; each alert tick counts",
    ["symbol", "reason"],
)

exposure_cap_check_errors_total = Counter(
    "tradeengine_exposure_cap_check_errors_total",
    "Exposure-cap checks that raised, by reason and caps mode",
    ["reason", "mode"],
)

net_exposure_ratio = Gauge(
    "tradeengine_net_exposure_ratio",
    "Absolute net notional of the open positions as a fraction of equity, at the last exposure-cap check",
)

net_exposure_cap_ratio = Gauge(
    "tradeengine_net_exposure_cap_ratio",
    "The net exposure cap as a fraction of equity, at the last exposure-cap check",
    ["source"],
)

net_exposure_verify_total = Counter(
    "tradeengine_net_exposure_verify_total",
    "Net exposure cap breaches rechecked against fresh exchange positions and risk inputs, by outcome",
    ["outcome"],
)

restricted_mode_persist_failures_total = Counter(
    "tradeengine_restricted_mode_persist_failures_total",
    "Restricted-mode state persistence failures",
)

# Position Lifecycle Metrics
positions_opened_total = Counter(
    "tradeengine_positions_opened_total",
    "Total positions opened",
    ["strategy_id", "symbol", "position_side", "exchange"],
)

positions_closed_total = Counter(
    "tradeengine_positions_closed_total",
    "Total positions closed",
    ["strategy_id", "symbol", "position_side", "close_reason", "exchange"],
)

# Performance Metrics (Money Terms)
position_pnl_usd = Histogram(
    "tradeengine_position_pnl_usd",
    "Position PnL in USD",
    ["strategy_id", "symbol", "position_side", "exchange"],
    buckets=[-1000, -500, -100, -50, -10, 0, 10, 50, 100, 500, 1000, 5000],
)

position_pnl_percentage = Histogram(
    "tradeengine_position_pnl_percentage",
    "Position PnL as percentage",
    ["strategy_id", "symbol", "position_side", "exchange"],
    buckets=[-50, -20, -10, -5, -2, 0, 2, 5, 10, 20, 50, 100],
)

position_duration_seconds = Histogram(
    "tradeengine_position_duration_seconds",
    "Position duration in seconds",
    ["strategy_id", "symbol", "position_side", "close_reason", "exchange"],
    buckets=[60, 300, 900, 1800, 3600, 7200, 14400, 28800, 86400],  # 1m to 1day
)

position_roi = Histogram(
    "tradeengine_position_roi",
    "Position Return on Investment",
    ["strategy_id", "symbol", "position_side", "exchange"],
    buckets=[-0.5, -0.2, -0.1, -0.05, 0, 0.05, 0.1, 0.2, 0.5, 1.0],
)

# Real-time Position Value
open_positions_value_usd = Gauge(
    "tradeengine_open_positions_value_usd",
    "Total value of open positions in USD",
    ["strategy_id", "exchange"],
)

unrealized_pnl_usd = Gauge(
    "tradeengine_unrealized_pnl_usd",
    "Unrealized PnL for open positions",
    ["strategy_id", "symbol", "position_side", "exchange"],
)

# Win Rate Tracking
positions_winning_total = Counter(
    "tradeengine_positions_winning_total",
    "Total winning positions (PnL > 0)",
    ["strategy_id", "symbol", "position_side", "exchange"],
)

positions_losing_total = Counter(
    "tradeengine_positions_losing_total",
    "Total losing positions (PnL < 0)",
    ["strategy_id", "symbol", "position_side", "exchange"],
)

positions_breakeven_total = Counter(
    "tradeengine_positions_breakeven_total",
    "Total closed positions with PnL exactly 0",
    ["strategy_id", "symbol", "position_side", "exchange"],
)

positions_unknown_pnl_total = Counter(
    "tradeengine_positions_unknown_pnl_total",
    "Total closed positions whose PnL is unknown",
    ["strategy_id", "symbol", "position_side", "exchange"],
)

# Commission Tracking
position_commission_usd = Histogram(
    "tradeengine_position_commission_usd",
    "Total commission paid per position in USD",
    ["strategy_id", "symbol", "exchange"],
    buckets=[0.01, 0.05, 0.1, 0.5, 1, 5, 10, 50, 100],
)

# Position Entry/Exit Prices (for monitoring)
position_entry_price = Histogram(
    "tradeengine_position_entry_price_usd",
    "Position entry price in USD",
    ["symbol", "position_side", "exchange"],
    buckets=[1, 10, 100, 1000, 10000, 50000, 100000],
)

position_exit_price = Histogram(
    "tradeengine_position_exit_price_usd",
    "Position exit price in USD",
    ["symbol", "position_side", "exchange"],
    buckets=[1, 10, 100, 1000, 10000, 50000, 100000],
)

# ========================================
# Strategy OCO Attribution Metrics
# ========================================

strategy_oco_placed_total = Counter(
    "tradeengine_strategy_oco_placed_total",
    "Total OCO pairs placed per strategy",
    ["strategy_id", "symbol", "exchange"],
)

strategy_tp_triggered_total = Counter(
    "tradeengine_strategy_tp_triggered_total",
    "Strategy's own TP order triggered",
    ["strategy_id", "symbol", "exchange"],
)

strategy_sl_triggered_total = Counter(
    "tradeengine_strategy_sl_triggered_total",
    "Strategy's own SL order triggered",
    ["strategy_id", "symbol", "exchange"],
)

strategy_pnl_realized = Histogram(
    "tradeengine_strategy_pnl_realized",
    "Realized P&L per strategy exit",
    ["strategy_id", "close_reason", "exchange"],
    buckets=[-100, -50, -10, -5, -1, 0, 1, 5, 10, 50, 100, 500],
)

active_oco_pairs_per_position = Gauge(
    "tradeengine_active_oco_pairs_per_position",
    "Number of active OCO pairs per exchange position",
    ["symbol", "position_side", "exchange"],
)

# #425 (RC#1 of #424) + #482 AC2: orphan leg from partial OCO failure.
# Incremented every time one leg posts and the counterpart fails. The
# cancel_outcome label distinguishes between (a) we cancelled the orphan
# cleanly (cancel_outcome="success") and (b) the surviving-leg cancel itself
# errored so the position remains unhedged on Binance (cancel_outcome="failed").
# Operators alert on the failed bucket; success-bucket counts are visibility
# into how often the OCO path is non-atomic at the exchange.
oco_orphan_leg_total = Counter(
    "petrosa_tradeengine_oco_orphan_leg_total",
    "OCO partial-failure events split by surviving-leg cancel outcome",
    ["symbol", "side", "leg", "cancel_outcome"],
)

# #532 (H4 of #977): surviving-leg cancellation retried past its bounded budget.
# cancel_other_order() now retries transient failures with capped exponential
# backoff; when the budget is exhausted the OCO pair is kept tracked (never
# silently dropped) and this counter increments once per exhaustion. Paired with
# the alerts.tradeengine.oco_cancel_retry_exhausted.<symbol> NATS alert so ops
# can act on the still-orphaned surviving leg. The reason label carries the last
# error class encountered (e.g. "ConnectionError", "timeout").
oco_cancel_retry_exhausted_total = Counter(
    "petrosa_tradeengine_oco_cancel_retry_exhausted_total",
    "Surviving-leg cancellations that exhausted the bounded retry budget "
    "(pair remains tracked; leg may still be live on Binance)",
    ["symbol", "reason"],
)

# #541: the stop-loss safety floor (te_min_sl_distance_pct) is farther from
# market than the exchange PERCENT_PRICE filter permits, so no price satisfies
# both. Rather than refuse the SL and leave the position naked, the price
# adjuster now CLAMPS the stop to the furthest placeable distance (just inside
# the filter) and increments this counter. A nonzero rate means the configured
# floor exceeds the exchange cap for that symbol — operators should reconcile
# te_min_sl_distance_pct with the symbol's PERCENT_PRICE band.
sl_floor_filter_clamp_total = Counter(
    "petrosa_tradeengine_sl_floor_filter_clamp_total",
    "Stop-loss placements clamped to the exchange PERCENT_PRICE cap because the "
    "safety floor was unreachable (position protected instead of left naked)",
    ["symbol"],
)


def record_sl_floor_filter_clamp(symbol: str) -> None:
    """Increment the #541 SL-clamp counter for a symbol (best-effort)."""
    try:
        sl_floor_filter_clamp_total.labels(symbol=symbol).inc()
    except Exception:
        pass


# #426 (RC#2 of #424): the atomic-rollback path itself failed — the
# OCO-failure cleanup could not close the position on Binance, so the
# position remains unhedged. Paired with the
# alerts.tradeengine.rollback_failed.<symbol> NATS alert.
atomic_rollback_failed_total = Counter(
    "petrosa_tradeengine_atomic_rollback_failed_total",
    "Atomic-rollback failures during OCO-failure cleanup (position left unhedged)",
    ["symbol", "reason"],
)

# #448 — position write failures after retry exhaustion; paired with the
# alerts.tradeengine.persist_failed.<symbol> NATS alert.
position_persist_failed_total = Counter(
    "petrosa_tradeengine_position_persist_failed_total",
    "Position write failures after retry exhaustion (position may diverge from Binance state)",
    ["symbol", "position_side", "operation", "reason"],
)

strategy_attribution_persist_failures_total = Counter(
    "petrosa_tradeengine_strategy_attribution_persist_failures_total",
    "Strategy position attribution writes queued after persistence failure",
    ["path", "operation", "reason"],
)

entry_fill_unknown_fee_total = Counter(
    "tradeengine_entry_fill_unknown_fee_total",
    "Entry fills persisted without an exchange commission",
    ["symbol"],
)

unattributed_entry_fills_total = Counter(
    "tradeengine_unattributed_entry_fills_total",
    "Entry fills with no decision_id after every lookup (#961), once per fill",
    ["origin"],
)

close_fill_unknown_fee_total = Counter(
    "tradeengine_close_fill_unknown_fee_total",
    "Close fills persisted without an exchange commission",
    ["symbol"],
)

entry_fill_persist_failed_total = Counter(
    "tradeengine_entry_fill_persist_failed_total",
    "Entry-fill position writes that failed and were queued for retry",
    ["symbol", "reason"],
)

entry_fill_persist_dropped_total = Counter(
    "tradeengine_entry_fill_persist_dropped_total",
    "Entry-fill position writes that could not be queued for retry",
    ["symbol", "reason"],
)

# Position-close persistence failures are tracked separately because a close
# write can leave realized P&L and the exchange state out of sync.
position_close_persist_failures_total = Counter(
    "tradeengine_position_close_persist_failures_total",
    "Position close persistence failures queued for retry",
    ["symbol", "position_side"],
)

# Close PATCH answered 404: the row is gone, so a retry cannot succeed.
position_close_patch_404_total = Counter(
    "tradeengine_position_close_patch_404_total",
    "Position close PATCH rejected with 404 and not retried",
    ["symbol", "position_side"],
)

# #480 — StrategyPositionManager ghost evictions. A strategy position is a
# "ghost" when StrategyPositionManager has it open but no matching position
# exists in the ExchangeTruthStore. The reconciler removes ghosts older than
# the min-age threshold and increments this counter per eviction.
strategy_position_ghost_evicted_total = Counter(
    "petrosa_tradeengine_strategy_position_ghost_evicted_total",
    "Strategy positions evicted as ghosts (no matching exchange position)",
    ["symbol", "side", "reason"],
)

# #480 — Strategy-layer reconciliation runs. Result label:
# "ok"                      — pass completed (eviction count is on the ghost counter)
# "error"                   — exception during pass
# "skipped_store_not_ready" — ExchangeTruthStore not ready yet (post-boot grace)
strategy_position_reconcile_runs_total = Counter(
    "petrosa_tradeengine_strategy_position_reconcile_runs_total",
    "Strategy-layer reconciliation runs",
    ["result"],
)

# #480 — current number of strategy positions with no matching exchange
# position (pre-eviction view, refreshed each pass). Useful for alerting when
# ghosts accumulate faster than the reconciler can age them out.
strategy_position_ghost_gauge = Gauge(
    "petrosa_tradeengine_strategy_position_ghost_count",
    "Current count of strategy positions with no matching exchange position",
)

# #837 — persisted open strategy rows a restart did NOT load because the exchange's
# quantity on their (symbol, side) is already covered by newer rows (or the key is
# not held). Non-zero means the ledger holds stale open rows: run the one-shot
# re-base (POST /admin/strategy-positions/rebase).
strategy_position_persisted_uncovered_gauge = Gauge(
    "petrosa_tradeengine_strategy_position_persisted_uncovered",
    "Persisted open strategy rows not loaded at startup (not covered by the exchange)",
    ["reason"],
)

# #831 — positions closed outside tradeengine: where their realized P&L came
# from. ledger: "strategy_positions" (ghost eviction) or "positions" (open-row
# reconciler). pnl_source: "exchange_fills" (closing fills attributed),
# "unattributed" (fills not tied to one position, no P&L) or "missing" (trade
# history not read, no P&L).
strategy_position_external_close_total = Counter(
    "petrosa_tradeengine_strategy_position_external_close_total",
    "Externally closed positions by ledger and realized P&L source",
    ["ledger", "pnl_source", "reason"],
)

# #481 AC3 — close-order emission blocked because the exchange has no matching
# position. The 2026-06-18 testnet thrash loop fired reduceOnly closes against
# ghost strategy positions with no exchange counterpart. This is the
# emission-time guard (defense-in-depth to the #480 reconciler that evicts the
# ghost rows out-of-band): before firing a MARKET reduceOnly close,
# close_position_with_cleanup consults the ExchangeTruthStore and skips when it
# confidently reports no matching (symbol, side) position.
strategy_close_blocked_no_exchange_position_total = Counter(
    "petrosa_tradeengine_strategy_close_blocked_no_exchange_position_total",
    "Close-order emissions blocked because no matching exchange position exists",
    ["symbol", "side"],
)

# #481 AC5 — thrash circuit-breaker openings. Fail-safe rate limit: no more than
# N (default 2) close emissions on the same symbol within M (default 10) minutes
# lacking a CIO-decision audit trail. When the threshold is crossed the breaker
# opens and further un-audited closes on that symbol are blocked until the
# window clears, ticking this counter each time it blocks.
dispatcher_thrash_circuit_open_total = Counter(
    "petrosa_tradeengine_dispatcher_thrash_circuit_open_total",
    "Close emissions blocked by the open/close thrash circuit-breaker",
    ["symbol"],
)

# #586 — a close-order quantity was clamped to the live Binance positionAmt
# before emission. In Binance hedge mode, ``reduceOnly`` is dropped from the
# wire request whenever ``positionSide`` is set (Binance rejects the
# combination outright), so the exchange applies NO server-side cap on a
# closing order's quantity: side+positionSide only fixes *direction*, not
# *size*. A caller-supplied quantity that is stale or larger than the live
# position (e.g. two independent close triggers racing on the same position,
# or a delayed close firing after the position was already partially reduced
# elsewhere) fully executes and can overshoot past zero, flipping the
# position's sign (LONG with negative positionAmt or vice versa) — exactly
# the un-armable "malformed position" terminal state #547 documents. This
# counter fires whenever the pre-flight clamp in
# ``close_position_with_cleanup`` reduced the requested quantity (or skipped
# the close entirely because the live position was already flat) to prevent
# that sign inversion from ever reaching the exchange.
close_qty_clamped_total = Counter(
    "petrosa_tradeengine_close_qty_clamped_total",
    "Close-order quantity was clamped (or the close skipped) against the "
    "live Binance position to prevent a sign-inversion overshoot (#586)",
    ["symbol", "side", "outcome"],  # outcome: clamped | skipped_flat
)

residual_positions = Gauge(
    "petrosa_tradeengine_residual_positions",
    "Current exchange position legs with no matching strategy position",
)

# #497 — current OCO orphan count: positions on Binance that lack the full
# stop/target pair (i.e. unhedged). The pre-existing
# `tradeengine-oco-pair-orphan` Grafana alert fires on
# ``sum(petrosa_tradeengine_oco_orphan_count) > 0`` but the metric was absent
# from Grafana Cloud (no OTel export). Gauge so it can go back to 0 when the
# orphan is resolved.
oco_orphan_count = Gauge(
    "petrosa_tradeengine_oco_orphan_count",
    "Current number of OCO orphans: positions on Binance that lack their full stop/target pair",
)

# #972 — OCO pair age: seconds since an OCO pair entered ``active_oco_pairs``.
# An OCO pair that stays active for a long time (>300s) signals a stuck monitor
# loop, a silently-failed cancellation, or a race. The gauge is set every
# ``_monitor_orders`` cycle (2s cadence) and the (symbol, position_side) series
# is removed when the pair completes/cancels so a stale pair never reports a
# frozen-but-climbing age. Dual-exported (see ``otel_oco_pair_age_seconds``
# below, per #415/#497) so the Grafana Cloud OTLP datasource sees it too.
oco_pair_age_seconds = Gauge(
    "petrosa_tradeengine_oco_pair_age_seconds",
    "Age in seconds of each active OCO pair (time since it entered active_oco_pairs)",
    ["symbol", "position_side"],
)

# #484 — stops-health violation alarms. The 2026-06-18 testnet diagnosis showed
# violation_count=12 with alarms_emitted=0: alarms only fired on the force-close
# branch, so a "successful" (or lying) remediation silenced the operator-facing
# alert. Every violation now raises exactly one alarm on the
# alerts.tradeengine.> NATS path (AlertsConsumer -> Telegram, petrosa_k8s#810)
# regardless of remediation_outcome. reason: missing_sl|missing_tp|both|stale_order_id.
#   - emitted:    alarm published successfully to NATS (delivered).
#   - suppressed: alarm raised but NOT delivered (NATS disabled/unavailable) so
#                 the silencing is operator-visible instead of a silent drop.
# emitted + suppressed partition every violation, so a dashboard can derive
# violation_count = sum(emitted)+sum(suppressed) and the gap = suppressed with
# zero emitted. Prometheus-only, consistent with the #480/#481 counters above.
stops_health_alarm_emitted_total = Counter(
    "petrosa_tradeengine_stops_health_alarm_emitted_total",
    "Stops-health violation alarms delivered to the NATS alerts.> path",
    ["reason"],
)

stops_health_alarm_suppressed_total = Counter(
    "petrosa_tradeengine_stops_health_alarm_suppressed_total",
    "Stops-health violation alarms raised but not delivered (NATS disabled/unavailable)",
    ["reason"],
)

# ========================================
# Business Metrics for Trade Execution Monitoring
# ========================================

# Order Execution Metrics
orders_executed_by_type = Counter(
    "tradeengine_orders_executed_by_type_total",
    "Total orders executed by type (market, limit, stop, etc.)",
    ["order_type", "side", "symbol", "exchange"],
)

order_execution_latency_seconds = Histogram(
    "tradeengine_order_execution_latency_seconds",
    "Time from signal receipt to order execution completion",
    ["symbol", "order_type", "exchange"],
    buckets=[0.1, 0.5, 1.0, 2.0, 5.0, 10.0, 30.0, 60.0, 120.0],  # 100ms to 2min
)

# Risk Management Metrics
risk_rejections_total = Counter(
    "tradeengine_risk_rejections_total",
    "Total orders rejected by risk management",
    ["reason", "symbol", "exchange"],
)

signal_outcomes_total = Counter(
    "tradeengine_signal_outcomes_total",
    "Terminal outcomes for received signals; outcome values are bounded by the dispatcher contract",
    ["outcome"],
)

signal_refusals_total = Counter(
    "tradeengine_signal_refusals_total",
    "Received signals that never became an order, by signal outcome and configured symbol",
    ["outcome", "symbol"],
)

sizing_cap_total = Counter(
    "tradeengine_sizing_cap_total",
    "Orders whose quantity was reduced by a sizing cap",
    ["cap"],
)

risk_at_stop_total = Gauge(
    "tradeengine_risk_at_stop_total",
    "Planned stop risk for open orders and positions",
)

drawdown_breach_active = Gauge(
    "tradeengine_drawdown_breach_active",
    "1 while a strategy drawdown breach is active, otherwise 0",
    ["strategy_id"],
)

realized_loss_usd = Gauge(
    "tradeengine_realized_loss_usd",
    "Realized P&L in USD for the most recently closed trade",
    ["strategy_id", "symbol", "exchange"],
)

risk_at_stop_usd = Gauge(
    "tradeengine_risk_at_stop_usd",
    "Planned stop risk in USD for the most recently closed trade",
    ["strategy_id", "symbol", "exchange"],
)

margin_shortfall_usd_total = Counter(
    "tradeengine_margin_shortfall_usd_total",
    "USD margin shortfall observed before order submission",
)

netting_saved_fee_estimate_total = Counter(
    "tradeengine_netting_saved_fee_estimate_total",
    "Estimated fee and funding avoided by hedge netting",
    ["symbol"],
)

risk_checks_total = Counter(
    "tradeengine_risk_checks_total",
    "Total risk checks performed",
    ["check_type", "result", "exchange"],
)

portfolio_exposure_ratio = Gauge(
    "tradeengine_portfolio_exposure_ratio",
    "Current gross portfolio exposure ratio by capital base",
    ["base"],
)

portfolio_exposure_cap_ratio = Gauge(
    "tradeengine_portfolio_exposure_cap_ratio",
    "Configured portfolio exposure cap ratio",
)

# Position Size Monitoring
current_position_size = Gauge(
    "tradeengine_current_position_size",
    "Current position size by symbol and side",
    ["symbol", "position_side", "exchange"],
)

total_position_value_usd = Gauge(
    "tradeengine_total_position_value_usd",
    "Total value of all positions in USD",
    ["exchange"],
)

# PnL Monitoring (Aggregate Metrics)
total_realized_pnl_usd = Gauge(
    "tradeengine_total_realized_pnl_usd",
    "Cumulative realized PnL in USD (aggregate across all positions)",
    ["exchange"],
)

total_unrealized_pnl_usd = Gauge(
    "tradeengine_total_unrealized_pnl_usd",
    "Total unrealized PnL in USD (aggregate across all open positions)",
    ["exchange"],
)

total_daily_pnl_usd = Gauge(
    "tradeengine_total_daily_pnl_usd",
    "Total daily PnL in USD (resets at midnight UTC)",
    ["exchange"],
)

daily_pnl_persist_failures_consecutive = Gauge(
    "tradeengine_daily_pnl_persist_failures_consecutive",
    "Consecutive daily PnL persistence failures",
)

# Order Success Metrics
order_success_rate = Gauge(
    "tradeengine_order_success_rate",
    "Ratio of successful orders to total orders",
    ["symbol", "order_type", "exchange"],
)

order_failures_total = Counter(
    "tradeengine_order_failures_total",
    "Total order execution failures",
    ["symbol", "order_type", "failure_reason", "exchange"],
)

order_placement_skipped_total = Counter(
    "tradeengine_order_placement_skipped_total",
    "Protective order placements skipped because exchange already has an armed order",
    ["reason"],
)

exchange_truth_shadow_delta_total = Counter(
    "tradeengine_exchange_truth_shadow_delta_total",
    "Divergences detected between local registry and ExchangeTruthStore in shadow mode",
    ["symbol", "side", "field"],
)

# Per #483: outcome of -4130 ("already existing") retry reconciliation against
# /openOrders + /openAlgoOrders truth. Outcomes:
#   - already_protected: matching closePosition stop/TP found → no retry, early success.
#   - retry_succeeded:   no match found → fell through to backoff retry → succeeded.
#   - retry_failed:      no match found → fell through to backoff retry → all attempts failed.
#   - conflicting_order: a non-matching order occupies the slot; logged for investigation.
binance_4130_resolution_total = Counter(
    "tradeengine_binance_4130_resolution_total",
    "Outcome of -4130 'already existing' retry reconciliation against /openOrders + /openAlgoOrders truth",
    ["outcome", "symbol"],
)

# Per #490: outcome of startup orphaned algo-order (closePosition TP/SL)
# cancellation. Orphans are discovered via /openAlgoOrders (disjoint from
# /openOrders, #483) and must be cancelled with algoId, not orderId (the
# latter yields APIError(-1102)). Outcomes:
#   - succeeded:       algo order cancelled via the Algo Order DELETE endpoint.
#   - not_found_4029:  -4029 "order does not exist" → already cancelled
#                      out-of-band; treated as success, logged INFO not ERROR.
#   - failed_other:    any other failure (network, signature, unexpected code).
orphan_algo_cancel_total = Counter(
    "tradeengine_orphan_algo_cancel_total",
    "Outcome of startup orphaned algo-order (closePosition TP/SL) cancellation",
    ["outcome", "symbol"],
)

# ========================================
# NATS Heartbeat & Fail-Safe Observability
# ========================================

last_heartbeat_received_timestamp = Gauge(
    "tradeengine_heartbeat_last_received_timestamp",
    "Unix timestamp of the last valid heartbeat received from CIO",
    ["service", "subject"],
)

restricted_mode_status = Gauge(
    "tradeengine_restricted_mode_status",
    "Binary status of RESTRICTED_MODE (1 = Restricted, 0 = Normal)",
)

# #500 — effective naked-position remediation mode, exported as a labeled gauge
# so operators can alert when the watchdog is running detection-only ("off").
# Exactly one series is set to 1 (the active mode); all other mode series are 0.
# The 2026-07-16 incident showed the remediator silently ran "off" in prod
# (TE_NAKED_POSITION_REMEDIATION_MODE unset) — detecting naked positions but
# never re-arming/flattening. This metric makes the effective mode first-class
# and drives the `tradeengine-naked-remediation-off` alert.
#   arm_or_flatten enforcement:  ...{mode="arm_or_flatten"} == 1
#   detection-only (unsafe):     ...{mode="off"} == 1
naked_position_remediation_mode_status = Gauge(
    "tradeengine_naked_position_remediation_mode_status",
    "Effective naked-position remediation mode (1 = active mode; one series per "
    "mode set to 1, others 0). Alert when {mode='off'} == 1.",
    ["mode"],
)

# All recognized modes — used to zero out inactive series so a mode transition
# does not leave a stale `1` on the previous mode label.
_NAKED_REMEDIATION_MODES = ("off", "dry_run", "arm_only", "arm_or_flatten")


def set_naked_position_remediation_mode(mode: str) -> None:
    """Set the effective naked-position remediation mode gauge (#500).

    Sets the active mode's series to 1 and every other known mode's series to 0
    so alerting on ``{mode="off"} == 1`` is unambiguous. Unknown/garbage modes
    are coerced to ``off`` (matching NakedPositionRemediator._coerce_mode) so a
    misconfigured env still surfaces as the unsafe detection-only state rather
    than silently disappearing.
    """
    normalized = (mode or "off").lower().strip()
    if normalized not in _NAKED_REMEDIATION_MODES:
        normalized = "off"
    for known in _NAKED_REMEDIATION_MODES:
        naked_position_remediation_mode_status.labels(mode=known).set(
            1 if known == normalized else 0
        )


# #651 — protective-leg lifecycle observability.
# Effective TE_PROTECTIVE_LEG_MODE (one series set to 1). Alert on
# {mode="close_position"} == 1 if the rollback lever is left on by accident.
protective_leg_mode_status = Gauge(
    "tradeengine_protective_leg_mode_status",
    "Effective protective-leg placement mode (1 = active mode). explicit_qty "
    "places quantity-sized legs; close_position is the pre-#651 rollback.",
    ["mode"],
)

_PROTECTIVE_LEG_MODES = ("explicit_qty", "close_position")


def set_protective_leg_mode(mode: str) -> None:
    """Set the protective-leg mode gauge (#651); unknown -> explicit_qty."""
    normalized = (mode or "").lower().strip()
    if normalized not in _PROTECTIVE_LEG_MODES:
        normalized = "explicit_qty"
    for known in _PROTECTIVE_LEG_MODES:
        protective_leg_mode_status.labels(mode=known).set(
            1 if known == normalized else 0
        )


# A protective fill (or a leg sweep) found the hedge-mode side sign-inverted
# (LONG with positionAmt < 0 / SHORT with positionAmt > 0). Never auto-corrected
# — a counter-trade leaves the testnet residual in place (#566/#651). Page on
# increase(...) > 0.
protective_fill_inversion_total = Counter(
    "tradeengine_protective_fill_inversion_total",
    "Hedge-mode sides found sign-inverted after a protective fill (#651); "
    "alert-only, never auto-traded",
    ["symbol", "side", "source"],
)

# Leg lifecycle actions taken by ProtectiveLegManager (#651).
#   action:  resize | resize_cancel | cancel_flat | cancel_inverted |
#            cancel_duplicate | migrate | migrate_cancel_legacy
#   outcome: success | failed
# A failed resize/migrate can leave a side without a leg of that kind — alert
# on increase(...{outcome="failed"}) > 0.
protective_leg_sync_actions_total = Counter(
    "tradeengine_protective_leg_sync_actions_total",
    "Protective-leg lifecycle actions (#651)",
    ["action", "outcome"],
)


# #540: the naked-position watchdog silently never started in prod because the
# boot gate required `not simulation_enabled`, while the live deploy left
# SIMULATION_ENABLED at its True default. `arm_only` (#999) became a no-op:
# 18 naked positions, zero remediation cycles across the full pod lifetime.
# These two gauges make the reconciler's *running* state first-class so the
# skip-while-real-trading misconfig is alertable instead of silent.
#   healthy:   position_reconciler_running == 1
#   MISCONFIG: position_reconciler_running == 0 AND
#              position_reconciler_skipped_while_live == 1  → page the operator
position_reconciler_running = Gauge(
    "tradeengine_position_reconciler_running",
    "1 when the PositionReconciler boot gate started the watchdog, else 0.",
)

position_reconciler_skipped_while_live = Gauge(
    "tradeengine_position_reconciler_skipped_while_live",
    "1 when the reconciler was skipped at boot while real (non-simulation) "
    "trading is enabled — a naked position can go un-remediated. Alert on == 1.",
)


def set_position_reconciler_running(
    running: bool, *, skipped_while_live: bool = False
) -> None:
    """Record the effective PositionReconciler boot-gate outcome (#540).

    Args:
        running: True when the reconciler/remediator was actually started.
        skipped_while_live: True when the reconciler was skipped at boot even
            though real trading is enabled (simulation disabled). This is the
            dangerous misconfiguration that made ``arm_only`` a no-op in prod;
            it drives the ``tradeengine-reconciler-skipped-while-live`` alert.
    """
    position_reconciler_running.set(1 if running else 0)
    position_reconciler_skipped_while_live.set(
        1 if (not running and skipped_while_live) else 0
    )


# ============================================================
# Order-flow / execution-halt observability (#569)
# ============================================================
# Per #569: five Grafana alert rules referenced metrics that were never
# instrumented. Adversarial review (2026-09-13) confirmed the actual gap is
# three metrics — `oco_orphan_leg_total` (above, #497) was already shipped and
# is excluded here.

# `orders_total{route_status}` — every order routing decision made by the
# dispatcher, whether it never reaches the exchange (rejected by a risk check)
# or is sent to the exchange and resolves to an accepted/error status. This is
# the metric the "order rejection rate" alert (`petrosa_tradeengine_orders_total
# {route_status="rejected"} / sum(...) > 0.1`) depends on. `route_status` is a
# fixed 3-value enum (accepted|rejected|error) — bounded cardinality. `symbol`
# is capped to actively traded symbols per the ticket's cardinality
# requirement; `exchange` mirrors the existing order_failures_total dimension.
orders_total = Counter(
    "petrosa_tradeengine_orders_total",
    "Total order routing decisions, labelled by outcome",
    ["route_status", "symbol", "exchange"],
)

# `tradeengine_algo_orders_open{symbol}` — currently-open algo (closePosition
# TP/SL) orders per symbol, refreshed on every algo-order-limit check
# (position_manager.check_algo_order_limits, called on every order attempt).
# Backs the "algo-order accumulation" (critical) and "near per-symbol limit"
# (warning) alerts. `symbol` is the only label and is bounded to actively
# traded symbols.
algo_orders_open = Gauge(
    "tradeengine_algo_orders_open",
    "Currently-open algo (closePosition TP/SL) orders per symbol",
    ["symbol"],
)

open_orders_bad_reply_total = Counter(
    "tradeengine_open_orders_bad_reply_total",
    "Open-orders replies that were not a list of objects (treated as unknown)",
    ["endpoint"],
)

oco_exit_pnl_unknown_total = Counter(
    "tradeengine_oco_exit_pnl_unknown_total",
    "OCO exits whose exchange fill could not be resolved for P&L",
    ["symbol", "close_reason"],
)

# `execution_halt_active` — backs the "TradeEngine in execution halt mode"
# alert. Per #569's AC, a decision was required on whether this is the same
# concept as the existing `tradeengine_restricted_mode_status` gauge.
#
# DECISION (recorded here, not just on the issue): they are NOT the same.
# `restricted_mode_status` (heartbeat_monitor.py) reflects the NATS-heartbeat
# fail-safe — CIO stopped heartbeating, so TradeEngine falls back to
# conservative `FAIL_SAFE_PARAMETERS` but keeps trading. `execution_halt_active`
# reflects `HaltSuspectedDetector` (services/halt_suspected_detector.py, #419):
# a burst/duration of `source="balance"` rejections with no successful order in
# between — the exact silent-9-hour-halt pattern from #404/#406, where the
# service is up, heartbeating normally, and NOT restricted, but every order is
# failing. The two gauges can be independently 0/1 in all four combinations, so
# aliasing one to the other would hide real incidents. Implemented (not
# rewritten-as-alias): the gauge mirrors `HaltSuspectedDetector.is_halt_active`.
execution_halt_active = Gauge(
    "petrosa_tradeengine_execution_halt_active",
    "1 when HaltSuspectedDetector has an active halt_suspected condition "
    "(sustained balance-rejection burst with no successful order), else 0. "
    "NOT the same signal as tradeengine_restricted_mode_status — see #569.",
)

manual_halt_active = Gauge(
    "petrosa_tradeengine_manual_halt",
    "1 when the operator-controlled halt rejects new entries, otherwise 0.",
)


# ============================================================
# OTel instruments (no-op since #853; see below)
# ============================================================
# Originally added by #415 alongside the prometheus_client instruments above.
# #853: no-op on purpose. The same names are exported by the Prometheus scrape
# path; pushing them over OTLP too doubled every sum() alert and the series count.
# shortcut: all-or-nothing, restore get_meter("tradeengine.metrics") to re-enable.
meter = NoOpMeter("tradeengine.metrics")

# Order execution
otel_orders_executed_by_type = meter.create_counter(
    "tradeengine_orders_executed_by_type_total",
    description="Total orders executed by type (OTLP dual-export)",
)
otel_order_failures = meter.create_counter(
    "tradeengine_order_failures_total",
    description="Total order execution failures (OTLP dual-export)",
)
otel_order_execution_latency_seconds = meter.create_histogram(
    "tradeengine_order_execution_latency_seconds",
    description="Order execution latency in seconds (OTLP dual-export)",
    unit="s",
)

# Position / PnL
otel_positions_opened = meter.create_counter(
    "tradeengine_positions_opened_total",
    description="Total positions opened (OTLP dual-export)",
)
otel_positions_closed = meter.create_counter(
    "tradeengine_positions_closed_total",
    description="Total positions closed (OTLP dual-export)",
)
otel_position_pnl_usd = meter.create_histogram(
    "tradeengine_position_pnl_usd",
    description="Per-position realized PnL in USD (OTLP dual-export)",
)
otel_total_realized_pnl_usd = meter.create_up_down_counter(
    "tradeengine_total_realized_pnl_usd",
    description="Cumulative realized PnL in USD (OTLP dual-export)",
)
otel_total_unrealized_pnl_usd = meter.create_up_down_counter(
    "tradeengine_total_unrealized_pnl_usd",
    description="Total unrealized PnL in USD (OTLP dual-export)",
)
otel_total_daily_pnl_usd = meter.create_up_down_counter(
    "tradeengine_total_daily_pnl_usd",
    description="Total daily PnL in USD (OTLP dual-export)",
)

# Risk management
otel_risk_rejections = meter.create_counter(
    "tradeengine_risk_rejections_total",
    description="Total orders rejected by risk management (OTLP dual-export)",
)
otel_signal_outcomes_total = meter.create_counter(
    "tradeengine_signal_outcomes_total",
    description="Terminal outcomes for received signals (OTLP dual-export)",
)
otel_risk_checks = meter.create_counter(
    "tradeengine_risk_checks_total",
    description="Total risk checks performed (OTLP dual-export)",
)
otel_drawdown_breach_active = meter.create_gauge(
    "tradeengine_drawdown_breach_active",
    description="1 while a strategy drawdown breach is active, otherwise 0 (OTLP dual-export)",
)
otel_realized_loss_usd = meter.create_gauge(
    "tradeengine_realized_loss_usd",
    description="Realized P&L in USD for the most recently closed trade (OTLP dual-export)",
)
otel_risk_at_stop_usd = meter.create_gauge(
    "tradeengine_risk_at_stop_usd",
    description="Planned stop risk in USD for the most recently closed trade (OTLP dual-export)",
)

# #448 — position persist failures (OTLP dual-export)
otel_position_persist_failed = meter.create_counter(
    "petrosa_tradeengine_position_persist_failed_total",
    description="Position write failures after retry exhaustion (OTLP dual-export)",
)

# #451 — DataManager boot probe (dual-export)
dm_boot_probe_total = Counter(
    "tradeengine_dm_boot_probe_total",
    "Boot-time DataManager write-then-read probe results (success or failure)",
    ["result"],
)

otel_dm_boot_probe_total = meter.create_counter(
    "tradeengine_dm_boot_probe_total",
    description="Boot-time DataManager write-then-read probe results (OTLP dual-export)",
)

# #497 — OCO orphan metrics (OTLP dual-export so Grafana Cloud alert fires)
# oco_orphan_leg_total: partial OCO failure events by surviving-leg cancel outcome.
# Mirrors the prometheus_client counter above; .add() is called alongside .inc()
# at the two sites in dispatcher.py.
otel_oco_orphan_leg = meter.create_counter(
    "petrosa_tradeengine_oco_orphan_leg_total",
    description="OCO partial-failure events split by surviving-leg cancel outcome (OTLP dual-export)",
)

# oco_orphan_count: current gauge of unhedged positions (the pre-existing
# `tradeengine-oco-pair-orphan` alert fires on this). Uses an UpDownCounter
# (OTel equivalent of a Gauge) so it can decrement when orphans are resolved.
otel_oco_orphan_count = meter.create_up_down_counter(
    "petrosa_tradeengine_oco_orphan_count",
    description="Current number of OCO orphans: positions lacking their full stop/target pair (OTLP dual-export)",
)

# #972 — OCO pair age (OTLP dual-export). Synchronous gauge; .set() is called
# alongside the prometheus_client Gauge each _monitor_orders cycle. Mirrors the
# prometheus metric name for cross-system correlation in Grafana.
otel_oco_pair_age_seconds = meter.create_gauge(
    "petrosa_tradeengine_oco_pair_age_seconds",
    description="Age in seconds of each active OCO pair (time since it entered active_oco_pairs) (OTLP dual-export)",
    unit="s",
)

# #569 — order-flow / execution-halt observability (OTLP dual-export).
# Mirrors the prometheus_client instruments above; names match 1:1 for
# cross-system correlation in Grafana.
otel_orders_total = meter.create_counter(
    "petrosa_tradeengine_orders_total",
    description="Total order routing decisions, labelled by outcome (OTLP dual-export)",
)

otel_algo_orders_open = meter.create_gauge(
    "tradeengine_algo_orders_open",
    description="Currently-open algo (closePosition TP/SL) orders per symbol (OTLP dual-export)",
)

otel_execution_halt_active = meter.create_gauge(
    "petrosa_tradeengine_execution_halt_active",
    description="1 when HaltSuspectedDetector has an active halt_suspected condition, else 0 (OTLP dual-export)",
)

otel_manual_halt_active = meter.create_gauge(
    "petrosa_tradeengine_manual_halt",
    description="1 when the operator-controlled halt rejects new entries, otherwise 0",
)

otel_residual_positions = meter.create_gauge(
    "petrosa_tradeengine_residual_positions",
    description="Current exchange position legs with no matching strategy position (OTLP dual-export)",
)


def set_drawdown_breach_active(strategy_id: str, active: bool) -> None:
    """Update both exports for the current per-strategy breach state."""
    value = 1 if active else 0
    drawdown_breach_active.labels(strategy_id=strategy_id).set(value)
    otel_drawdown_breach_active.set(value, {"strategy_id": strategy_id})


def set_manual_halt_active(active: bool) -> None:
    value = 1 if active else 0
    manual_halt_active.set(value)
    otel_manual_halt_active.set(value)


def set_residual_positions_count(count: int) -> None:
    """Update the residual-position gauge in both telemetry exporters."""
    value = max(0, int(count))
    residual_positions.set(value)
    otel_residual_positions.set(value)


# #651 — protective-leg lifecycle (OTLP dual-export).
otel_protective_fill_inversion = meter.create_counter(
    "tradeengine_protective_fill_inversion_total",
    description="Hedge-mode sides found sign-inverted after a protective fill (#651) (OTLP dual-export)",
)
otel_protective_leg_sync_actions = meter.create_counter(
    "tradeengine_protective_leg_sync_actions_total",
    description="Protective-leg lifecycle actions (#651) (OTLP dual-export)",
)

# #867 - position store sync outcomes, duration and records per sync.
# OTLP-only: no Prometheus twin exists, so these stay on the real meter (#853).
# shortcut: a new OTLP-only metric must use otlp_meter and be listed in
# OTLP_ONLY_INSTRUMENTS in tests/test_otel_metric_instruments.py.
otlp_meter = get_meter("tradeengine.metrics")
# Seconds. The default OTel buckets (0, 5, 10, 25, ...) cannot show a 0.05-2 s
# sync, so the histogram declares its own (needs opentelemetry-api >= 1.30).
BUCKETS_S = [0.05, 0.1, 0.25, 0.5, 1, 2, 3, 5, 10]
otel_position_sync_total = otlp_meter.create_counter(
    "tradeengine_position_sync_total",
    description="Position store syncs by outcome: success, timeout or error",
)
otel_position_sync_duration_seconds = otlp_meter.create_histogram(
    "tradeengine_position_sync_duration_seconds",
    description="Duration of one position store sync in seconds",
    unit="s",
    explicit_bucket_boundaries_advisory=BUCKETS_S,
)
otel_position_sync_record_outcomes_total = otlp_meter.create_counter(
    "tradeengine_position_sync_record_outcomes_total",
    description="Position records per sync by outcome: synced, timed_out or error",
)
otel_position_sync_records = otlp_meter.create_histogram(
    "tradeengine_position_sync_records",
    description="Open position records handled by one position store sync",
)
