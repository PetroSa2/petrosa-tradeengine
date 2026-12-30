import asyncio
import logging
import os
from collections.abc import AsyncGenerator
from contextlib import asynccontextmanager
from datetime import datetime
from typing import Any, Literal

import nats.errors
from fastapi import BackgroundTasks, FastAPI, HTTPException, Query
from fastapi.responses import PlainTextResponse
from opentelemetry import trace
from pydantic import BaseModel

from shared.constants import TE_EXCHANGE_TRUTH_STORE_ENABLED, UTC, parse_datetime_aware

# Optional OpenTelemetry imports
try:
    from petrosa_otel import (
        ConfigRateLimiter,
        attach_logging_handler,
        config_rate_limit_middleware,
        flush_telemetry,
        setup_telemetry,
    )
except ImportError:
    setup_telemetry = None
    attach_logging_handler = None
    flush_telemetry = None
    ConfigRateLimiter = None
    config_rate_limit_middleware = None

# Internal OTEL logging helpers can vary by version
try:
    from opentelemetry._logs import std_to_otel  # type: ignore
except ImportError:
    std_to_otel = None

# Import Pyroscope profiling initialization
from petrosa_contracts import Signal

import profiler_init  # noqa: F401 - Auto-initializes if ENABLE_PROFILER=true
from contracts.order import TradeOrder
from shared.audit import audit_logger
from shared.config import Settings
from shared.trading_store_client import trading_store as position_client
from tradeengine.api_config_routes import (
    router as config_router,
    set_config_manager,
)
from tradeengine.api_exchange_history_routes import (
    router as exchange_history_router,
    set_exchange as set_history_exchange,
)
from tradeengine.api_filter_routes import (
    router as filter_router,
    set_config_manager as set_filter_config_manager,
)
from tradeengine.commission_rates import commission_rates
from tradeengine.config_manager import TradingConfigManager
from tradeengine.db.mongodb_client import DataManagerConfigClient, config_client
from tradeengine.dispatcher import Dispatcher
from tradeengine.equity_peak import equity_peak_tracker
from tradeengine.exchange.binance import BinanceFuturesExchange
from tradeengine.exchange.simulator import SimulatorExchange
from tradeengine.manual_halt import manual_halt_state
from tradeengine.position_health_guard import (
    PositionStopsHealthResponse,
    check_position_stops,
)
from tradeengine.services.execution_event_publisher import execution_event_publisher
from tradeengine.stop_floor import StopNotProtectiveError, stop_floor
from tradeengine.strategy_position_manager import (
    strategy_position_manager as _strategy_position_manager,
)

# OpenTelemetry tracer for business context spans
# Trigger CI run
tracer = trace.get_tracer(__name__)

logger = logging.getLogger(__name__)


def _build_config_rate_limiter() -> Any:
    """Build a safe limiter for the configured data-manager-backed client."""
    if ConfigRateLimiter is None:
        return None

    uses_data_manager_api = isinstance(config_client, DataManagerConfigClient)
    if uses_data_manager_api:
        logger.warning(
            "Configuration rate limiter disabled: data-manager API client is not a Mongo client"
        )

    return ConfigRateLimiter(
        mongodb_client=config_client,
        service_name="tradeengine",
        per_agent_limit=int(os.getenv("CONFIG_RATE_LIMIT_PER_AGENT", "10")),
        cooldown_seconds=int(os.getenv("CONFIG_RATE_LIMIT_COOLDOWN", "300")),
        enabled=not uses_data_manager_api,
    )


