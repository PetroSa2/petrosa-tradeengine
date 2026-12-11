"""
Failed-write reconciliation/retry path for position persistence.

Provides a bounded in-memory queue that re-attempts position writes that
failed after HTTP-level retries.  Persistent writes require an external
durable store (NATS JetStream or a pending_writes table) — see #448 note.
Closes #448 Task 1.6.
"""

from __future__ import annotations

import asyncio
import json
import logging
import random
import re
import time
from collections.abc import Callable, Coroutine
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any

from prometheus_client import Counter

from tradeengine.services.data_manager_client import APIError

logger = logging.getLogger(__name__)

# te#931: failed writes persisted in data-manager's pending-writes store, and what became of each replay.
pending_write_outcome_total = Counter(
    "tradeengine_pending_write_outcome_total",
    "Durable pending position writes by outcome (persisted, applied, terminal, abandoned, retry)",
    ["op", "outcome"],
)
# Ops replayed as a version compare-and-set PATCH; every other op goes through its registered handler.
_CAS_OPS = ("update_position", "update_position_risk_orders")
_CLAIM_LIMIT = 10
_DURABLE_CREATE_ATTEMPTS = 5
# Stay well under data-manager's 60 s lease so a backing-off row is not reclaimed by another pod mid-replay.
_REPLAY_BACKOFF_CAP = 20.0

_BACKOFF_BASE = 2.0
_BACKOFF_CAP = 60.0
_MAX_QUEUE_SIZE = 500


@dataclass
class PendingWrite:
    """A single failed position write waiting to be retried."""

    operation: str
    data: dict[str, Any]
    symbol: str
    position_id: str
    attempts: int = 0
    enqueued_at: datetime = field(default_factory=datetime.utcnow)
    last_error: str = ""
    order_id: str = ""
    trade_id: str = ""
    idempotency_key: str = ""


# Type alias for the async callable the drain loop invokes
_WriteFn = Callable[..., Coroutine[Any, Any, Any]]


