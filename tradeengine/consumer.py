import asyncio
import json
import logging
import time
from datetime import datetime, timezone
from typing import Any

import nats
import nats.aio.client
import nats.aio.subscription
from opentelemetry import context, trace
from opentelemetry.propagate import extract

from shared.constants import UTC, parse_datetime_aware

# Conditional import for compatibility
try:
    from petrosa_otel import extract_trace_context, set_decision_context
except ImportError:

    def extract_trace_context(data: Any) -> Any:
        return None

    def set_decision_context(span: Any, **kwargs: Any) -> None:
        pass


from petrosa_contracts import Signal
from prometheus_client import Counter, Histogram

from shared.config import settings
from tradeengine.defaults import DEFAULT_TRADING_PARAMETERS
from tradeengine.dispatcher import Dispatcher

logger = logging.getLogger(__name__)

# OpenTelemetry tracer
tracer = trace.get_tracer(__name__)

# Prometheus metrics
messages_processed = Counter(
    "tradeengine_nats_messages_processed_total",
    "Total NATS messages processed",
    ["status"],
)
nats_errors = Counter("tradeengine_nats_errors_total", "Total NATS errors", ["type"])
nats_message_size_bytes = Histogram(
    "tradeengine_nats_message_size_bytes",
    "NATS message size in bytes",
    ["environment", "service", "nats_subject_family"],
    buckets=[0, 128, 512, 2048, 8192, 32768, 131072, 524288, 2097152],
)
nats_consumer_latency_seconds = Histogram(
    "tradeengine_nats_consumer_latency_seconds",
    "NATS message consumer processing latency in seconds",
    ["environment", "service", "nats_subject_family"],
    buckets=[0.001, 0.005, 0.01, 0.025, 0.05, 0.1, 0.25, 0.5, 1.0, 5.0],
)


def _nats_subject_family(subject: str) -> str:
    if subject.startswith("cio.position."):
        return "cio.position"
    if subject.startswith("cio.heartbeat"):
        return "cio.heartbeat"
    if subject.startswith("signals.trading."):
        return "signals.trading"
    return "other"


def _observe_nats_message_metrics(subject: str, size: int, started: float) -> None:
    labels = {
        "environment": settings.environment,
        "service": "tradeengine",
        "nats_subject_family": _nats_subject_family(subject),
    }
    nats_message_size_bytes.labels(**labels).observe(size)
    nats_consumer_latency_seconds.labels(**labels).observe(
        time.perf_counter() - started
    )