@asynccontextmanager
async def lifespan(app: FastAPI) -> AsyncGenerator[None, None]:
    """Application lifespan manager"""
    # Startup
    logger.info("Starting Petrosa Trading Engine...")

    # Initialize telemetry
    if setup_telemetry and os.getenv("OTEL_NO_AUTO_INIT", "").lower() not in (
        "1",
        "true",
        "yes",
        "on",
    ):
        try:
            setup_telemetry(
                service_name=os.getenv("OTEL_SERVICE_NAME", "petrosa-tradeengine"),
                service_type="fastapi",
                enable_fastapi=True,
                enable_mongodb=True,
                auto_attach_logging=True,
            )
            logger.info("✅ Telemetry initialized successfully")
        except Exception as e:
            logger.error(f"Failed to initialize telemetry: {e}")

    # Initialize components
    startup_success = True
    consumer_task = None  # Keep reference to prevent garbage collection

    try:
        # Initialize trading configuration manager
        logger.info("Initializing trading configuration manager...")

        trading_config_manager = TradingConfigManager(
            mongodb_client=config_client, cache_ttl_seconds=60
        )
        await trading_config_manager.start()

        # Set global config manager for API routes
        set_config_manager(trading_config_manager)
        set_filter_config_manager(trading_config_manager)
        # The dispatcher's leverage-bound check and parameter resolution read the same live manager (#728)
        dispatcher.config_manager = trading_config_manager

        # Store in app state
        app.state.trading_config_manager = trading_config_manager
        logger.info("✅ Trading configuration manager initialized")

        # Initialize and register configuration rate limiter
        if ConfigRateLimiter:
            rate_limiter = _build_config_rate_limiter()
            app.state.rate_limiter = rate_limiter
            if rate_limiter.enabled:
                logger.info("✅ Configuration rate limiter initialized")

        # Initialize audit logger
        if audit_logger.enabled:
            logger.info(
                "Audit logging enabled (backend=%s, mode=%s)",
                audit_logger.backend,
                audit_logger.mode,
            )
        else:
            logger.info("Audit logging disabled")

        # Initialize exchanges
        logger.info("Initializing Binance exchange...")
        await binance_exchange.initialize()

        # TEST BINANCE CONNECTION AND BALANCE
        try:
            logger.info("🧪 TESTING BINANCE CONNECTION AND BALANCE...")
            account_info = await binance_exchange.get_account_info()
            usdt_balance: dict[str, Any] = next(
                (a for a in account_info.get("assets", []) if a.get("asset") == "USDT"),
                {},
            )
            logger.info(
                f"💰 BINANCE ACCOUNT STATUS: "
                f"USDT Balance: {usdt_balance.get('availableBalance', 'N/A')} | "
                f"Total Wallet: {usdt_balance.get('walletBalance', 'N/A')} | "
                f"Can Trade: {account_info.get('can_trade')}"
            )

            # Test specific symbol info
            ticker = await binance_exchange.get_symbol_price("BTCUSDT")
            logger.info(f"📈 BTCUSDT Connection Test: Current Price ${ticker:,.2f}")

        except Exception as test_error:
            logger.error(f"❌ BINANCE CONNECTION TEST FAILED: {test_error}")

        logger.info("Initializing simulator exchange...")

        # Start Binance background ping loop (decouples /ready from exchange latency)
        await binance_exchange.start_ping_loop()
        logger.info("✅ Binance background ping loop started")

        # Initialize dispatcher
        logger.info("Initializing dispatcher...")
        await dispatcher.initialize()

        # AC1-AC3, AC6 (#451): Run DataManager boot probe — gate /readyz on result
        try:
            from tradeengine.services.data_manager_boot_probe import (
                DataManagerBootProbe,
            )

            _dm_url = os.getenv("DATA_MANAGER_URL", "http://petrosa-data-manager:8000")
            _probe = DataManagerBootProbe(base_url=_dm_url)
            _probe_result = await _probe.run(pod_name=os.getenv("HOSTNAME", "unknown"))
            app.state.dm_boot_probe_result = _probe_result
            if not _probe_result.success:
                logger.error(
                    "❌ DataManager boot probe FAILED — failure_mode=%s. "
                    "Pod readiness is gated until this is resolved.",
                    _probe_result.failure_mode,
                )
            else:
                logger.info(
                    "✅ DataManager boot probe passed (probe_id=%s)",
                    _probe_result.probe_id,
                )
        except Exception as _probe_exc:
            logger.error(
                "DataManager boot probe raised an unexpected exception: %s", _probe_exc
            )
            app.state.dm_boot_probe_result = None

        # #596: wire up the position-persist retry queue (#448 built the
        # class but nothing ever called .start() or .register() in
        # production — enqueued 0-insert/failed writes sat forever and were
        # never actually retried).
        try:
            from shared.trading_store_client import trading_store as position_client
            from tradeengine.services.persist_retry_queue import (
                persist_retry_queue,
                register_default_handlers,
            )

            register_default_handlers(persist_retry_queue, position_client)
            # te#931: failed position writes survive a restart in data-manager; only the leader replays them.
            from shared.distributed_lock import distributed_lock_manager
            from shared.pending_write_client import pending_write_client

            persist_retry_queue.configure_durable(
                client=pending_write_client,
                store=position_client,
                is_leader=lambda: distributed_lock_manager.is_leader,
                owner=distributed_lock_manager.pod_id,
            )
            # Load the rows already queued in data-manager before any live write runs, so a restart cannot let
            # live writes overtake them. If it cannot load, every live write queues until the next reload.
            try:
                await asyncio.wait_for(persist_retry_queue.refresh_open(), timeout=10.0)
            except Exception as _open_exc:
                logger.warning(
                    "Pending write open counts not loaded at start: %s", _open_exc
                )
            persist_retry_queue.start()
            app.state.persist_retry_queue = persist_retry_queue
            logger.info("✅ Position persist-retry queue started")
        except Exception as _retry_queue_exc:
            logger.error("Failed to start persist_retry_queue: %s", _retry_queue_exc)

        # Start position reconciler (FR65 / AC1)
        from shared.config import settings as _te_settings

        # #540: decouple the watchdog from `simulation_enabled`. The live
        # deployment sets TE_NAKED_POSITION_REMEDIATION_MODE but leaves
        # SIMULATION_ENABLED at its True default, so the legacy gate
        # (`enabled AND not simulation_enabled`) evaluated False and the
        # reconciler/remediator were never constructed — `arm_only` was a
        # silent no-op while real orders filled on Binance. A naked-position
        # safety net must run whenever real orders can be placed. Default
        # (`position_reconciliation_requires_live_only=False`) starts the
        # watchdog whenever reconciliation is enabled; set the flag True to
        # restore the old sim-gated behavior.
        # Volatility-derived exposure caps (petrosa_k8s#1239, rule 11): data-manager's risk inputs, refreshed hourly
        from shared.constants import SUPPORTED_SYMBOLS
        from tradeengine.exposure_caps import risk_inputs_cache
        from tradeengine.open_row_reconciler import OpenRowReconciler
        from tradeengine.position_reconciler import PositionReconciler
        from tradeengine.services.data_manager_client import DataManagerClient

        risk_inputs_cache.configure(DataManagerClient()._client)
        app.state.risk_inputs_task = asyncio.create_task(risk_inputs_cache.run())
        # Derived stop floor (petrosa_k8s#1239, rule 23): sigma_1h from data-manager's risk inputs, the
        # exchange filters and the book spread, refreshed in the background
        stop_floor.configure(
            DataManagerClient()._client, binance_exchange, SUPPORTED_SYMBOLS
        )
        app.state.stop_floor_task = asyncio.create_task(stop_floor.run())

        _reconciliation_enabled = _te_settings.position_reconciliation_enabled
        _real_trading_active = not _te_settings.simulation_enabled
        if _te_settings.position_reconciliation_requires_live_only:
            _should_start_reconciler = _reconciliation_enabled and _real_trading_active
        else:
            _should_start_reconciler = _reconciliation_enabled

        if _should_start_reconciler:
            # #445: optionally attach the exchange-authoritative naked-position
            # remediator. Default mode "off" preserves read-only FR65 behavior.
            _remediator = None
            try:
                from tradeengine.naked_position_remediator import (
                    NakedPositionRemediator,
                )

                _remediator = NakedPositionRemediator(
                    exchange=binance_exchange,
                    position_manager=dispatcher.position_manager,
                    close_position=dispatcher.close_position_with_cleanup,
                    # Settings stores the mode as a free-form str; the
                    # remediator's _coerce_mode() validates/normalizes it (and
                    # falls back to "off" on garbage), so passing str is safe.
                    mode=_te_settings.naked_position_remediation_mode,  # type: ignore[arg-type]
                    flatten_grace_sec=_te_settings.naked_position_flatten_grace_sec,
                    fallback_sl_pct=_te_settings.naked_position_fallback_sl_pct,
                    fallback_tp_pct=_te_settings.naked_position_fallback_tp_pct,
                    # Pass the safety floor so the remediator widens any
                    # too-tight stored SL out to a placeable distance instead
                    # of re-arming with a guaranteed-to-fail price (#second-wave
                    # OCO-orphan: 2.4% strategy SL vs 6% floor deadlock).
                    min_sl_distance_pct=_te_settings.te_min_sl_distance_pct,
                    floor_provider=lambda symbol: stop_floor.floor(symbol).pct,
                    # #560: bound consecutive re-arm failures per position
                    # before backing off instead of retrying every cycle.
                    max_consecutive_arm_failures=(
                        _te_settings.naked_position_max_consecutive_arm_failures
                    ),
                    arm_backoff_cooldown_sec=(
                        _te_settings.naked_position_arm_backoff_cooldown_sec
                    ),
                    # #607: bound how often arm_only re-fires the malformed-
                    # position CRITICAL alert instead of firing once per
                    # episode and going silent for the rest of its lifetime.
                    malformed_realert_interval_sec=(
                        _te_settings.naked_position_malformed_realert_interval_sec
                    ),
                )
            except Exception:
                logger.exception(
                    "Failed to construct NakedPositionRemediator — "
                    "continuing with read-only reconciler"
                )
                _remediator = None

            # #592: ghost-position write path (local-journal-only; never
            # touches the exchange — see GhostPositionRemediator docstring).
            from tradeengine.ghost_position_remediator import GhostPositionRemediator

            _ghost_remediator = GhostPositionRemediator(
                position_manager=dispatcher.position_manager,
                mode=_te_settings.ghost_position_remediation_mode,  # type: ignore[arg-type]
            )

            # #592 ROOT CAUSE FIX: `store=` was never wired here, so the AC1
            # (446-B) REST self-heal at the end of reconcile_once() — which
            # overwrites the ExchangeTruthStore with THIS cycle's fresh
            # Binance REST snapshot every ~60s — was dead code. The store
            # (dispatcher.position_manager.exchange_truth_store, injected
            # from dispatcher.user_data_consumer.store during
            # dispatcher.initialize() above) only ever self-corrected on a
            # WebSocket reconnect/reseed or a live ACCOUNT_UPDATE event.
            # A single missed/late close event for a position therefore left
            # the store — and therefore get_positions()/`/positions` when
            # TE_EXCHANGE_TRUTH_STORE_ENABLED=on — permanently stale until
            # the next reconnect, which is the mechanism behind the
            # ghost:LTCUSDT:LONG + raw_journal_count_mismatch:ALL:ALL
            # divergences reported in #592 (25 consecutive cycles, ~9h pod
            # uptime, no reconnect in that window).
            _truth_store = (
                dispatcher.user_data_consumer.store
                if dispatcher.user_data_consumer is not None
                else None
            )

            _reconciler = PositionReconciler(
                exchange=binance_exchange,
                position_manager=dispatcher.position_manager,
                interval_seconds=_te_settings.position_reconciliation_interval_seconds,
                remediator=_remediator,
                store=_truth_store,
                ghost_remediator=_ghost_remediator,
                # #609: wire the live consumer so PositionReconciler can use
                # missed-update evidence to trigger an actual forced reconnect
                # instead of treating event silence as a fault — see
                # PositionReconciler._maybe_force_stream_reconnect().
                stream_consumer=dispatcher.user_data_consumer,
                row_reconciler=OpenRowReconciler(
                    dispatcher.position_manager,
                    mode=_te_settings.te_open_row_reconcile_mode,
                    grace_seconds=_te_settings.te_open_row_reconcile_grace_seconds,
                    confirm_passes=_te_settings.te_open_row_reconcile_confirm_passes,
                    max_excess_quantity=(
                        _te_settings.te_open_row_reconcile_max_excess_quantity
                    ),
                    max_excess_ratio=_te_settings.te_open_row_reconcile_max_excess_ratio,
                    # #831: closing fills (userTrades, read-only) for the closes it books.
                    fills_fetcher=binance_exchange.fetch_user_trades_since,
                ),
            )
            await _reconciler.start()
            app.state.position_reconciler = _reconciler
            app.state.naked_position_remediator = _remediator
            app.state.ghost_position_remediator = _ghost_remediator

            # #500: surface the EFFECTIVE remediation mode prominently and
            # export it as a metric so operators can alert when the watchdog
            # is detection-only. Use the remediator's coerced .mode (falls
            # back to "off" on a garbage env) rather than the raw setting so
            # the log/metric reflect reality. A fresh deploy with an unset
            # TE_NAKED_POSITION_REMEDIATION_MODE now defaults to "dry_run".
            _effective_mode = (
                _remediator.mode
                if _remediator is not None
                else _te_settings.naked_position_remediation_mode
            )
            from tradeengine.metrics import (
                set_naked_position_remediation_mode,
                set_position_reconciler_running,
            )

            set_naked_position_remediation_mode(_effective_mode)
            # #540: reconciler is running — clear the skip-while-live alert.
            set_position_reconciler_running(True, skipped_while_live=False)
            logger.info(
                "✅ Position reconciler started (interval=%ss, "
                "naked_remediation_mode=%s, simulation_enabled=%s)",
                _te_settings.position_reconciliation_interval_seconds,
                _effective_mode,
                _te_settings.simulation_enabled,
            )
            if str(_effective_mode).lower() == "off":
                # Detection-only: watchdog will count naked positions but never
                # re-arm or flatten. This should never happen on a default
                # deploy after #500 — flag it loudly for the operator.
                logger.warning(
                    "⚠️ Naked-position remediation mode is 'off' — the watchdog "
                    "DETECTS naked positions but takes NO corrective action "
                    "(no re-arm, no flatten). Set "
                    "TE_NAKED_POSITION_REMEDIATION_MODE to dry_run/arm_only/"
                    "arm_or_flatten to enable enforcement (#500)."
                )
        else:
            # #540 AC4: the reconciler is skipped. If real trading is active
            # (simulation disabled) this is a dangerous misconfiguration — a
            # naked position can go un-remediated. Surface it loudly and mark
            # the alertable metric so it is never silent again. The only way
            # to reach here with real trading active is the opt-in legacy
            # `position_reconciliation_requires_live_only=True` path combined
            # with reconciliation being disabled, or reconciliation disabled
            # outright.
            from tradeengine.metrics import set_position_reconciler_running

            _skipped_while_live = _real_trading_active and _reconciliation_enabled
            set_position_reconciler_running(
                False, skipped_while_live=_skipped_while_live
            )
            if _skipped_while_live:
                logger.warning(
                    "🚨 Position reconciler SKIPPED while real trading is "
                    "ENABLED (simulation_enabled=False) — naked positions will "
                    "NOT be remediated. This is the #540 misconfiguration. "
                    "Review position_reconciliation_requires_live_only=%s and "
                    "position_reconciliation_enabled=%s.",
                    _te_settings.position_reconciliation_requires_live_only,
                    _te_settings.position_reconciliation_enabled,
                )
            else:
                logger.info(
                    "⚠️ Position reconciler disabled (simulation=%s, enabled=%s, "
                    "requires_live_only=%s)",
                    _te_settings.simulation_enabled,
                    _te_settings.position_reconciliation_enabled,
                    _te_settings.position_reconciliation_requires_live_only,
                )

        # Equity peak and drawdown from it (petrosa_k8s#1239, rule 5): sampled every minute
        from tradeengine.services.data_manager_client import DataManagerClient

        equity_peak_tracker.configure(
            DataManagerClient()._client, binance_exchange, dispatcher.position_manager
        )
        app.state.equity_peak_task = asyncio.create_task(equity_peak_tracker.run())
        # Commission rate per symbol, read at startup and then daily (petrosa_k8s#1239, rule 16)
        from shared.constants import SUPPORTED_SYMBOLS

        commission_rates.configure(binance_exchange, SUPPORTED_SYMBOLS)
        app.state.commission_task = asyncio.create_task(commission_rates.run())

        # Initialize and start NATS consumer
        logger.info("Initializing NATS consumer...")
        from tradeengine.consumer import signal_consumer

        # Pass the dispatcher with configured exchange to the consumer
        consumer_initialized = await signal_consumer.initialize(dispatcher=dispatcher)
        if consumer_initialized:
            logger.info("✅ NATS consumer initialized successfully with exchange")
            # Start consumer in background task and keep strong reference
            consumer_task = asyncio.create_task(signal_consumer.start_consuming())
            # Store reference in app state to prevent garbage collection
            app.state.consumer_task = consumer_task

            # Add error callback to detect if task fails
            def task_done_callback(task: asyncio.Task) -> None:  # type: ignore[type-arg]
                try:
                    task.result()  # This will raise any exception that occurred
                except nats.errors.ConnectionClosedError as e:
                    logger.error(
                        f"❌ NATS consumer connection closed: {e}", exc_info=True
                    )
                    logger.info("Reconnecting NATS consumer...")
                    # nc is already None after stop_consuming() reset it; belt-and-suspenders
                    signal_consumer.nc = None
                    try:
                        new_task = asyncio.create_task(
                            signal_consumer.start_consuming()
                        )
                        app.state.consumer_task = new_task
                        new_task.add_done_callback(task_done_callback)
                        logger.info("✅ NATS consumer reconnect+restart scheduled")
                    except Exception as restart_error:
                        logger.error(
                            f"❌ Failed to restart NATS consumer: {restart_error}"
                        )
                except Exception as e:
                    logger.error(f"❌ NATS consumer task failed: {e}", exc_info=True)
                    # Try to restart the consumer on failure
                    logger.info("Attempting to restart NATS consumer...")
                    try:
                        new_task = asyncio.create_task(
                            signal_consumer.start_consuming()
                        )
                        app.state.consumer_task = new_task
                        new_task.add_done_callback(task_done_callback)
                        logger.info("✅ NATS consumer restarted successfully")
                    except Exception as restart_error:
                        logger.error(
                            f"❌ Failed to restart NATS consumer: {restart_error}"
                        )

            consumer_task.add_done_callback(task_done_callback)
            logger.info(
                "✅ NATS consumer started in background with monitoring and auto-restart"
            )
        else:
            logger.warning("⚠️ NATS consumer not initialized (likely disabled)")

        # Start health evaluator (publishes evaluator.tradeengine.verdict).
        # Read-only over existing Prometheus metrics. Guarded so an older
        # petrosa-otel that lacks the evaluators framework degrades gracefully.
        try:
            from tradeengine.evaluators import build_tradeengine_health_evaluator

            _evaluator = build_tradeengine_health_evaluator(
                nats_servers=_te_settings.nats_servers
            )
            if _evaluator is not None:
                await _evaluator.start()
                app.state.health_evaluator = _evaluator
                logger.info("✅ Health evaluator started")
        except ImportError:
            logger.warning(
                "petrosa_otel.evaluators unavailable; health evaluator disabled"
            )

        logger.info("Trading engine startup completed successfully")

    except Exception as e:
        logger.error(f"CRITICAL: Startup failed - {e}")
        logger.error("Service will continue with limited functionality")
        startup_success = False

    # No need to ensure handler attachment - dictConfig handles it automatically
    if not startup_success:
        logger.error("Service started with errors")

    yield

    # Shutdown
    logger.info("Shutting down Petrosa Trading Engine...")
    try:
        # Flush telemetry first
        if flush_telemetry:
            flush_telemetry()
            logger.info("✅ Telemetry flushed")

        from tradeengine.consumer import signal_consumer

        if signal_consumer.running:
            logger.info("Stopping NATS consumer...")
            await signal_consumer.stop_consuming()
            logger.info("✅ NATS consumer stopped")

        # Cancel consumer task if it exists
        if consumer_task and not consumer_task.done():
            logger.info("Cancelling NATS consumer task...")
            consumer_task.cancel()
            try:
                await consumer_task
            except asyncio.CancelledError:
                logger.info("NATS consumer task cancelled successfully")

        if hasattr(app.state, "equity_peak_task"):
            app.state.equity_peak_task.cancel()
            try:
                await app.state.equity_peak_task
            except asyncio.CancelledError:
                pass
        if hasattr(app.state, "stop_floor_task"):
            app.state.stop_floor_task.cancel()
            try:
                await app.state.stop_floor_task
            except asyncio.CancelledError:
                pass
        if hasattr(app.state, "commission_task"):
            app.state.commission_task.cancel()
            try:
                await app.state.commission_task
            except asyncio.CancelledError:
                pass
        if hasattr(app.state, "risk_inputs_task"):
            app.state.risk_inputs_task.cancel()
            try:
                await app.state.risk_inputs_task
            except asyncio.CancelledError:
                pass

        # Stop health evaluator
        if hasattr(app.state, "health_evaluator"):
            await app.state.health_evaluator.stop()
            logger.info("✅ Health evaluator stopped")

        # Stop position reconciler
        if hasattr(app.state, "position_reconciler"):
            await app.state.position_reconciler.stop()
            logger.info("✅ Position reconciler stopped")

        # Stop position persist-retry queue (#596)
        if hasattr(app.state, "persist_retry_queue"):
            app.state.persist_retry_queue.stop()
            logger.info("✅ Position persist-retry queue stopped")

        # Cancel Binance ping loop before closing exchange
        await binance_exchange.stop_ping_loop()

        await binance_exchange.close()
        await simulator_exchange.close()
        await dispatcher.close()

        # Stop trading configuration manager
        if hasattr(app.state, "trading_config_manager"):
            logger.info("Stopping trading configuration manager...")
            await app.state.trading_config_manager.stop()
            logger.info("✅ Trading configuration manager stopped")

        logger.info("Trading engine shutdown completed")
    except Exception as e:
        logger.error(f"Shutdown error: {e}")
    logger.info("Petrosa Trading Engine shut down complete")