class PersistRetryQueue:
    """
    Bounded in-memory queue of failed position-persist writes.

    Callers enqueue writes that failed after the HTTP retry budget via
    :meth:`enqueue`.  A background drain task periodically re-attempts
    each pending write; writes that keep failing are surfaced via
    :data:`never_persisted` so the reconciler can detect them as a new
    "never-persisted" divergence category.
    """

    def __init__(
        self,
        *,
        max_size: int = _MAX_QUEUE_SIZE,
        max_drain_attempts: int = 5,
        drain_interval: float = 30.0,
    ) -> None:
        self._queue: asyncio.Queue[PendingWrite] = asyncio.Queue(maxsize=max_size)
        self._max_drain_attempts = max_drain_attempts
        self._drain_interval = drain_interval
        self._drain_task: asyncio.Task[None] | None = None
        self._write_fns: dict[str, _WriteFn] = {}
        # Position IDs that permanently failed — fed to the reconciler
        self.never_persisted: set[str] = set()
        # Writes taken off the queue by a drain pass that is still running.
        self._draining: list[PendingWrite] = []
        # te#931 durable mode (off until configure_durable): failed writes go to data-manager's pending-writes
        # store and only the leader replays them. The in-memory queue stays as the fallback when that store is
        # unreachable.
        self._pending_client: Any = None
        self._store: Any = None
        self._is_leader: Callable[[], bool] = lambda: False
        self._owner = ""
        self._seq_lock = asyncio.Lock()
        # position_id -> (last seq handed out, the expected version that seq carries or None when unknown)
        self._seq: dict[str, tuple[int, int | None]] = {}
        # position_id -> number of its writes persisted by this process and not yet finished.
        # shortcut: lost on restart, so has_pending() forgets rows persisted before the restart; upgrade by
        # loading open rows for the leader at start.
        self._durable_open: dict[str, int] = {}
        self._persist_tasks: set[asyncio.Task[None]] = set()

    def configure_durable(
        self,
        *,
        client: Any,
        store: Any,
        is_leader: Callable[[], bool],
        owner: str,
    ) -> None:
        """Turn on durable pending writes. *client* is a PendingWriteClient, *store* a TradingStoreClient."""
        self._pending_client = client
        self._store = store
        self._is_leader = is_leader
        self._owner = re.sub(r"[^A-Za-z0-9_.:-]", "-", owner)[:128] or "tradeengine"

    def has_pending(self, position_id: str) -> bool:
        """True if a write for *position_id* is queued, draining or dropped."""
        return (
            position_id in self.never_persisted
            or self._durable_open.get(position_id, 0) > 0
            or any(pw.position_id == position_id for pw in self._queue._queue)  # type: ignore[attr-defined]
            or any(pw.position_id == position_id for pw in self._draining)
        )

    def register(self, operation: str, fn: _WriteFn) -> None:
        """Register the async callable that handles *operation* retries."""
        self._write_fns[operation] = fn

    def enqueue(self, pw: PendingWrite) -> bool:
        """Accept a failed write. In durable mode it is persisted in data-manager (asynchronously, with the
        in-memory queue as fallback); otherwise it goes straight to the in-memory queue."""
        if self._pending_client is not None:
            try:
                loop = asyncio.get_running_loop()
            except RuntimeError:
                return self._enqueue_memory(pw)
            task = loop.create_task(self._persist_durable(pw))
            self._persist_tasks.add(task)
            task.add_done_callback(self._persist_tasks.discard)
            return True
        return self._enqueue_memory(pw)

    async def _next_seq(self, pw: PendingWrite) -> tuple[int, int | None]:
        """Per-position monotonic seq taken from the durable version, and the version this write expects.

        The first write for a position in this process reads the version; later ones count on from it, so each
        queued write expects the version its predecessor will leave. Without a readable version the seq comes
        from the clock (monotonic across restarts) and the expected version is unknown.
        """
        async with self._seq_lock:
            last = self._seq.get(pw.position_id)
            if last is not None:
                seq = last[0] + 1
                expected = None if last[1] is None else last[1] + 1
            else:
                try:
                    base = await self._store.get_position_version(pw.position_id)
                except Exception:
                    base = None
                if base is None:
                    seq, expected = time.time_ns() // 1000, None
                else:
                    seq, expected = base + 1, base
            self._seq[pw.position_id] = (seq, expected)
            return seq, expected

    async def _persist_durable(self, pw: PendingWrite) -> None:
        try:
            seq, expected = await self._next_seq(pw)
            payload = {
                "data": json.loads(json.dumps(pw.data, default=str)),
                "symbol": pw.symbol,
                "order_id": pw.order_id,
                "trade_id": pw.trade_id,
                "idempotency_key": pw.idempotency_key,
                "last_error": pw.last_error[:200],
                "expected_version": expected,
            }
            for _ in range(_DURABLE_CREATE_ATTEMPTS):
                try:
                    await self._pending_client.create(
                        pw.operation, pw.position_id, seq, payload
                    )
                    break
                except APIError as exc:
                    if exc.status_code != 409:
                        raise
                    # Another pod or an earlier run used this seq for a different write: take the next one.
                    seq += 1
                    if expected is not None:
                        expected += 1
                        payload["expected_version"] = expected
                    self._seq[pw.position_id] = (seq, expected)
            else:
                raise RuntimeError("no free seq for pending write")
            key = pw.position_id
            self._durable_open[key] = self._durable_open.get(key, 0) + 1
            pending_write_outcome_total.labels(pw.operation, "persisted").inc()
        except Exception as exc:
            logger.error(
                "Durable pending write failed for %s %s (%s); keeping it in memory",
                pw.operation,
                pw.position_id,
                exc,
            )
            self._enqueue_memory(pw)

    def _enqueue_memory(self, pw: PendingWrite) -> bool:
        """
        Add *pw* to the in-memory queue.

        Returns False (with an alert-worthy log) if the queue is full;
        the caller should still increment the failed counter and publish
        the alert regardless.
        """
        try:
            self._queue.put_nowait(pw)
            logger.warning(
                "Enqueued failed %s for %s (position_id=%s) — queue depth %d",
                pw.operation,
                pw.symbol,
                pw.position_id,
                self._queue.qsize(),
            )
            return True
        except asyncio.QueueFull:
            logger.error(
                "PersistRetryQueue full (%d items); dropping %s for %s — "
                "position %s will not be retried automatically",
                _MAX_QUEUE_SIZE,
                pw.operation,
                pw.symbol,
                pw.position_id,
            )
            if pw.position_id:
                self.never_persisted.add(pw.position_id)
            return False

    async def _try_one(self, pw: PendingWrite) -> bool:
        """Attempt one retry of *pw*; return True on success."""
        fn = self._write_fns.get(pw.operation)
        if fn is None:
            logger.error(
                "No handler registered for operation %r — dropping", pw.operation
            )
            return False
        try:
            result = await fn(**pw.data)
            ok = getattr(result, "ok", bool(result))
            return bool(ok)
        except Exception as exc:
            pw.last_error = str(exc)
            return False

    def _finish_durable(self, position_id: str) -> None:
        left = self._durable_open.get(position_id, 0) - 1
        if left > 0:
            self._durable_open[position_id] = left
        else:
            self._durable_open.pop(position_id, None)

    async def _apply_durable(
        self, op: str, position_id: str, payload: dict[str, Any]
    ) -> None:
        """Replay one pending write. Raises APIError (404/409 are final) or another error (retryable)."""
        data = dict(payload.get("data") or {})
        if op in _CAS_OPS:
            data.pop("_retry_position_id", None)
            expected = payload.get("expected_version")
            if expected is None:
                # The version was unreadable when the write was queued: compare against the version now.
                expected = await self._store.get_position_version(position_id)
                if expected is None:
                    raise APIError("position not found", status_code=404)
            await self._store.cas_update_position(position_id, data, int(expected))
            return
        fn = self._write_fns.get(op)
        if fn is None:
            raise APIError(f"no handler for operation {op}", status_code=404)
        result = await fn(**data)
        if not getattr(result, "ok", bool(result)):
            raise RuntimeError(getattr(result, "error", "") or "write failed")

    async def _replay_durable(self, row: dict[str, Any]) -> None:
        key = str(row["idempotency_key"])
        token = int(row["fencing_token"])
        op = str(row["op"])
        position_id = str(row["position_id"])
        client = self._pending_client
        attempts = int(row.get("attempts") or 1)
        if attempts > 1:
            await asyncio.sleep(
                min(_BACKOFF_BASE ** (attempts - 1), _REPLAY_BACKOFF_CAP)
            )
        retry = False
        try:
            await self._apply_durable(op, position_id, row.get("payload") or {})
            outcome = "applied"
            reason = ""
        except APIError as exc:
            reason = f"{exc.status_code}: {exc}"
            if exc.status_code in (404, 409):
                outcome = "terminal"
            else:
                outcome, retry = "retry", True
        except Exception as exc:
            outcome, retry, reason = "retry", True, f"{type(exc).__name__}: {exc}"
        try:
            if outcome == "applied":
                await client.ack(key, self._owner, token)
            else:
                await client.fail(key, self._owner, token, reason, retry)
        except APIError as exc:
            if exc.status_code == 409:
                # Our lease was taken over: the other holder owns this row now.
                pending_write_outcome_total.labels(op, "abandoned").inc()
                logger.warning(
                    "Pending write %s claim abandoned (stale token): %s", key, exc
                )
                return
            logger.error("Pending write %s %s not recorded: %s", key, outcome, exc)
            return
        except Exception as exc:
            logger.error("Pending write %s %s not recorded: %s", key, outcome, exc)
            return
        pending_write_outcome_total.labels(op, outcome).inc()
        if outcome == "applied":
            self.never_persisted.discard(position_id)
            self._finish_durable(position_id)
        elif outcome == "terminal":
            logger.error(
                "Pending write %s %s for position %s is final (%s); needs reconciliation",
                key,
                op,
                position_id,
                reason,
            )
            self.never_persisted.add(position_id)
            self._finish_durable(position_id)

    async def _drain_durable(self) -> None:
        """One leader-only pass over claimable pending writes."""
        if self._pending_client is None or not self._is_leader():
            return
        try:
            rows = await self._pending_client.claim(self._owner, _CLAIM_LIMIT)
        except Exception as exc:
            logger.warning("Pending write claim failed: %s", exc)
            return
        for row in rows:
            if not self._is_leader():
                return  # lost leadership mid-pass: leave the rest to lease expiry
            await self._replay_durable(row)

    async def _drain_loop(self) -> None:
        """Background task: drain the queue with back-off."""
        while True:
            await asyncio.sleep(self._drain_interval)
            await self._drain_durable()
            retry_list: list[PendingWrite] = []
            while not self._queue.empty():
                try:
                    retry_list.append(self._queue.get_nowait())
                except asyncio.QueueEmpty:
                    break

            self._draining = retry_list
            for pw in retry_list:
                pw.attempts += 1
                backoff = min(
                    _BACKOFF_BASE**pw.attempts + random.uniform(0, 1),
                    _BACKOFF_CAP,
                )
                await asyncio.sleep(backoff)
                success = await self._try_one(pw)
                if success:
                    logger.info(
                        "Retry succeeded for %s %s after %d attempts",
                        pw.operation,
                        pw.position_id,
                        pw.attempts,
                    )
                    if pw.position_id:
                        self.never_persisted.discard(pw.position_id)
                elif pw.attempts >= self._max_drain_attempts:
                    logger.error(
                        "Permanently failed %s for position %s after %d attempts — "
                        "surfaced as never-persisted divergence",
                        pw.operation,
                        pw.position_id,
                        pw.attempts,
                    )
                    if pw.position_id:
                        self.never_persisted.add(pw.position_id)
                else:
                    # Re-enqueue for next drain pass
                    try:
                        self._queue.put_nowait(pw)
                    except asyncio.QueueFull:
                        self.never_persisted.add(pw.position_id)
            self._draining = []

    def start(self) -> None:
        """Start the background drain task (call from the app event loop)."""
        if self._drain_task is None or self._drain_task.done():
            self._drain_task = asyncio.ensure_future(self._drain_loop())
            logger.info("PersistRetryQueue drain task started")

    def stop(self) -> None:
        """Cancel the drain task gracefully."""
        if self._drain_task and not self._drain_task.done():
            self._drain_task.cancel()
            logger.info("PersistRetryQueue drain task stopped")

    @property
    def depth(self) -> int:
        return self._queue.qsize()