class SignalConsumer:
    """NATS consumer for trading signals"""

    def __init__(self, dispatcher: Dispatcher | None = None) -> None:
        self.nc: nats.aio.client.Client | None = None
        self.running: bool = False
        self.subscription: nats.aio.subscription.Subscription | None = None
        # petrosa_k8s#1130: second subscription for CIO in-position governance
        # commands (exit_now / scale_out / modify_stops), independent of the
        # signals.trading.> subscription above.
        self.position_subscription: nats.aio.subscription.Subscription | None = None
        self.dispatcher = dispatcher  # Use provided dispatcher or None
        self._dispatcher_provided = dispatcher is not None

    async def initialize(self, dispatcher: Dispatcher | None = None) -> bool:
        """Initialize NATS connection"""
        try:
            # Use provided dispatcher if given
            if dispatcher:
                self.dispatcher = dispatcher
                self._dispatcher_provided = True
                logger.info("✅ Using provided dispatcher with configured exchange")
            elif not self.dispatcher:
                # Create dispatcher without exchange as fallback
                self.dispatcher = Dispatcher()
                self._dispatcher_provided = False
                logger.warning(
                    "⚠️  Creating dispatcher without exchange - "
                    "orders will be tracked locally only"
                )

            # Check if NATS is enabled
            if not settings.nats_enabled:
                logger.info("NATS is disabled - skipping NATS consumer initialization")
                return False

            if not settings.nats_servers:
                logger.error("NATS is enabled but no servers configured")
                return False

            # Connect to NATS with proper reconnection and keep-alive settings
            from shared.constants import (
                NATS_CONNECT_TIMEOUT,
                NATS_MAX_RECONNECT_ATTEMPTS,
                NATS_RECONNECT_TIME_WAIT,
            )

            self.nc = await nats.connect(
                servers=settings.nats_servers,
                connect_timeout=NATS_CONNECT_TIMEOUT,
                max_reconnect_attempts=NATS_MAX_RECONNECT_ATTEMPTS,
                reconnect_time_wait=NATS_RECONNECT_TIME_WAIT,
                ping_interval=60,  # Send ping every 60 seconds
                max_outstanding_pings=3,  # Allow 3 missed pings before closing
                allow_reconnect=True,
                name="petrosa-tradeengine-consumer",  # Name for monitoring
            )

            logger.info(
                "NATS consumer connected with reconnect enabled | "
                "Server: %s | Max reconnect: %d | Ping interval: 60s",
                settings.nats_servers,
                NATS_MAX_RECONNECT_ATTEMPTS,
            )

            # Only initialize dispatcher if we created it ourselves
            if not self._dispatcher_provided and self.dispatcher:
                await self.dispatcher.initialize()

            return True
        except Exception as e:
            logger.error("Failed to initialize NATS consumer: %s", str(e))
            nats_errors.labels(type="initialization").inc()
            return False

    async def start_consuming(self) -> None:
        """Start consuming messages from NATS with enhanced logging"""
        # Check if NATS is enabled
        if not settings.nats_enabled:
            logger.info("⚙️  NATS is disabled - consumer will not start")
            return

        if not self.nc:
            if not await self.initialize():
                logger.error(
                    "❌ Cannot start consuming - NATS consumer not initialized"
                )
                return
        if self.nc is None:
            raise RuntimeError(
                "NATS client is not initialized after initialization attempt"
            )

        self.running = True

        # Ensure we use a wildcard to capture strategy-specific signals (e.g., signals.trading.rsi_reversal)
        # AC: Contract requires signals.trading.* or signals.trading.>
        subject = settings.nats_topic_signals
        if not subject.endswith(("*", ">")):
            subscribe_subject = f"{subject}.>"
            logger.info(
                "Auto-appending multi-level wildcard to NATS subject: %s -> %s",
                subject,
                subscribe_subject,
            )
        else:
            subscribe_subject = subject

        logger.info(
            "🚀 STARTING NATS CONSUMER | Subject: %s | Queue group: tradeengine-workers (AC-5 #352)",
            subscribe_subject,
        )

        try:
            # Subscribe to the signal subject
            logger.info(
                "Subscribing to subject: %s with callback: %s",
                subscribe_subject,
                self._message_handler,
            )
            # AC-5 (#352): queue group ensures exactly one pod processes each signal.
            # Without this, every pod receives every message → duplicate order placement.
            self.subscription = await self.nc.subscribe(
                subscribe_subject,
                queue="tradeengine-workers",
                cb=self._message_handler,
            )

            logger.info(
                "✅ NATS SUBSCRIPTION ACTIVE | Subject: %s | Waiting for signals...",
                subscribe_subject,
            )
            logger.info("Subscription details: %s", self.subscription)

            # petrosa_k8s#1130: subscribe to CIO in-position governance
            # commands (cio.position.<exit_now|scale_out|modify_stops>.<strategy_id>,
            # petrosa-cio router.py `_POSITION_ACTIONS`). Same queue group as
            # the signal subscription so exactly one pod acts on each command.
            logger.info(
                "🚀 STARTING CIO POSITION LIFECYCLE SUBSCRIPTION | Subject: cio.position.> | "
                "Queue group: tradeengine-workers (petrosa_k8s#1130)"
            )
            self.position_subscription = await self.nc.subscribe(
                "cio.position.>",
                queue="tradeengine-workers",
                cb=self._position_lifecycle_handler,
            )
            logger.info(
                "✅ NATS SUBSCRIPTION ACTIVE | Subject: cio.position.> | "
                "Waiting for CIO position lifecycle commands..."
            )

            # Keep the consumer running
            logger.info("Entering consumer loop...")
            loop_counter = 0
            while self.running:
                await asyncio.sleep(1)
                loop_counter += 1
                # Periodic heartbeat log every 30 seconds (more frequent for debugging)
                if loop_counter % 30 == 0:
                    logger.info(
                        "💓 NATS consumer heartbeat | Loop #%d | Running: %s | NC connected: %s | Subscription: %s",
                        loop_counter,
                        self.running,
                        self.nc.is_connected if self.nc else False,
                        self.subscription is not None,
                    )

            logger.info("NATS consumer loop exited (self.running=False)")

        except Exception as e:
            logger.error("❌ NATS CONSUMER ERROR | Error: %s", str(e), exc_info=True)
            nats_errors.labels(type="consumer_loop").inc()
        finally:
            logger.info("NATS consumer cleanup starting...")
            await self.stop_consuming()
            logger.info("NATS consumer cleanup completed")

    async def _message_handler(self, msg: Any) -> None:
        """Handle incoming NATS messages with trace context extraction"""
        started = time.perf_counter()
        subject = msg.subject if msg else ""
        size = len(msg.data) if msg and msg.data else 0
        # CRITICAL: Log at the very start to see if handler is called at all
        logger.debug("HANDLER CALLED | Subject: %s", subject or "None")
        try:
            logger.info(
                "📨 NATS MESSAGE RECEIVED | Subject: %s | Size: %d bytes",
                msg.subject,
                len(msg.data),
            )

            # Parse message into Signal
            signal_data = json.loads(msg.data.decode())
            logger.info(
                "📊 PARSING SIGNAL | Strategy: %s | Symbol: %s | Action: %s",
                signal_data.get("strategy_id", "Unknown"),
                signal_data.get("symbol", "Unknown"),
                signal_data.get("action", "Unknown"),
            )

            # Extract trace context from signal message (with error handling)
            # Support both _otel_trace_context (petrosa_otel standard) and _otel_trace_headers (ta-bot legacy)
            try:
                # Try standard field first (_otel_trace_context)
                if "_otel_trace_context" in signal_data:
                    ctx = extract_trace_context(signal_data)
                else:
                    # Fallback: Check for legacy _otel_trace_headers field (ta-bot format)
                    if "_otel_trace_headers" in signal_data:
                        legacy_carrier = signal_data.get("_otel_trace_headers", {})
                        if legacy_carrier:
                            logger.debug(
                                "Found legacy trace context field _otel_trace_headers, extracting..."
                            )
                            ctx = extract(legacy_carrier)
                        else:
                            ctx = context.get_current()
                    else:
                        # No trace context found, use current context
                        ctx = context.get_current()
            except Exception as e:
                logger.warning(
                    "Failed to extract trace context, using current context: %s", e
                )
                ctx = context.get_current()

            # #599: Signal now enforces extra="forbid" so producer/consumer
            # field drift raises instead of silently vanishing. The OTel
            # trace-propagation fields above are legitimate, already-consumed
            # out-of-band metadata (petrosa_otel standard + ta-bot legacy) —
            # they must not reach Signal(**signal_data) below.
            signal_data.pop("_otel_trace_context", None)
            signal_data.pop("_otel_trace_headers", None)

            # Create span with extracted context for distributed tracing
            with tracer.start_as_current_span(
                "process_trading_signal",
                context=ctx,
                kind=trace.SpanKind.CONSUMER,
            ) as span:
                try:
                    # Set messaging attributes for observability
                    span.set_attribute("messaging.system", "nats")
                    span.set_attribute(
                        "messaging.destination", settings.nats_topic_signals
                    )
                    span.set_attribute("messaging.operation", "receive")

                    # Add business context attributes to span
                    span.set_attribute(
                        "signal.strategy_id", signal_data.get("strategy_id", "unknown")
                    )
                    span.set_attribute(
                        "strategy.name",
                        signal_data.get(
                            "strategy", signal_data.get("strategy_id", "unknown")
                        ),
                    )
                    span.set_attribute(
                        "signal.symbol", signal_data.get("symbol", "unknown")
                    )
                    span.set_attribute(
                        "signal.timeframe", signal_data.get("timeframe", "unknown")
                    )
                    span.set_attribute(
                        "signal.action", signal_data.get("action", "unknown")
                    )
                    span.set_attribute(
                        "signal.type",
                        signal_data.get(
                            "action", signal_data.get("signal_type", "unknown")
                        ),
                    )
                    span.set_attribute(
                        "signal.strength", str(signal_data.get("strength", "unknown"))
                    )
                    if signal_data.get("confidence") is not None:
                        span.set_attribute(
                            "signal.confidence", float(signal_data.get("confidence", 0))
                        )

                    # Parse timestamp with better error handling and fallback
                    timestamp_raw = signal_data.get("timestamp")
                    if not timestamp_raw:
                        logger.warning(
                            "⚠️ MISSING TIMESTAMP | Subject: %s | Using current time as fallback",
                            msg.subject,
                        )
                        signal_data["timestamp"] = datetime.now(UTC)
                    else:
                        try:
                            signal_data["timestamp"] = parse_datetime_aware(
                                timestamp_raw
                            )
                        except (ValueError, TypeError) as e:
                            logger.warning(
                                "⚠️ INVALID TIMESTAMP FORMAT | Subject: %s | Timestamp: %s | Type: %s | Error: %s | Using current time as fallback",
                                msg.subject,
                                timestamp_raw,
                                type(timestamp_raw).__name__,
                                str(e),
                            )
                            # Use current time as fallback instead of raising error
                            signal_data["timestamp"] = datetime.now(UTC)

                    signal = Signal(**signal_data)

                    # Propagate decision.* OTel span attributes from CIO decision_id
                    set_decision_context(
                        span,
                        strategy_id=signal.strategy_id,
                        symbol=signal.symbol,
                        action=signal.action,
                        confidence=signal.confidence,
                        **(
                            {"decision_id": signal.decision_id}
                            if signal.decision_id
                            else {}
                        ),
                    )

                    max_age = DEFAULT_TRADING_PARAMETERS.get(
                        "max_signal_age_seconds", 300
                    )
                    signal_age = (datetime.now(UTC) - signal.timestamp).total_seconds()
                    if signal_age > max_age:
                        logger.warning(
                            "⚠️ STALE SIGNAL REJECTED | Strategy: %s | Symbol: %s | Age: %.1fs | Max: %ds",
                            signal.strategy_id,
                            signal.symbol,
                            signal_age,
                            max_age,
                        )
                        messages_processed.labels(status="stale_rejected").inc()
                        # Per #651: stale-signal rejections happen before
                        # the dispatcher creates a TradeOrder, but the
                        # audit-trail still needs the P6.2 structured
                        # fields. Publish a signal-keyed rejected event
                        # directly with rejection_source="stale_signal".
                        try:
                            from tradeengine.services.execution_event_publisher import (
                                execution_event_publisher,
                            )

                            rejected_at = datetime.now(UTC)
                            await execution_event_publisher.publish(
                                event_type="rejected",
                                strategy_id=signal.strategy_id,
                                order_id="",
                                reason=f"stale_signal_age_{signal_age:.1f}s",
                                decision_id=signal.decision_id,
                                extra={
                                    "symbol": signal.symbol,
                                    "side": signal.action,
                                    "rejection_source": "stale_signal",
                                    "rejection_reason": f"stale_signal_age_{signal_age:.1f}s",
                                    "rejected_at": rejected_at.isoformat(),
                                    "max_signal_age_seconds": max_age,
                                },
                            )
                        except Exception as emit_err:
                            logger.warning(
                                "stale_signal execution_event emit failed for %s: %s",
                                signal.strategy_id,
                                emit_err,
                            )
                        return

                    logger.info(
                        "✅ SIGNAL PARSED SUCCESSFULLY | %s | %s %s @ %s",
                        signal.strategy_id,
                        signal.symbol,
                        signal.action.upper(),
                        signal.current_price,
                    )

                    # Dispatch signal within trace context
                    logger.info("🔄 DISPATCHING SIGNAL: %s", signal.strategy_id)
                    logger.debug("About to dispatch signal: %s", signal.strategy_id)
                    if not self.dispatcher:
                        raise RuntimeError("Dispatcher not initialized")
                    result = await self.dispatcher.dispatch(signal)
                    logger.debug("Dispatch completed for: %s", signal.strategy_id)

                    outcome_status = result.get("status", "unknown")
                    messages_processed.labels(status=outcome_status).inc()
                    log_prefix = "✅" if outcome_status == "executed" else "⚠️"
                    result_reason = result.get("reason")
                    execution_result = result.get("execution_result") or {}
                    if outcome_status != "executed":
                        logger.warning(
                            "⚠️ EXECUTE DROPPED | NATS MESSAGE PROCESSED | subject=%s strategy=%s symbol=%s "
                            "decision_id=%s status=%s reason=%s execution_status=%s result=%s",
                            msg.subject,
                            signal.strategy_id,
                            signal.symbol,
                            signal.decision_id or "unknown",
                            outcome_status,
                            result_reason or "unspecified",
                            execution_result.get("status", "none"),
                            result,
                        )
                    else:
                        logger.info(
                            "%s NATS MESSAGE PROCESSED | Signal: %s | Status: %s | Result: %s",
                            log_prefix,
                            signal.strategy_id,
                            outcome_status,
                            result,
                        )
                    logger.debug(
                        "Handler completing successfully for: %s", signal.strategy_id
                    )

                    # Send acknowledgment with timeout to prevent blocking handler
                    if msg.reply and self.nc:
                        try:
                            response = {
                                "status": "processed",
                                "signal_id": signal.strategy_id,
                                "result": result,
                            }
                            await asyncio.wait_for(
                                self.nc.publish(
                                    msg.reply, json.dumps(response).encode()
                                ),
                                timeout=0.5,  # 500ms timeout
                            )
                            logger.info("📤 NATS ACK SENT to %s", msg.reply)
                        except TimeoutError:
                            logger.warning(
                                "⏱️ ACK publish timed out for %s - continuing anyway",
                                msg.reply,
                            )
                        except Exception as e:
                            logger.warning(
                                "Failed to send ACK to %s: %s - continuing anyway",
                                msg.reply,
                                e,
                            )

                    # Mark span as successful
                    span.set_status(trace.Status(trace.StatusCode.OK))

                except Exception as processing_error:
                    # Mark span as error
                    span.set_status(
                        trace.Status(
                            trace.StatusCode.ERROR,
                            description=f"Signal processing failed: {processing_error}",
                        )
                    )
                    span.record_exception(processing_error)
                    # Re-raise to be caught by outer handler
                    raise

        except json.JSONDecodeError as e:
            logger.error(
                "❌ JSON DECODE ERROR | Subject: %s | Error: %s | Raw data: %s",
                msg.subject,
                str(e),
                msg.data.decode()[:200],
            )
            messages_processed.labels(status="error").inc()
            nats_errors.labels(type="processing").inc()

        except Exception as e:
            logger.debug("HANDLER EXCEPTION: %s", e)
            logger.warning(
                "EXECUTE DROPPED | subject=%s strategy=%s symbol=%s decision_id=%s "
                "reason=handler_exception error=%s",
                msg.subject if msg else "unknown",
                signal_data.get("strategy_id", "unknown")
                if isinstance(signal_data, dict)
                else "unknown",
                signal_data.get("symbol", "unknown")
                if isinstance(signal_data, dict)
                else "unknown",
                signal_data.get("decision_id", "unknown")
                if isinstance(signal_data, dict)
                else "unknown",
                e,
            )
            logger.error(
                "❌ NATS MESSAGE PROCESSING FAILED | Subject: %s | Error: %s",
                msg.subject,
                str(e),
                exc_info=True,
            )
            messages_processed.labels(status="error").inc()
            nats_errors.labels(type="processing").inc()

            # Send error response with timeout to prevent blocking
            if msg.reply and self.nc:
                try:
                    error_response = {"status": "error", "error": str(e)}
                    await asyncio.wait_for(
                        self.nc.publish(msg.reply, json.dumps(error_response).encode()),
                        timeout=0.5,
                    )
                    logger.info("📤 NATS ERROR RESPONSE SENT to %s", msg.reply)
                except (TimeoutError, Exception):
                    pass  # Don't block on error ACK
        finally:
            _observe_nats_message_metrics(subject, size, started)

    async def _position_lifecycle_handler(self, msg: Any) -> None:
        """Handle a CIO in-position governance command (petrosa_k8s#1130).

        Subject shape: ``cio.position.<action>.<strategy_id>`` (petrosa-cio
        ``OutputRouter.route``, `_POSITION_ACTIONS`). ``strategy_id`` is
        already whitespace-normalized by the CIO producer (petrosa-cio#211)
        before it reaches the subject, so no further NATS-token validation
        is required here.

        The message body is the JSON-serialized `DecisionResult` — it has no
        `strategy_id` field of its own, so `strategy_id` is taken from the
        subject exclusively, never from the payload.
        """
        started = time.perf_counter()
        subject = msg.subject if msg else ""
        size = len(msg.data) if msg and msg.data else 0
        logger.info(
            "📨 CIO POSITION LIFECYCLE MESSAGE | Subject: %s | Size: %d bytes",
            subject,
            len(msg.data) if msg and msg.data else 0,
        )
        parts = subject.split(".")
        if len(parts) < 4 or parts[0] != "cio" or parts[1] != "position":
            logger.warning(
                "cio_position_handler.unexpected_subject subject=%s — ignoring", subject
            )
            return
        action = parts[2]
        strategy_id = ".".join(parts[3:])

        try:
            decision_payload = json.loads(msg.data.decode())
            if not isinstance(decision_payload, dict):
                decision_payload = {}
        except Exception as e:
            logger.error(
                "cio_position_handler.parse_error subject=%s error=%s", subject, e
            )
            decision_payload = {}

        if not self.dispatcher:
            logger.error(
                "cio_position_handler.no_dispatcher action=%s strategy_id=%s — "
                "cannot execute; message dropped",
                action,
                strategy_id,
            )
            return

        try:
            result = await self.dispatcher.handle_cio_position_lifecycle_action(
                action=action,
                strategy_id=strategy_id,
                decision_payload=decision_payload,
            )
            logger.info(
                "cio_position_handler.done action=%s strategy_id=%s result=%s",
                action,
                strategy_id,
                result,
            )
        except Exception as e:
            logger.error(
                "cio_position_handler.failed action=%s strategy_id=%s error=%s",
                action,
                strategy_id,
                e,
                exc_info=True,
            )
            nats_errors.labels(type="position_lifecycle").inc()
        finally:
            _observe_nats_message_metrics(subject, size, started)

    async def stop_consuming(self) -> None:
        """Stop the consumer"""
        self.running = False

        if self.subscription:
            try:
                await self.subscription.unsubscribe()
                logger.info("NATS subscription closed")
            except nats.errors.ConnectionClosedError:
                logger.info("NATS subscription already closed (connection was dropped)")
            self.subscription = None

        if self.position_subscription:
            try:
                await self.position_subscription.unsubscribe()
                logger.info("NATS CIO position lifecycle subscription closed")
            except nats.errors.ConnectionClosedError:
                logger.info(
                    "NATS CIO position lifecycle subscription already closed "
                    "(connection was dropped)"
                )
            self.position_subscription = None

        if self.nc:
            try:
                await self.nc.close()
                logger.info("NATS consumer stopped")
            except Exception:
                pass
            self.nc = None


# Global consumer instance
signal_consumer = SignalConsumer()


async def run_consumer() -> None:
    """Run the NATS consumer in a separate process/service"""
    if not settings.nats_enabled:
        logger.info("NATS is disabled - consumer will not run")
        return

    logger.info("Starting Petrosa NATS Signal Consumer...")
    await signal_consumer.start_consuming()


if __name__ == "__main__":
    # Run the consumer
    asyncio.run(run_consumer())