# Initialize FastAPI app
app = FastAPI(
    title="Petrosa Trading Engine API",
    description=(
        "Advanced cryptocurrency trading engine with multi-strategy signal aggregation"
    ),
    version=os.getenv("SERVICE_VERSION", "1.2.13"),
    lifespan=lifespan,
)

# Register configuration rate limit middleware
if config_rate_limit_middleware:
    app.middleware("http")(config_rate_limit_middleware)
    logger.info("✅ Configuration rate limit middleware registered")

# Include configuration API routes
app.include_router(config_router)

# Include filter API routes
app.include_router(filter_router)

# #833: read-only account fills/orders for data-manager's ground truth
app.include_router(exchange_history_router)

# Initialize components
settings = Settings()
binance_exchange = BinanceFuturesExchange()
set_history_exchange(binance_exchange)
simulator_exchange = SimulatorExchange()
dispatcher = Dispatcher(exchange=binance_exchange)

logger = logging.getLogger(__name__)


def _get_positions_source() -> str:
    """Return the source represented by the dispatcher position accessor."""
    source_getter = getattr(dispatcher.position_manager, "get_positions_source", None)
    if callable(source_getter):
        source = source_getter()
        if isinstance(source, str):
            return source
    return (
        "exchange"
        if TE_EXCHANGE_TRUTH_STORE_ENABLED == "on"
        and getattr(dispatcher.position_manager, "exchange_truth_store", None)
        is not None
        else "local"
    )


class HealthResponse(BaseModel):
    """Health check response model"""

    status: str
    version: str
    timestamp: str
    components: dict[str, Any]


class AccountResponse(BaseModel):
    """Account information response model"""

    account_type: str
    balances: dict[str, Any]
    total_balance_usdt: float
    positions: dict[str, Any]
    positions_source: str
    pnl: dict[str, Any]
    risk_metrics: dict[str, Any]


