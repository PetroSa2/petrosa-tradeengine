"""
Execution event publisher (PetroSa2/petrosa_k8s#586, P0.2c).

Emits one NATS message per order lifecycle event on the subject
``execution.events.<strategy_id>``. The prefix (`execution.events`) is sourced
from settings.nats_topic_execution_events; strategy_id is appended at publish
time.
"""

from __future__ import annotations

import asyncio
import json
import logging
from datetime import datetime
from typing import Any, Literal

import nats
import nats.aio.client
from opentelemetry import trace
from prometheus_client import Counter

from shared.config import settings
from shared.constants import UTC
from tradeengine.json_safe import json_safe

logger = logging.getLogger(__name__)
tracer = trace.get_tracer(__name__)


EventType = Literal[
    "placed",
    "filled",
    "rejected",
    "partial_fill",
    "position_force_closed_no_stops",
    "position_closed",
    "unattributed_exchange_close",
]
_VALID_EVENT_TYPES: set[str] = {
    "placed",
    "filled",
    "rejected",
    "partial_fill",
    "position_force_closed_no_stops",
    "position_closed",
    "unattributed_exchange_close",
}


execution_events_published = Counter(
    "tradeengine_execution_events_published_total",
    "Total execution lifecycle events published to NATS",
    ["event_type", "strategy_id", "result"],
)

# (exit order, position) -> copy -> the trade id each part was reported with -> the id its event carries
_close_part_ids: dict[tuple[str, str], dict[str, dict[str | None, str | None]]] = {}


def close_part_id(copy: str, order_id: Any, position: Any, trade_id: Any) -> str | None:
    """The ``trade_id`` of one part of a close, the same in both ``position_closed`` copies (#1027).

    ``copy`` is the module that reports the part: "row" or "strategy". Both pass None for a position closed in one
    piece: its event is named by the order, as before, whichever trades a caller knows.
    Of several ids joined with commas the last one counts, as in the order lookup; an id with a colon is made up by
    ``open_row_reconciler`` and counts as none. When one copy has no id, both use what was published first, or
    data-manager would store one part twice. Both copies are taken to report the parts in the same order.
    shortcut: in memory, lost on restart; a part's copy published after it uses its own id.
    """
    reported = str(trade_id or "").rpartition(",")[2] or None
    if reported and ":" in reported:
        reported = None
    if not order_id or not position:
        return reported
    copies = _close_part_ids.setdefault((str(order_id), str(position)), {})
    mine = copies.setdefault(copy, {})
    others = [i for name, ids in copies.items() if name != copy for i in ids.values()]
    if reported not in mine:
        if mine and (reported is None or None in mine):
            part = list(mine.values())[-1]  # the whole order again, not a new part
        elif reported is None and others:
            part = others[0]  # this is the first part of this copy
        elif None in others and None not in mine.values():
            part = None
        else:
            part = reported
        mine[reported] = part
    return mine[reported]