def register_default_handlers(queue: PersistRetryQueue, client: Any) -> None:
    """Register the position_client write operations the drain loop retries.

    Closes #596: prior to this, ``persist_retry_queue`` was constructed but
    never had ``.start()`` called nor any operation handlers registered, so
    every ``PendingWrite`` enqueued by ``_on_persist_failure`` (including
    "0-insert" position-creation failures) sat in the in-memory queue
    forever — the drain loop never ran, so nothing was ever actually
    retried until the 500-item cap was hit and writes were silently
    dropped into ``never_persisted``.

    ``PersistRetryQueue._try_one`` invokes the registered handler as
    ``fn(**pw.data)``. ``create_position`` takes a single positional dict,
    so the wrapper re-assembles the flattened kwargs back into that dict.
    ``update_position`` / ``update_position_risk_orders`` need a
    ``position_id`` that is not itself a field of the update payload;
    ``_on_persist_failure`` stashes it under the ``_retry_position_id`` key
    before enqueueing, and the wrappers below pop it back out.
    """

    # #921: strategy-position and contribution writes live on the dedicated
    # collections client, not on the trading-store client passed in here
    # (TradingStoreClient has none of these methods).
    from shared.mysql_client import position_client as strategy_client

    async def _retry_create_position(**kwargs: Any) -> Any:
        return await client.create_position(kwargs)

    async def _retry_update_position(**kwargs: Any) -> Any:
        position_id = str(kwargs.pop("_retry_position_id", ""))
        return await client.update_position(position_id, kwargs)

    async def _retry_create_strategy_position(**kwargs: Any) -> Any:
        kwargs.pop("_retry_position_id", None)
        return await strategy_client.create_strategy_position(kwargs)

    async def _retry_create_contribution(**kwargs: Any) -> Any:
        kwargs.pop("_retry_position_id", None)
        return await strategy_client.create_position_contribution(kwargs)

    async def _retry_update_strategy_position(**kwargs: Any) -> Any:
        spid = str(kwargs.pop("_retry_position_id", ""))
        return await strategy_client.update_strategy_position(spid, kwargs)

    async def _retry_update_contribution(**kwargs: Any) -> Any:
        # Keyed by strategy_position_id; the client enforces close_seq at the
        # write, so a stale retry is a no-op.
        spid = str(kwargs.pop("_retry_position_id", ""))
        return await strategy_client.update_position_contribution(spid, kwargs)

    async def _retry_update_position_risk_orders(**kwargs: Any) -> Any:
        position_id = str(kwargs.pop("_retry_position_id", ""))
        return await client.update_position_risk_orders(position_id, kwargs)

    async def _retry_upsert_position(**kwargs: Any) -> Any:
        kwargs.pop("_retry_position_id", None)
        return await client.upsert_position(kwargs)

    queue.register("create_position", _retry_create_position)
    queue.register("create_strategy_position", _retry_create_strategy_position)
    queue.register("create_position_contribution", _retry_create_contribution)
    queue.register("update_position", _retry_update_position)
    queue.register("update_position_risk_orders", _retry_update_position_risk_orders)
    queue.register("upsert_position", _retry_upsert_position)
    queue.register("update_strategy_position", _retry_update_strategy_position)
    queue.register("update_position_contribution", _retry_update_contribution)


# Module-level singleton — wired up in api.py startup
persist_retry_queue = PersistRetryQueue()