class TradeRequest(BaseModel):
    """Enhanced trade request model supporting all order types"""

    signals: list[Signal]
    conflict_resolution: str = "strongest_wins"
    timeframe_resolution: str = "higher_timeframe_wins"
    risk_management: bool = True
    audit_logging: bool = True


class TradeResponse(BaseModel):
    """Trade response model"""

    status: str
    orders: list[dict[str, Any]]
    signals_processed: int
    conflicts_resolved: int
    audit_logs: list[dict[str, Any]]


@app.get("/")
async def root() -> dict[str, Any]:
    """Health check endpoint"""
    return {
        "service": "Petrosa Trading Engine",
        "version": os.getenv("SERVICE_VERSION", "1.2.13"),
        "status": "running",
        "environment": settings.environment,
        # CIO sends a position id in exit_now only when this is advertised (petrosa-tradeengine#1001).
        "capabilities": ["exit_now_by_position_id"],
        "features": [
            "Multi-strategy signal aggregation",
            "Deterministic rule-based processing",
            "ML light model support",
            "LLM reasoning support",
            "Advanced order types",
            "Risk management",
            "Position tracking",
        ],
    }


@app.get("/health", response_model=HealthResponse)
async def health_check() -> HealthResponse:
    """Comprehensive health check endpoint with distributed state info"""
    try:
        # Check component health
        components = {
            "dispatcher": await dispatcher.health_check(),
            "binance_exchange": await binance_exchange.health_check(),
            "simulator_exchange": await simulator_exchange.health_check(),
            "audit_logger": audit_logger.health(),
            "manual_halt": manual_halt_state(),
        }

        # Determine overall status
        all_healthy = all(
            comp.get("status", "unknown") == "healthy"
            for comp in components.values()
            if isinstance(comp, dict)
        )

        return HealthResponse(
            status="healthy" if all_healthy else "degraded",
            version=os.getenv("SERVICE_VERSION", "1.2.13"),
            timestamp=datetime.now(UTC).isoformat(),
            components=components,
        )
    except Exception as e:
        logger.error(f"Health check error: {e}")
        raise HTTPException(status_code=500, detail=f"Health check failed: {e}")


@app.get("/healthz/envelopes")
async def healthz_envelopes() -> dict[str, Any]:
    """AC3.f of P4.6 (#421): surface the envelope-version-in-use per strategy.

    Returns the cached envelope state from the local EnvelopeFetcher so
    operators can confirm cross-service parity with cio's matching
    ``/healthz/envelopes`` surface. Each entry includes envelope_id,
    version, source, cache age, and freshness flag.

    When the fetcher is not configured (no data-manager URL set), returns
    ``{"configured": false, "envelopes": {}}`` — the FR30 comparator falls
    back to the legacy stub in that case.
    """
    from tradeengine.services.envelope_fetcher import get_envelope_fetcher

    fetcher = get_envelope_fetcher()
    if fetcher is None:
        return {
            "configured": False,
            "envelopes": {},
            "timestamp": datetime.now(UTC).isoformat(),
        }
    return {
        "configured": True,
        "envelopes": fetcher.cache_snapshot(),
        "timestamp": datetime.now(UTC).isoformat(),
    }


@app.get("/distributed-state")
async def get_distributed_state() -> dict[str, Any]:
    """Get distributed state information"""
    try:
        from shared.distributed_lock import distributed_lock_manager

        leader_info = await distributed_lock_manager.get_leader_info()
        position_manager_health = await dispatcher.position_manager.health_check()

        return {
            "status": "success",
            "data": {
                "leader_info": leader_info,
                "position_manager": position_manager_health,
                "pod_id": distributed_lock_manager.pod_id,
                "is_leader": distributed_lock_manager.is_leader,
                "store_reachable": position_manager_health.get(
                    "store_reachable", False
                ),
            },
            "timestamp": datetime.now(UTC).isoformat() + "Z",
        }
    except Exception as err:
        logger.error(f"Error getting distributed state: {err}")
        raise HTTPException(status_code=500, detail="Failed to get distributed state")


@app.get("/ready")
async def readiness_check() -> dict[str, Any]:
    """Readiness probe for Kubernetes.

    Checks all critical components concurrently and returns detailed
    error information if any component is not healthy.
    """
    try:
        # AC2 (#451): Gate readiness on boot probe result
        _probe_result = getattr(app.state, "dm_boot_probe_result", None)
        if _probe_result is not None and not _probe_result.success:
            raise HTTPException(
                status_code=503,
                detail=f"DataManager boot probe failed: {_probe_result.failure_mode}",
            )

        # Timeout aligned with Binance ping sentinel (_PING_TTL=30s)
        # Using 5.0s to allow for network latency while staying well under 30s
        _TIMEOUT = 5.0

        async def check_component(name: str, coro: Any) -> tuple[str, dict[str, Any]]:
            """Check a single component with timeout and error handling."""
            try:
                result = await asyncio.wait_for(coro, timeout=_TIMEOUT)
                if result.get("status") == "healthy":
                    return name, {"status": "healthy"}
                return name, {"status": "unhealthy", "detail": result}
            except TimeoutError:
                return name, {
                    "status": "timeout",
                    "detail": f"Component {name} timed out after {_TIMEOUT}s",
                }
            except Exception as e:
                return name, {
                    "status": "error",
                    "detail": f"Component {name} error: {e!s}",
                }

        # Run all component checks concurrently
        results = await asyncio.gather(
            check_component("dispatcher", dispatcher.health_check()),
            check_component("binance", binance_exchange.health_check()),
            check_component("simulator", simulator_exchange.health_check()),
        )

        # Convert to dict for easy lookup
        component_status = {name: status for name, status in results}

        # Check if all components are healthy
        all_healthy = all(
            status.get("status") == "healthy" for status in component_status.values()
        )

        if all_healthy:
            return {"status": "ready", "components": component_status}

        # Build detailed error message with component details
        failed_components = {
            name: status
            for name, status in component_status.items()
            if status.get("status") != "healthy"
        }

        error_details = []
        for name, status in failed_components.items():
            detail = status.get("detail", status.get("status", "unknown"))
            error_details.append(f"{name}: {detail}")

        error_msg = "; ".join(error_details)
        logger.error(f"Readiness check failed: {error_msg}")
        raise HTTPException(
            status_code=503, detail=f"Components not ready: {error_msg}"
        )

    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Readiness check unexpected error: {e}")
        raise HTTPException(status_code=503, detail=f"Not ready: {e!s}")


@app.get("/live")
async def liveness_check() -> dict[str, Any]:
    """Liveness probe for Kubernetes"""
    try:
        # Simple liveness check
        return {"status": "alive", "timestamp": datetime.now(UTC).isoformat()}
    except Exception as e:
        logger.error(f"Liveness check error: {e}")
        raise HTTPException(status_code=500, detail=f"Not alive: {e}")


@app.post("/trade", response_model=TradeResponse)
async def process_trade(
    request: TradeRequest, background_tasks: BackgroundTasks
) -> TradeResponse:
    """Process trading signals with distributed state management"""
    with tracer.start_as_current_span("api.process_trade") as span:
        try:
            # Add business context attributes to span
            span.set_attribute("request.signal_count", len(request.signals))
            span.set_attribute("request.audit_logging", request.audit_logging)

            # Get distributed state info
            from shared.distributed_lock import distributed_lock_manager

            leader_info = await distributed_lock_manager.get_leader_info()

            # Process signals
            orders = []
            signals_processed = 0
            conflicts_resolved = 0
            audit_logs = []
            if not request.signals:
                dispatcher.trading_idle.tick("no_signals")

            for signal in request.signals:
                try:
                    # Create span for API signal processing
                    with tracer.start_as_current_span(
                        "api.process_trade_signal"
                    ) as signal_span:
                        # Add business context attributes to span
                        signal_span.set_attribute("signal.symbol", signal.symbol)
                        signal_span.set_attribute("signal.timeframe", signal.timeframe)
                        signal_span.set_attribute("signal.action", signal.action)
                        signal_span.set_attribute(
                            "signal.type",
                            (
                                signal.signal_type.value
                                if signal.signal_type
                                else signal.action
                            ),
                        )
                        signal_span.set_attribute(
                            "signal.strength",
                            (
                                signal.strength.value
                                if hasattr(signal.strength, "value")
                                else str(signal.strength)
                            ),
                        )
                        signal_span.set_attribute(
                            "signal.confidence", signal.confidence
                        )
                        signal_span.set_attribute("strategy.id", signal.strategy_id)
                        signal_span.set_attribute("strategy.name", signal.strategy)

                        # Process signal with distributed consensus
                        result = await dispatcher.dispatch(signal)

                        # Update span with result
                        signal_span.set_attribute(
                            "signal.processed",
                            result.get("status") in ("success", "executed"),
                        )
                        signal_span.set_status(trace.Status(trace.StatusCode.OK))

                        if result.get("status") == "executed":
                            signals_processed += 1
                            if result.get("conflicts_resolved"):
                                conflicts_resolved += result["conflicts_resolved"]

                            # Add order info
                            if "execution_result" in result:
                                orders.append(
                                    {
                                        "signal": signal.model_dump(),
                                        "result": result["execution_result"],
                                        "distributed_state": {
                                            "pod_id": distributed_lock_manager.pod_id,
                                            "is_leader": distributed_lock_manager.is_leader,
                                            "leader_info": leader_info,
                                        },
                                    }
                                )

                        # Log for audit
                        if request.audit_logging and audit_logger.enabled:
                            audit_logs.append(
                                {
                                    "signal": signal.model_dump(),
                                    "result": result,
                                    "timestamp": datetime.now(UTC).isoformat(),
                                }
                            )

                except Exception as e:
                    logger.error(f"Error processing signal: {e}")
                    orders.append(
                        {
                            "signal": signal.model_dump(),
                            "error": str(e),
                            "distributed_state": {
                                "pod_id": distributed_lock_manager.pod_id,
                                "is_leader": distributed_lock_manager.is_leader,
                                "leader_info": leader_info,
                            },
                        }
                    )

            span.set_attribute("signals.processed_count", signals_processed)
            span.set_attribute("conflicts.resolved_count", conflicts_resolved)
            span.set_status(trace.Status(trace.StatusCode.OK))
            return TradeResponse(
                status="success",
                orders=orders,
                signals_processed=signals_processed,
                conflicts_resolved=conflicts_resolved,
                audit_logs=audit_logs,
            )

        except Exception as e:
            logger.error(f"Trade processing error: {e}")
            span.set_status(trace.Status(trace.StatusCode.ERROR, str(e)))
            span.record_exception(e)
            raise HTTPException(status_code=500, detail=f"Trade processing failed: {e}")