class ExecutionEventPublisher:
    """Lazy-connect publisher for execution.events.<strategy_id>.

    Owns its own NATS connection so it stays available even when the consumer
    is disabled (e.g. one-shot HTTP-driven flows in tests).
    """

    def __init__(self) -> None:
        self._nc: nats.aio.client.Client | None = None
        self._connect_lock = asyncio.Lock()
        self._published_idempotency_keys: set[str] = set()

    async def _ensure_connected(self) -> nats.aio.client.Client | None:
        if not settings.nats_enabled or not settings.nats_servers:
            return None
        if self._nc is not None and self._nc.is_connected:
            return self._nc
        async with self._connect_lock:
            if self._nc is not None and self._nc.is_connected:
                return self._nc
            from shared.constants import (
                NATS_CONNECT_TIMEOUT,
                NATS_MAX_RECONNECT_ATTEMPTS,
                NATS_RECONNECT_TIME_WAIT,
            )

            try:
                self._nc = await nats.connect(
                    servers=settings.nats_servers,
                    connect_timeout=NATS_CONNECT_TIMEOUT,
                    max_reconnect_attempts=NATS_MAX_RECONNECT_ATTEMPTS,
                    reconnect_time_wait=NATS_RECONNECT_TIME_WAIT,
                    allow_reconnect=True,
                    name="petrosa-tradeengine-execution-events",
                )
                logger.info(
                    "ExecutionEventPublisher connected to NATS at %s",
                    settings.nats_servers,
                )
            except Exception as e:
                logger.error("ExecutionEventPublisher failed to connect to NATS: %s", e)
                self._nc = None
        return self._nc

    def set_client(self, nc: nats.aio.client.Client | None) -> None:
        """Inject an existing NATS client (e.g. consumer's) to avoid double-connect."""
        self._nc = nc

    async def close(self) -> None:
        if self._nc is not None:
            try:
                await self._nc.close()
            except Exception:
                pass
            self._nc = None

    @staticmethod
    def _build_subject(strategy_id: str) -> str:
        prefix = settings.nats_topic_execution_events or "execution.events"
        # If operator overrode env to a wildcard subscription pattern, strip it.
        prefix = prefix.rstrip(".*>").rstrip(".")
        safe_strategy = (strategy_id or "unknown").strip() or "unknown"
        return f"{prefix}.{safe_strategy}"

    @staticmethod
    def _build_payload(
        *,
        decision_id: str | None,
        strategy_id: str,
        order_id: str,
        event_type: EventType,
        reason: str,
        timestamp: datetime | None = None,
        extra: dict[str, Any] | None = None,
        client_order_id: str | None = None,  # petrosa_k8s#1127: position_id from CIO
        idempotency_key: str | None = None,
    ) -> dict[str, Any]:
        ts = (timestamp or datetime.now(UTC)).astimezone(UTC).isoformat()
        payload: dict[str, Any] = {
            "decision_id": decision_id or "",
            "strategy_id": strategy_id or "unknown",
            "order_id": order_id or "",
            "event_type": event_type,
            "timestamp": ts,
            "reason": reason or "",
        }
        if event_type == "position_closed":
            payload["client_order_id"] = client_order_id or ""
        elif client_order_id:
            payload["client_order_id"] = client_order_id
        if idempotency_key:
            payload["idempotency_key"] = idempotency_key
        if extra:
            # Skip keys that would clobber required fields.
            for k, v in extra.items():
                if k not in payload and (
                    v is not None
                    or event_type in {"position_closed", "unattributed_exchange_close"}
                ):
                    payload[k] = v
        # Every field is made JSON-safe here, for every event type: a datetime or Decimal in ``extra``
        # (position_closed carried ``exit_time``) used to fail the whole publish (petrosa-tradeengine#780).
        return json_safe(payload, utc=True)

    async def publish(
        self,
        *,
        event_type: EventType,
        strategy_id: str,
        order_id: str,
        reason: str,
        decision_id: str | None = None,
        timestamp: datetime | None = None,
        extra: dict[str, Any] | None = None,
        client_order_id: str | None = None,  # petrosa_k8s#1127
        idempotency_key: str | None = None,
    ) -> bool:
        """Emit one execution event. Returns True on success, False otherwise.

        Non-fatal — failures are logged but never raised; the order path must
        not break if the observability bus is unhealthy.
        """
        if event_type not in _VALID_EVENT_TYPES:
            logger.error("Refusing to publish unknown event_type=%s", event_type)
            return False
        if idempotency_key and idempotency_key in self._published_idempotency_keys:
            logger.info(
                "Skipping duplicate execution event idempotency_key=%s", idempotency_key
            )
            return True

        subject = self._build_subject(strategy_id)
        payload = self._build_payload(
            decision_id=decision_id,
            strategy_id=strategy_id,
            order_id=order_id,
            event_type=event_type,
            reason=reason,
            timestamp=timestamp,
            extra=extra,
            client_order_id=client_order_id,
            idempotency_key=idempotency_key,
        )

        with tracer.start_as_current_span(
            "execution_event.publish",
            kind=trace.SpanKind.PRODUCER,
        ) as span:
            span.set_attribute("messaging.system", "nats")
            span.set_attribute("messaging.destination", subject)
            span.set_attribute("messaging.operation", "publish")
            span.set_attribute("execution.event_type", event_type)
            span.set_attribute("strategy.id", payload["strategy_id"])
            if decision_id:
                span.set_attribute("decision.decision_id", decision_id)
            if order_id:
                span.set_attribute("order.id", order_id)

            nc = await self._ensure_connected()
            if nc is None:
                # Publisher is best-effort: NATS-disabled mode is not an error.
                logger.info(
                    "execution_event.skipped subject=%s event_type=%s strategy_id=%s "
                    "order_id=%s decision_id=%s reason=%s (nats disabled or unavailable)",
                    subject,
                    event_type,
                    payload["strategy_id"],
                    order_id,
                    decision_id,
                    reason,
                )
                execution_events_published.labels(
                    event_type=event_type,
                    strategy_id=payload["strategy_id"],
                    result="skipped",
                ).inc()
                return False

            try:
                await nc.publish(subject, json.dumps(payload).encode())
                logger.info(
                    "execution_event.published subject=%s event_type=%s "
                    "strategy_id=%s order_id=%s decision_id=%s reason=%s",
                    subject,
                    event_type,
                    payload["strategy_id"],
                    order_id,
                    decision_id,
                    reason,
                )
                execution_events_published.labels(
                    event_type=event_type,
                    strategy_id=payload["strategy_id"],
                    result="ok",
                ).inc()
                if idempotency_key:
                    self._published_idempotency_keys.add(idempotency_key)
                span.set_status(trace.Status(trace.StatusCode.OK))
                return True
            except Exception as e:
                logger.error(
                    "execution_event.failed subject=%s event_type=%s error=%s",
                    subject,
                    event_type,
                    e,
                    exc_info=True,
                )
                execution_events_published.labels(
                    event_type=event_type,
                    strategy_id=payload["strategy_id"],
                    result="error",
                ).inc()
                span.set_status(trace.Status(trace.StatusCode.ERROR, str(e)))
                span.record_exception(e)
                return False


# Module-level singleton — dispatcher imports and calls this directly.
execution_event_publisher = ExecutionEventPublisher()
