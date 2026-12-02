import logging
import time
from collections.abc import Awaitable, Callable
from typing import Any

from prometheus_client import Histogram

from shared.config import settings

logger = logging.getLogger(__name__)

nats_message_size_bytes = Histogram(
    "petrosa_nats_message_size_bytes",
    "NATS message size in bytes",
    ["environment", "service", "nats_subject_family"],
    buckets=[256, 1024, 4096, 16384, 65536, 262144, 1048576],
)
nats_consumer_latency_seconds = Histogram(
    "petrosa_nats_consumer_latency_seconds",
    "NATS message consumer processing latency in seconds",
    ["environment", "service", "nats_subject_family"],
    buckets=[0.005, 0.01, 0.025, 0.05, 0.1, 0.25, 0.5, 1, 2.5, 5],
)


def instrument_nats_callback(callback: Callable[[Any], Awaitable[None]]) -> Any:
    async def wrapped(msg: Any) -> None:
        started = time.perf_counter()
        subject = msg.subject if msg else ""
        size = len(msg.data) if msg and msg.data else 0
        try:
            await callback(msg)
        finally:
            labels = {
                "environment": settings.deployment_tier,
                "service": "petrosa-tradeengine",
                "nats_subject_family": "qa"
                if subject.startswith("qa.")
                else "production",
            }
            try:
                nats_message_size_bytes.labels(**labels).observe(size)
                nats_consumer_latency_seconds.labels(**labels).observe(
                    time.perf_counter() - started
                )
            except Exception:
                logger.exception("Unable to record NATS callback metrics")

    return wrapped