@app.post("/trade/signal")
async def process_single_signal(signal: Signal) -> dict[str, Any]:
    """Process a single trading signal"""
    with tracer.start_as_current_span("api.process_single_signal") as span:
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

        try:
            result = await dispatcher.dispatch(signal)
            span.set_attribute(
                "signal.processed", result.get("status") in ("success", "executed")
            )
            span.set_status(trace.Status(trace.StatusCode.OK))
            return {
                "status": "success",
                "signal": signal.model_dump(),
                "result": result,
                "timestamp": datetime.now(UTC).isoformat(),
            }
        except Exception as e:
            logger.error(f"Single signal processing error: {e}")
            span.set_status(trace.Status(trace.StatusCode.ERROR, str(e)))
            span.record_exception(e)
            raise HTTPException(
                status_code=500, detail=f"Signal processing failed: {e}"
            )


@app.post("/order")
async def place_advanced_order(order: TradeOrder) -> dict[str, Any]:
    """Place an advanced order with specific parameters"""
    with tracer.start_as_current_span("api.place_advanced_order") as span:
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

        try:
            # Process the order through the dispatcher
            result = await dispatcher.execute_order(order)
            span.set_attribute("order.status", str(result.get("status", "unknown")))
            if result.get("order_id"):
                span.set_attribute("order.exchange_id", str(result.get("order_id")))
            span.set_status(trace.Status(trace.StatusCode.OK))
            return {
                "status": "success",
                "order": order.model_dump(),
                "result": result,
                "timestamp": datetime.now(UTC).isoformat(),
            }
        except Exception as e:
            logger.error(f"Advanced order placement error: {e}")
            span.set_status(trace.Status(trace.StatusCode.ERROR, str(e)))
            span.record_exception(e)
            raise HTTPException(status_code=500, detail=f"Order placement failed: {e}")


@app.get("/account", response_model=AccountResponse)
async def get_account_info() -> AccountResponse:
    """Get comprehensive account information"""
    try:
        # Get account info from both exchanges
        binance_account = await binance_exchange.get_account_info()
        simulator_account = await simulator_exchange.get_account_info()

        # Combine account information with source separation
        combined_balances: dict[str, Any] = {
            "binance": {},
            "simulator": {},
            "combined": {},
        }
        authoritative_positions = dispatcher.position_manager.get_positions()
        combined_positions: dict[str, Any] = {}
        for key, position in authoritative_positions.items():
            symbol = position.get("symbol") or (
                key[0] if isinstance(key, tuple) else str(key)
            )
            side = position.get("position_side") or (
                key[1] if isinstance(key, tuple) and len(key) > 1 else "BOTH"
            )
            combined_positions[f"{symbol}:{side}"] = position
        combined_pnl: dict[str, Any] = {}

        def safe_float(val: Any, default: float = 0.0) -> float:
            try:
                return float(val) if val is not None else default
            except (ValueError, TypeError):
                return default

        # Merge binance data (Futures)
        if binance_account:
            # Binance futures uses 'assets' instead of 'balances'
            binance_assets = binance_account.get("assets", [])

            if isinstance(binance_assets, list) and binance_assets:
                for asset in binance_assets:
                    if isinstance(asset, dict) and "asset" in asset:
                        asset_name = asset["asset"]
                        # Map futures fields to standard balance format for backwards compatibility
                        mapped_balance = {
                            "asset": asset_name,
                            "free": safe_float(asset.get("availableBalance")),
                            "locked": safe_float(
                                asset.get("initialMargin")
                            ),  # Using initialMargin as locked proxy
                            "wallet_balance": safe_float(asset.get("walletBalance")),
                            "unrealized_profit": safe_float(
                                asset.get("unrealizedProfit")
                            ),
                            "margin_balance": safe_float(asset.get("marginBalance")),
                            "maint_margin": safe_float(asset.get("maintMargin")),
                        }
                        combined_balances["binance"][asset_name] = mapped_balance
                        combined_balances["combined"][asset_name] = (
                            mapped_balance.copy()
                        )
            # If the backend is mocked to return 'balances' instead of 'assets'
            elif "balances" in binance_account:
                binance_balances = binance_account.get("balances", [])
                if isinstance(binance_balances, list):
                    for balance in binance_balances:
                        if isinstance(balance, dict) and "asset" in balance:
                            asset_name = balance["asset"]
                            combined_balances["binance"][asset_name] = balance
                            combined_balances["combined"][asset_name] = balance.copy()
                elif isinstance(binance_balances, dict):
                    for asset_name, balance in binance_balances.items():
                        combined_balances["binance"][asset_name] = balance
                        combined_balances["combined"][asset_name] = balance.copy()

            combined_pnl.update(binance_account.get("pnl", {}))

        # Merge simulator data
        if simulator_account:
            simulator_balances = simulator_account.get("balances", {})
            if isinstance(simulator_balances, dict):
                for asset_name, balance in simulator_balances.items():
                    combined_balances["simulator"][asset_name] = balance
                    # Merge with combined taking care not to overwrite binance
                    if asset_name in combined_balances["combined"]:
                        # Combine free and locked
                        b_free = safe_float(
                            combined_balances["combined"][asset_name].get("free")
                        )
                        b_locked = safe_float(
                            combined_balances["combined"][asset_name].get("locked")
                        )
                        s_free = safe_float(balance.get("free"))
                        s_locked = safe_float(balance.get("locked"))

                        combined_balances["combined"][asset_name]["free"] = (
                            b_free + s_free
                        )
                        combined_balances["combined"][asset_name]["locked"] = (
                            b_locked + s_locked
                        )
                        combined_balances["combined"][asset_name]["simulator_free"] = (
                            s_free
                        )
                        combined_balances["combined"][asset_name][
                            "simulator_locked"
                        ] = s_locked
                    else:
                        combined_balances["combined"][asset_name] = balance.copy()

            combined_pnl.update(simulator_account.get("pnl", {}))

        # Calculate total USDT balance based on futures margin
        total_balance_usdt = 0.0

        # Binance wallet balance
        b_wallet = 0.0
        if "USDT" in combined_balances["binance"]:
            # wallet_balance represents the total margin balance without unrealized PnL
            if "wallet_balance" in combined_balances["binance"]["USDT"]:
                b_wallet = safe_float(
                    combined_balances["binance"]["USDT"]["wallet_balance"]
                )
            else:
                b_free = safe_float(combined_balances["binance"]["USDT"].get("free"))
                b_locked = safe_float(
                    combined_balances["binance"]["USDT"].get("locked")
                )
                b_wallet = b_free + b_locked

        # Simulator balance
        s_free = 0.0
        s_locked = 0.0
        if "USDT" in combined_balances["simulator"]:
            s_free = safe_float(combined_balances["simulator"]["USDT"].get("free"))
            s_locked = safe_float(combined_balances["simulator"]["USDT"].get("locked"))

        total_balance_usdt = b_wallet + s_free + s_locked

        # Calculate risk metrics
        total_exposure = 0.0
        for pos in combined_positions.values():
            if isinstance(pos, dict):
                try:
                    notional = float(pos.get("notional", 0))
                    total_exposure += notional
                except (ValueError, TypeError):
                    continue

        total_pnl = 0.0
        for pnl in combined_pnl.values():
            if isinstance(pnl, dict):
                try:
                    realized = float(pnl.get("realized", 0))
                    total_pnl += realized
                except (ValueError, TypeError):
                    continue

        risk_metrics = {
            "total_exposure": total_exposure,
            "open_positions": len(combined_positions),
            "total_pnl": total_pnl,
        }

        return AccountResponse(
            account_type="combined",
            balances=combined_balances,
            total_balance_usdt=total_balance_usdt,
            positions=combined_positions,
            positions_source=_get_positions_source(),
            pnl=combined_pnl,
            risk_metrics=risk_metrics,
        )

    except Exception as e:
        logger.error(f"Account info error: {e}")
        logger.error(f"Exception type: {type(e)}")
        import traceback

        logger.error(f"Traceback: {traceback.format_exc()}")
        raise HTTPException(status_code=500, detail=f"Failed to get account info: {e}")


@app.get("/price/{symbol}")
async def get_price(symbol: str) -> dict[str, Any]:
    """Get current price for a symbol"""
    try:
        # Try binance first, then simulator
        try:
            price = await binance_exchange.get_price(symbol)
            source = "binance"
        except Exception:
            price = await simulator_exchange.get_price(symbol)
            source = "simulator"

        return {
            "symbol": symbol,
            "price": price,
            "source": source,
            "timestamp": datetime.now(UTC).isoformat(),
        }
    except Exception as e:
        logger.error(f"Price fetch error for {symbol}: {e}")
        raise HTTPException(status_code=500, detail=f"Failed to get price: {e}")


@app.delete("/order/{symbol}/{order_id}")
async def cancel_order(symbol: str, order_id: str) -> dict[str, Any]:
    """Cancel an order by symbol and order ID"""
    try:
        # Try to cancel on both exchanges
        result = None
        source = None

        try:
            result = await binance_exchange.cancel_order(symbol, int(order_id))
            source = "binance"
        except Exception:
            result = await simulator_exchange.cancel_order(symbol, order_id)
            source = "simulator"

        return {
            "status": "success",
            "symbol": symbol,
            "order_id": order_id,
            "result": result,
            "source": source,
            "timestamp": datetime.now(UTC).isoformat(),
        }
    except Exception as e:
        logger.error(f"Order cancellation error: {e}")
        raise HTTPException(status_code=500, detail=f"Failed to cancel order: {e}")


@app.get("/order/{symbol}/{order_id}")
async def get_order_status(symbol: str, order_id: str) -> dict[str, Any]:
    """Get order status by symbol and order ID"""
    try:
        # Try to get status from both exchanges
        result = None
        source = None

        try:
            result = await binance_exchange.get_order_status(symbol, int(order_id))
            source = "binance"
        except Exception:
            result = await simulator_exchange.get_order_status(symbol, order_id)
            source = "simulator"

        return {
            "status": "success",
            "symbol": symbol,
            "order_id": order_id,
            "result": result,
            "source": source,
            "timestamp": datetime.now(UTC).isoformat(),
        }
    except Exception as e:
        logger.error(f"Order status error: {e}")
        raise HTTPException(status_code=500, detail=f"Failed to get order status: {e}")


@app.get("/signals/summary")
async def get_signal_summary() -> dict[str, Any]:
    """Get summary of signal processing statistics"""
    try:
        # Get signal summary from dispatcher
        summary = dispatcher.get_signal_summary()
        return {
            "status": "success",
            "summary": summary,
            "timestamp": datetime.now(UTC).isoformat(),
        }
    except Exception as e:
        logger.error(f"Signal summary error: {e}")
        raise HTTPException(
            status_code=500, detail=f"Failed to get signal summary: {e}"
        )


@app.post("/signals/strategy/{strategy_id}/weight")
async def set_strategy_weight(strategy_id: str, weight: float) -> dict[str, Any]:
    """Set weight for a specific strategy"""
    try:
        # Set strategy weight in dispatcher
        dispatcher.set_strategy_weight(strategy_id, weight)
        return {
            "status": "success",
            "strategy_id": strategy_id,
            "weight": weight,
            "timestamp": datetime.now(UTC).isoformat(),
        }
    except Exception as e:
        logger.error(f"Strategy weight error: {e}")
        raise HTTPException(
            status_code=500, detail=f"Failed to set strategy weight: {e}"
        )


@app.get("/signals/active")
async def get_active_signals(
    symbol: str | None = Query(
        None, description="Filter by trading symbol (e.g., BTCUSDT)"
    ),
    strategy_id: str | None = Query(None, description="Filter by strategy identifier"),
    timeframe: str | None = Query(
        None, description="Filter by timeframe (1m, 5m, 15m, 1h, 4h, 1d)"
    ),
    min_confidence: float | None = Query(
        None, ge=0.0, le=1.0, description="Minimum confidence threshold (0.0-1.0)"
    ),
    from_time: datetime | None = Query(
        None, alias="from", description="Start time for filtering"
    ),
    to_time: datetime | None = Query(
        None, alias="to", description="End time for filtering"
    ),
    limit: int = Query(
        50,
        ge=1,
        le=500,
        description="Maximum number of results (default: 50, max: 500)",
    ),
    offset: int = Query(0, ge=0, description="Pagination offset (default: 0)"),
) -> dict[str, Any]:
    """
    Get currently active signals with filtering and pagination support.

    Supports filtering by symbol, strategy, timeframe, confidence level, and time range.
    Results are paginated for efficient data retrieval.
    """
    try:
        # Get active signals from dispatcher
        if hasattr(dispatcher, "get_active_signals"):
            all_signals = dispatcher.get_active_signals()
        else:
            all_signals = []

        # Convert to list if needed
        if not isinstance(all_signals, list):
            all_signals = list(all_signals)

        # Apply filters
        filtered_signals = all_signals

        if symbol:
            filtered_signals = [
                s for s in filtered_signals if s.get("symbol") == symbol
            ]

        if strategy_id:
            filtered_signals = [
                s for s in filtered_signals if s.get("strategy_id") == strategy_id
            ]

        if timeframe:
            filtered_signals = [
                s for s in filtered_signals if s.get("timeframe") == timeframe
            ]

        if min_confidence is not None:
            filtered_signals = [
                s for s in filtered_signals if s.get("confidence", 0) >= min_confidence
            ]

        if from_time:
            filtered_signals = [
                s
                for s in filtered_signals
                if s.get("timestamp")
                and (
                    isinstance(s["timestamp"], datetime)
                    and s["timestamp"] >= from_time
                    or isinstance(s["timestamp"], str)
                    and parse_datetime_aware(s["timestamp"]) >= from_time
                )
            ]

        if to_time:
            filtered_signals = [
                s
                for s in filtered_signals
                if s.get("timestamp")
                and (
                    isinstance(s["timestamp"], datetime)
                    and s["timestamp"] <= to_time
                    or isinstance(s["timestamp"], str)
                    and parse_datetime_aware(s["timestamp"]) <= to_time
                )
            ]

        total_count = len(filtered_signals)

        # Apply pagination
        paginated_signals = filtered_signals[offset : offset + limit]

        return {
            "status": "success",
            "data": paginated_signals,
            "pagination": {
                "total": total_count,
                "limit": limit,
                "offset": offset,
                "page": (offset // limit) + 1,
                "pages": (total_count + limit - 1) // limit if limit > 0 else 0,
                "has_next": offset + limit < total_count,
                "has_previous": offset > 0,
            },
            "filters_applied": {
                "symbol": symbol,
                "strategy_id": strategy_id,
                "timeframe": timeframe,
                "min_confidence": min_confidence,
                "from": from_time.isoformat() if from_time else None,
                "to": to_time.isoformat() if to_time else None,
            },
            "timestamp": datetime.now(UTC).isoformat(),
        }
    except Exception as e:
        logger.error(f"Active signals error: {e}")
        raise HTTPException(
            status_code=500, detail=f"Failed to get active signals: {e}"
        )


@app.get("/state")
async def get_state(
    symbol: str = Query(..., description="Target symbol for state context"),
    side: str | None = Query(None, description="Position side (LONG, SHORT)"),
    stop_contract_version: int | None = Query(None, ge=1, le=1),
    stop_loss: float | None = Query(None, gt=0, allow_inf_nan=False),
    stop_loss_pct: float | None = Query(None, gt=0, lt=1, allow_inf_nan=False),
    reference_price: float | None = Query(None, gt=0, allow_inf_nan=False),
    timeframe: str | None = Query(None, max_length=16),
    strategy_id: str | None = Query(None, max_length=128),
) -> dict[str, Any]:
    """
    Returns real-time portfolio, risk, and environment stats for the CIO.
    Ground-truth data derived from engine authoritative state.

    ``risk_limits.max_position_size_usd`` is the value the order path enforces: the resolved trading
    config for the symbol (and side when given), or, with ``probe_mode`` on, the notional of the
    symbol's smallest valid order (``risk_limits.probe_mode`` is then true). The static settings value
    stays only when the config cannot be read.
    """
    try:
        state = dispatcher.get_cio_state(symbol)
        if stop_contract_version == 1:
            state["risk_limits"]["stop_contract"] = await stop_floor.resolve_stop(
                symbol,
                side or "",
                stop_loss=stop_loss,
                stop_loss_pct=stop_loss_pct,
                reference_price=reference_price,
                timeframe=timeframe,
                strategy_id=strategy_id,
            )
        state["drawdown"] = equity_peak_tracker.state()
        await commission_rates.ensure(symbol)
        state["commission"] = commission_rates.get(symbol)
        cap = await dispatcher.resolve_risk_cap(symbol, side)
        state["risk_limits"]["probe_mode"] = cap["probe_mode"]
        if cap.get("order_minimum") is not None:
            state["risk_limits"]["order_minimum"] = cap["order_minimum"]
        if cap["max_position_size_usd"] is not None:
            state["risk_limits"]["max_position_size_usd"] = cap["max_position_size_usd"]
        return state
    except StopNotProtectiveError as e:
        # The signal's stop is invalid input, not an engine failure: 422 lets the CIO reject the
        # signal instead of fail-safe blocking it as PORTFOLIO_CONTEXT_UNAVAILABLE (te#829).
        logger.warning(
            f"State request rejected for {symbol}: stop_not_protective side={e.side} "
            f"stop_loss={e.stop_loss} reference_price={e.reference_price} "
            f"strategy_id={strategy_id}"
        )
        raise HTTPException(
            status_code=422,
            detail={
                "error": "stop_not_protective",
                "message": str(e),
                "side": e.side,
                "stop_loss": e.stop_loss,
                "reference_price": e.reference_price,
            },
        ) from e
    except Exception as e:
        logger.error(f"Error getting state for {symbol}: {e}")
        raise HTTPException(
            status_code=500, detail=f"Failed to retrieve engine state: {e}"
        )


@app.get("/positions")
async def get_positions(
    symbol: str | None = Query(
        None, description="Filter by trading symbol (e.g., BTCUSDT)"
    ),
    side: str | None = Query(None, description="Filter by position side (LONG, SHORT)"),
    status: Literal["open", "closed", "all"] | None = Query(
        None, description="Filter by position status (open, closed, all)"
    ),
    min_size: float | None = Query(None, description="Minimum position size filter"),
    max_size: float | None = Query(None, description="Maximum position size filter"),
    min_pnl: float | None = Query(None, description="Minimum P&L filter"),
    max_pnl: float | None = Query(None, description="Maximum P&L filter"),
    limit: int = Query(
        50,
        ge=1,
        le=500,
        description="Maximum number of results (default: 50, max: 500)",
    ),
    offset: int = Query(0, ge=0, description="Pagination offset (default: 0)"),
    sort_by: str = Query(
        "created_at", description="Sort by field (symbol, size, pnl, created_at)"
    ),
    sort_order: str = Query("desc", description="Sort order (asc, desc)"),
) -> dict[str, Any]:
    """
    Get positions with filtering and pagination support.

    Supports comprehensive filtering by symbol, side, status, size range, and P&L range.
    Results are paginated and sortable.
    """
    try:
        # Get positions from position manager
        all_positions = dispatcher.position_manager.get_positions()

        # Convert to list if it's a dict
        if isinstance(all_positions, dict):
            positions_list = list(all_positions.values())
        else:
            positions_list = all_positions

        # Apply filters
        filtered_positions = positions_list

        if symbol:
            filtered_positions = [
                p for p in filtered_positions if p.get("symbol") == symbol
            ]

        if side:
            filtered_positions = [
                p for p in filtered_positions if p.get("side") == side
            ]

        if status and status != "all":
            filtered_positions = [
                p for p in filtered_positions if p.get("status") == status
            ]

        if min_size is not None:
            filtered_positions = [
                p for p in filtered_positions if p.get("size", 0) >= min_size
            ]

        if max_size is not None:
            filtered_positions = [
                p for p in filtered_positions if p.get("size", 0) <= max_size
            ]

        if min_pnl is not None:
            filtered_positions = [
                p for p in filtered_positions if p.get("pnl", 0) >= min_pnl
            ]

        if max_pnl is not None:
            filtered_positions = [
                p for p in filtered_positions if p.get("pnl", 0) <= max_pnl
            ]

        total_count = len(filtered_positions)

        # Apply sorting
        reverse = sort_order.lower() == "desc"
        try:
            filtered_positions = sorted(
                filtered_positions, key=lambda x: x.get(sort_by, 0), reverse=reverse
            )
        except (KeyError, TypeError):
            # If sort field doesn't exist, skip sorting
            pass

        # Apply pagination
        paginated_positions = filtered_positions[offset : offset + limit]

        return {
            "status": "success",
            "data": paginated_positions,
            # AC3 (#459 — 446-C): "source" reflects the accessor's authority.
            "source": _get_positions_source(),
            "pagination": {
                "total": total_count,
                "limit": limit,
                "offset": offset,
                "page": (offset // limit) + 1,
                "pages": (total_count + limit - 1) // limit if limit > 0 else 0,
                "has_next": offset + limit < total_count,
                "has_previous": offset > 0,
            },
            "filters_applied": {
                "symbol": symbol,
                "side": side,
                "status": status,
                "min_size": min_size,
                "max_size": max_size,
                "min_pnl": min_pnl,
                "max_pnl": max_pnl,
            },
            "sort": {
                "by": sort_by,
                "order": sort_order,
            },
            "timestamp": datetime.now(UTC).isoformat(),
        }
    except Exception as e:
        logger.error(f"Positions error: {e}")
        raise HTTPException(status_code=500, detail=f"Failed to get positions: {e}")


@app.get("/positions/stops-health", response_model=PositionStopsHealthResponse)
async def positions_stops_health() -> PositionStopsHealthResponse:
    return await check_position_stops(
        strategy_pos_manager=_strategy_position_manager,
        position_client=position_client,
        exchange=binance_exchange,
        event_publisher=execution_event_publisher,
        remediate=False,
    )


@app.get("/positions/{symbol}")
async def get_position(symbol: str) -> dict[str, Any]:
    """Get position for a specific symbol"""
    try:
        # Get position from position manager
        position = dispatcher.position_manager.get_position(symbol)
        return {
            "status": "success",
            "symbol": symbol,
            "position": position,
            "timestamp": datetime.now(UTC).isoformat(),
        }
    except Exception as e:
        logger.error(f"Position error for {symbol}: {e}")
        raise HTTPException(status_code=500, detail=f"Failed to get position: {e}")


@app.post("/admin/reconcile-positions")
async def force_reconcile_positions() -> dict[str, Any]:
    """#592: idempotent operator entrypoint to force an immediate
    position-reconciliation pass (including ghost-position auto-void)
    outside the periodic ~60s interval.

    Safe to call repeatedly: reconcile_once() is read-only aside from the
    ghost-remediator write path, and GhostPositionRemediator.remediate() is
    itself idempotent — a (symbol, side) already voided on a prior pass (or
    a clean state) produces no new audit entry and no new state mutation.
    """
    reconciler = getattr(app.state, "position_reconciler", None)
    if reconciler is None:
        raise HTTPException(
            status_code=503,
            detail=(
                "Position reconciler is not running "
                "(POSITION_RECONCILIATION_ENABLED=false or not yet started)"
            ),
        )
    try:
        divergences = await reconciler.reconcile_once()
    except Exception as e:
        logger.error(f"Force-reconcile error: {e}")
        raise HTTPException(
            status_code=500, detail=f"Failed to force reconcile: {e}"
        ) from e

    return {
        "status": "success",
        "verdict": reconciler.last_verdict,
        "divergence_count": len(divergences),
        "divergences": divergences,
        "timestamp": datetime.now(UTC).isoformat(),
    }


@app.post("/admin/strategy-positions/rebase")
async def rebase_strategy_positions(
    dry_run: bool = Query(True, description="Plan only (default); false applies"),
    max_closures: int = Query(2000, ge=0, le=10000),
    run_id: str | None = Query(None, description="Defaults to a timestamped id"),
) -> dict[str, Any]:
    """#837: one-shot, ledger-only re-base of persisted open strategy rows onto the exchange's positions.

    Dry run by default. Applying writes only strategy-row updates through data-manager, each audited in
    ``strategy_metadata.reconcile_rebase`` (undo with ``/admin/strategy-positions/rebase/rollback``). No order
    is placed, cancelled or amended.
    """
    from decimal import Decimal

    from shared.mysql_client import position_client as strategy_store
    from tradeengine.strategy_position_rebase import OPEN_STATUSES, run_rebase

    store = getattr(_strategy_position_manager, "exchange_truth_store", None)
    if store is None or not getattr(store, "is_ready", False):
        raise HTTPException(status_code=503, detail="exchange truth store not ready")
    exchange_quantities = {
        key: Decimal(str(abs(snap.quantity)))
        for key, snap in store.get_positions().items()
        if snap.quantity
    }
    rows = await strategy_store.list_open_strategy_positions(tuple(OPEN_STATUSES))

    async def update_row(strategy_position_id: str, update: dict[str, Any]) -> bool:
        result = await strategy_store.update_strategy_position(
            strategy_position_id, update
        )
        return bool(result.ok)

    async def update_contribution(
        strategy_position_id: str, update: dict[str, Any]
    ) -> bool:
        result = await strategy_store.update_position_contribution(
            strategy_position_id, update
        )
        return bool(result.ok)

    return await run_rebase(
        rows=rows,
        exchange_quantities=exchange_quantities,
        update_row=update_row,
        manager=_strategy_position_manager,
        fills_fetcher=binance_exchange.fetch_user_trades_since,
        run_id=run_id or f"rebase-{datetime.now(UTC):%Y%m%dT%H%M%SZ}",
        dry_run=dry_run,
        max_closures=max_closures,
        list_contributions=strategy_store.list_position_contributions,
        update_contribution=update_contribution,
    )


@app.post("/admin/strategy-positions/rebase/repair-pnl")
async def repair_strategy_positions_rebase_pnl(
    run_id: str = Query(..., min_length=1),
    dry_run: bool = Query(True, description="Plan only (default); false writes"),
) -> dict[str, Any]:
    """#837 follow-up: write the realized P&L that a re-base run's attributed closures left null.

    Re-reads the closing fills (read-only userTrades) of each row the run closed as ``exchange_fills`` with a
    null P&L, and writes exit price, quantity, P&L and fees through data-manager, audited in
    ``reconcile_rebase.pnl_repair``. Ledger only: no order is placed, cancelled or amended.
    """
    from shared.mysql_client import position_client as strategy_store
    from tradeengine.strategy_position_rebase import run_pnl_repair

    rows = await strategy_store.list_strategy_positions(
        {"strategy_metadata.reconcile_rebase.run_id": run_id}
    )

    async def update_row(strategy_position_id: str, update: dict[str, Any]) -> bool:
        result = await strategy_store.update_strategy_position(
            strategy_position_id, update
        )
        return bool(result.ok)

    return await run_pnl_repair(
        rows=rows,
        update_row=update_row,
        fills_fetcher=binance_exchange.fetch_user_trades_since,
        run_id=run_id,
        dry_run=dry_run,
    )


@app.post("/admin/strategy-positions/rebase/repair-contributions")
async def repair_strategy_positions_rebase_contributions(
    run_id: str = Query(..., min_length=1),
    dry_run: bool = Query(True, description="Plan only (default); false writes"),
) -> dict[str, Any]:
    """#924: close the active contributions of rows a re-base run closed, when the run's own write missed them."""
    from shared.mysql_client import position_client as strategy_store
    from tradeengine.strategy_position_rebase import run_contribution_repair

    rows = await strategy_store.list_strategy_positions(
        {"strategy_metadata.reconcile_rebase.run_id": run_id}
    )

    async def update_contribution(
        strategy_position_id: str, update: dict[str, Any]
    ) -> bool:
        result = await strategy_store.update_position_contribution(
            strategy_position_id, update
        )
        return bool(result.ok)

    return await run_contribution_repair(
        rows=rows,
        list_contributions=strategy_store.list_position_contributions,
        update_contribution=update_contribution,
        run_id=run_id,
        dry_run=dry_run,
    )


@app.post("/admin/strategy-positions/rebase/rollback")
async def rollback_strategy_positions_rebase(
    run_id: str = Query(..., min_length=1),
    dry_run: bool = Query(True, description="Count only (default); false restores"),
) -> dict[str, Any]:
    """#837: restore every row a re-base run closed, from the rows' own audit records."""
    from shared.mysql_client import position_client as strategy_store
    from tradeengine.strategy_position_rebase import run_rollback

    rows = await strategy_store.list_strategy_positions(
        {"strategy_metadata.reconcile_rebase.run_id": run_id}
    )

    async def update_row(strategy_position_id: str, update: dict[str, Any]) -> bool:
        result = await strategy_store.update_strategy_position(
            strategy_position_id, update
        )
        return bool(result.ok)

    async def update_contribution(
        strategy_position_id: str, update: dict[str, Any]
    ) -> bool:
        result = await strategy_store.update_position_contribution(
            strategy_position_id, update
        )
        return bool(result.ok)

    async def restore_contribution(
        strategy_position_id: str, close_reason: str, snapshot: dict[str, Any]
    ) -> bool:
        result = await strategy_store.restore_position_contribution(
            strategy_position_id, close_reason, snapshot
        )
        return bool(result.ok)

    return await run_rollback(
        rows=rows,
        update_row=update_row,
        run_id=run_id,
        dry_run=dry_run,
        list_contributions=strategy_store.list_position_contributions,
        update_contribution=update_contribution,
        restore_contribution=restore_contribution,
    )


@app.get("/orders")
async def get_orders(
    symbol: str | None = Query(
        None, description="Filter by trading symbol (e.g., BTCUSDT)"
    ),
    status: str | None = Query(
        None, description="Filter by order status (pending, filled, cancelled, failed)"
    ),
    side: str | None = Query(None, description="Filter by order side (buy, sell)"),
    type: str | None = Query(
        None, description="Filter by order type (market, limit, stop)"
    ),
    from_time: datetime | None = Query(
        None, alias="from", description="Start time for filtering"
    ),
    to_time: datetime | None = Query(
        None, alias="to", description="End time for filtering"
    ),
    limit: int = Query(
        50,
        ge=1,
        le=500,
        description="Maximum number of results (default: 50, max: 500)",
    ),
    offset: int = Query(0, ge=0, description="Pagination offset (default: 0)"),
    sort_by: str = Query(
        "created_at",
        description="Sort by field (created_at, updated_at, symbol, status)",
    ),
    sort_order: str = Query("desc", description="Sort order (asc, desc)"),
) -> dict[str, Any]:
    """
    Get orders with filtering and pagination support.

    Supports comprehensive filtering by symbol, status, side, type, and time range.
    Results are paginated and sortable.
    """
    try:
        # Note: This is a placeholder implementation. In production, you would:
        # 1. Query order history from position manager or database
        # 2. Apply filters (symbol, status, side, type, time range)
        # 3. Sort by specified field and order
        # 4. Apply pagination (offset and limit)

        # Placeholder: Return empty list until order history is implemented
        all_orders_list: list[dict[str, Any]] = []

        # Apply filters here (when order history is implemented)
        filtered_orders = all_orders_list
        total_count = len(filtered_orders)

        # Apply sorting and pagination
        # filtered_orders = apply_sorting(filtered_orders, sort_by, sort_order)
        paginated_orders = filtered_orders[offset : offset + limit]

        return {
            "status": "success",
            "data": paginated_orders,
            "pagination": {
                "total": total_count,
                "limit": limit,
                "offset": offset,
                "page": (offset // limit) + 1,
                "pages": (total_count + limit - 1) // limit,
                "has_next": offset + limit < total_count,
                "has_previous": offset > 0,
            },
            "filters_applied": {
                "symbol": symbol,
                "status": status,
                "side": side,
                "type": type,
                "from": from_time.isoformat() if from_time else None,
                "to": to_time.isoformat() if to_time else None,
            },
            "sort": {
                "by": sort_by,
                "order": sort_order,
            },
            "timestamp": datetime.now(UTC).isoformat(),
        }
    except Exception as e:
        logger.error(f"Orders error: {e}")
        raise HTTPException(status_code=500, detail=f"Failed to get orders: {e}")


@app.get("/orders/{order_id}")
async def get_order(order_id: str) -> dict[str, Any]:
    """Get order by ID"""
    try:
        # Try to get order from both exchanges
        result = None
        source = None

        try:
            result = await binance_exchange.get_order_status("BTCUSDT", int(order_id))
            source = "binance"
        except Exception:
            result = await simulator_exchange.get_order_status("BTCUSDT", order_id)
            source = "simulator"

        return {
            "status": "success",
            "order_id": order_id,
            "result": result,
            "source": source,
            "timestamp": datetime.now(UTC).isoformat(),
        }
    except Exception as e:
        logger.error(f"Order error: {e}")
        raise HTTPException(status_code=500, detail=f"Failed to get order: {e}")


@app.delete("/orders/{order_id}")
async def cancel_order_by_id(order_id: str) -> dict[str, Any]:
    """Cancel order by ID"""
    try:
        # Try to cancel on both exchanges
        result = None
        source = None

        try:
            result = await binance_exchange.cancel_order("BTCUSDT", int(order_id))
            source = "binance"
        except Exception:
            result = await simulator_exchange.cancel_order("BTCUSDT", order_id)
            source = "simulator"

        return {
            "status": "success",
            "order_id": order_id,
            "result": result,
            "source": source,
            "timestamp": datetime.now(UTC).isoformat(),
        }
    except Exception as e:
        logger.error(f"Order cancellation error: {e}")
        raise HTTPException(status_code=500, detail=f"Failed to cancel order: {e}")


@app.get("/version")
async def get_version() -> dict[str, Any]:
    """Get service version information"""
    return {
        "service": "Petrosa Trading Engine",
        "version": os.getenv("SERVICE_VERSION", "1.2.13"),
        "build_date": "2024-01-15",
        "environment": settings.environment,
        "features": [
            "Multi-strategy signal aggregation",
            "Deterministic rule-based processing",
            "ML light model support",
            "LLM reasoning support",
            "Advanced order types",
            "Risk management",
            "Position tracking",
            "Distributed state management",
        ],
    }


@app.get("/openapi.json")
async def get_openapi_specs() -> Any:
    """Get OpenAPI specification"""
    return app.openapi()


@app.get("/metrics")
async def metrics() -> PlainTextResponse:
    """Get Prometheus metrics"""
    from prometheus_client import generate_latest

    return PlainTextResponse(generate_latest())


@app.get("/docs")
async def get_documentation() -> dict[str, Any]:
    """Get API documentation information"""
    return {
        "title": "Petrosa Trading Engine API",
        "version": os.getenv("SERVICE_VERSION", "1.2.13"),
        "description": (
            "Signal-driven cryptocurrency trading engine with distributed state "
            "management"
        ),
        "endpoints": [
            "/health - Health check",
            "/ready - Readiness probe",
            "/live - Liveness probe",
            "/trade - Process trading signals",
            "/account - Get account information",
            "/price/{symbol} - Get current price",
            "/positions - Get all positions",
            "/orders - Get all orders",
            "/docs - Interactive documentation",
            "/openapi.json - OpenAPI specification",
            "/metrics - Prometheus metrics",
        ],
        "documentation_url": "/docs",
        "openapi_url": "/openapi.json",
    }


if __name__ == "__main__":
    import uvicorn

    uvicorn.run(
        "tradeengine.api:app",
        host=settings.host,
        port=settings.port,
        reload=True,
        log_level=settings.log_level.lower(),
    )
