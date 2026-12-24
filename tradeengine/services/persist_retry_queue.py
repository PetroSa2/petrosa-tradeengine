"""
Failed-write reconciliation/retry path for position persistence.

Provides a bounded in-memory queue that re-attempts position writes that
failed after HTTP-level retries.  Persistent writes require an external
durable store (NATS JetStream or a pending_writes table) — see #448 note.
Closes #448 Task 1.6.
"""

from __future__ import annotations

import asyncio
import contextvars
import json
import logging
import random
import re
import time
from collections.abc import Callable, Coroutine
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any

from prometheus_client import Counter

from shared.position_identity import without_identity_downgrade
from shared.retry import PersistResult
from tradeengine.services.data_manager_client import APIError

logger = logging.getLogger(__name__)

# te#931: failed writes persisted in data-manager's pending-writes store, and what became of each replay.
pending_write_outcome_total = Counter(
    "tradeengine_pending_write_outcome_total",
    "Durable pending position writes by outcome (persisted, applied, terminal, abandoned, retry)",
    ["op", "outcome"],
)
# True while the queue itself replays a write. The store client diverts live writes behind a queued one, and a
# replay must never be diverted back into the queue.
replaying: contextvars.ContextVar[bool] = contextvars.ContextVar(
    "persist_retry_replaying", default=False
)
# Ops replayed as a version compare-and-set PATCH; every other op goes through its registered handler.
_CAS_OPS = ("update_position", "update_position_risk_orders")
# Rows per claim. Each row waits behind the previous one, so the whole claim must finish inside the lease.
_CLAIM_LIMIT = 5
_DURABLE_CREATE_ATTEMPTS = 20
# data-manager's lease is 60 s. Stop starting rows past this age of the claim, and cut a row off at the deadline.
_LEASE_WORK_SECONDS = 45.0
_MIN_ROW_SECONDS = 5.0
_CAS_READ_ATTEMPTS = 3
# Whole-queue backoff after a retryable failure, so a data-manager outage does not burn the row attempt cap.
_REPLAY_BACKOFF_BASE = 2.0
_REPLAY_BACKOFF_CAP = 60.0
_MAX_PASSES = 20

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


def _json_default(value: Any) -> Any:
    """JSON form of values a position write can carry; datetimes become UTC ISO strings."""
    if isinstance(value, datetime):
        return _utc_iso(value)
    return str(value)


def _utc_iso(value: datetime) -> str:
    if value.tzinfo is None:
        value = value.replace(tzinfo=UTC)
    return value.astimezone(UTC).isoformat()


def _same_value(stored: Any, wanted: Any) -> bool:
    """Equal after normalising datetimes (and ISO strings) to UTC ISO and numbers to float."""
    if stored == wanted:
        return True
    if isinstance(stored, bool) or isinstance(wanted, bool):
        return False
    if isinstance(stored, int | float) and isinstance(wanted, int | float):
        return float(stored) == float(wanted)

    def as_datetime(value: Any) -> datetime | None:
        if isinstance(value, datetime):
            return value if value.tzinfo else value.replace(tzinfo=UTC)
        if isinstance(value, str):
            try:
                parsed = datetime.fromisoformat(value)
            except ValueError:
                return None
            return parsed if parsed.tzinfo else parsed.replace(tzinfo=UTC)
        return None

    a, b = as_datetime(stored), as_datetime(wanted)
    return a is not None and b is not None and a == b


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
        # One lock per position: seq assignment and create happen together, so rows of a position are created
        # in seq order. shortcut: the dict grows with distinct positions per process, upgrade if that matters.
        self._pos_locks: dict[str, asyncio.Lock] = {}
        self._seq: dict[
            str, int
        ] = {}  # position_id -> last seq handed out by this process
        # Which positions have writes waiting, from three sources (te#931):
        # - creates this process started and data-manager has not confirmed (set before any await in enqueue);
        # - creates confirmed after the last open-count snapshot began (the snapshot may not include them);
        # - data-manager's own open count per position, reloaded every drain pass and at start.
        # Until the first snapshot loads (or when it was truncated) every position counts as queued, so after a
        # restart no live write can overtake rows that were queued before it.
        self._inflight: dict[str, int] = {}
        self._created_at: dict[str, float] = {}
        self._remote_open: dict[str, int] = {}
        self._remote_known = False
        self._backoff_until = 0.0
        self._backoff_level = 0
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
            or self._durable_open_now(position_id)
            or any(pw.position_id == position_id for pw in self._queue._queue)  # type: ignore[attr-defined]
            or any(pw.position_id == position_id for pw in self._draining)
        )

    def has_queued(self, position_id: str) -> bool:
        """True while a write for *position_id* is waiting to be replayed (not for a terminal loss).

        The store client uses this to send a live write behind the queued ones, so an older queued write can
        never land over newer live state.
        """
        return (
            self._durable_open_now(position_id)
            or any(pw.position_id == position_id for pw in self._queue._queue)  # type: ignore[attr-defined]
            or any(pw.position_id == position_id for pw in self._draining)
        )

    def _durable_open_now(self, position_id: str) -> bool:
        if self._pending_client is None:
            return False
        return (
            not self._remote_known
            or self._inflight.get(position_id, 0) > 0
            or position_id in self._created_at
            or self._remote_open.get(position_id, 0) > 0
        )

    async def refresh_open(self) -> bool:
        """Reload data-manager's open pending rows per position. False (and every position counted as
        queued) when it cannot be read or the list was cut short."""
        if self._pending_client is None:
            return True
        started = time.monotonic()
        try:
            counts, truncated = await self._pending_client.open_counts()
        except Exception as exc:
            if getattr(exc, "status_code", None) == 404:
                # data-manager without GET /pending-writes/open (an older deploy): we cannot see what is
                # queued, so every live write queues. Safe, only slower; deploy data-manager first.
                logger.error(
                    "Pending write open counts route missing (404); queueing every live write"
                )
            else:
                logger.warning("Pending write open counts unavailable: %s", exc)
            self._remote_known = False
            return False
        self._remote_open = {pid: n for pid, n in counts.items() if n > 0}
        self._remote_known = not truncated
        # A create confirmed before this read began is in the snapshot now.
        self._created_at = {
            pid: at for pid, at in self._created_at.items() if at >= started
        }
        return self._remote_known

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
            # Pending from this very call, not from when the background create finishes.
            self._mark_open(pw.position_id)
            task = loop.create_task(self._persist_durable(pw))
            self._persist_tasks.add(task)
            task.add_done_callback(self._persist_tasks.discard)
            return True
        return self._enqueue_memory(pw)

    def _mark_open(self, position_id: str) -> None:
        self._inflight[position_id] = self._inflight.get(position_id, 0) + 1

    def _create_done(self, position_id: str, persisted: bool) -> None:
        left = self._inflight.get(position_id, 0) - 1
        if left > 0:
            self._inflight[position_id] = left
        else:
            self._inflight.pop(position_id, None)
        if persisted:
            self._created_at[position_id] = time.monotonic()

    def _finish_durable(self, position_id: str) -> None:
        """A replayed row is acked or final: count it off data-manager's snapshot until the next reload."""
        left = self._remote_open.get(position_id, 0) - 1
        if left > 0:
            self._remote_open[position_id] = left
        else:
            self._remote_open.pop(position_id, None)

    async def _next_seq(self, position_id: str) -> int:
        """Per-position monotonic seq: one above the position's durable version the first time, then counting on."""
        last = self._seq.get(position_id)
        if last is None:
            try:
                found = await self._store.get_position_with_version(position_id)
            except Exception:
                found = None
            # Unknown position (or unreadable version): start from the clock in seconds, which only grows.
            last = found[1] if found is not None else time.time_ns() // 1_000_000_000
        seq = last + 1
        self._seq[position_id] = seq
        return seq

    async def _persist_durable(self, pw: PendingWrite) -> None:
        lock = self._pos_locks.setdefault(pw.position_id, asyncio.Lock())
        try:
            async with lock:
                payload = {
                    "data": json.loads(json.dumps(pw.data, default=_json_default)),
                    "symbol": pw.symbol,
                    "order_id": pw.order_id,
                    "trade_id": pw.trade_id,
                    "idempotency_key": pw.idempotency_key,
                    "last_error": pw.last_error[:200],
                }
                for _ in range(_DURABLE_CREATE_ATTEMPTS):
                    seq = await self._next_seq(pw.position_id)
                    try:
                        await self._pending_client.create(
                            pw.operation, pw.position_id, seq, payload
                        )
                        break
                    except APIError as exc:
                        if exc.status_code != 409:
                            raise
                        # Another pod or an older run used this seq for a different write: take the next one.
                else:
                    raise RuntimeError("no free seq for pending write")
            self._create_done(pw.position_id, persisted=True)
            pending_write_outcome_total.labels(pw.operation, "persisted").inc()
        except Exception as exc:
            logger.error(
                "Durable pending write failed for %s %s (%s); keeping it in memory",
                pw.operation,
                pw.position_id,
                exc,
            )
            self._create_done(pw.position_id, persisted=False)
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
        token = replaying.set(True)
        try:
            result = await fn(**pw.data)
            ok = getattr(result, "ok", bool(result))
            return bool(ok)
        except Exception as exc:
            pw.last_error = str(exc)
            return False
        finally:
            replaying.reset(token)

    async def _apply_cas(self, position_id: str, data: dict[str, Any]) -> None:
        """PATCH with the version read just now. Already-applied fields (a lost ack) count as applied.

        A 409 here means a writer slipped in between the read and the PATCH: read again. 404 is final.
        """
        for _ in range(_CAS_READ_ATTEMPTS):
            found = await self._store.get_position_with_version(position_id)
            if found is None:
                raise APIError("position not found", status_code=404)
            doc, version = found
            # A write queued before the row got its real strategy must not take it away again (#961).
            data = without_identity_downgrade(data, doc)
            if all(_same_value(doc.get(key), value) for key, value in data.items()):
                return
            try:
                await self._store.cas_update_position(position_id, data, version)
                return
            except APIError as exc:
                if exc.status_code != 409:
                    raise
        raise APIError("position version kept moving", status_code=503)

    async def _apply_durable(
        self, op: str, position_id: str, payload: dict[str, Any]
    ) -> None:
        """Replay one pending write. Raises APIError (404 is final) or another error (retryable)."""
        data = dict(payload.get("data") or {})
        if op in _CAS_OPS:
            data.pop("_retry_position_id", None)
            await self._apply_cas(position_id, data)
            return
        fn = self._write_fns.get(op)
        if fn is None:
            raise APIError(f"no handler for operation {op}", status_code=404)
        token = replaying.set(True)
        try:
            result = await fn(**dict(payload.get("data") or {}))
        finally:
            replaying.reset(token)
        if getattr(result, "ok", bool(result)):
            return
        if getattr(result, "status_code", None) == 409:
            return  # the row already exists: a lost ack, not a loss
        raise RuntimeError(getattr(result, "error", "") or "write failed")

    async def _replay_durable(
        self, row: dict[str, Any], deadline: float | None = None
    ) -> str:
        """Replay one claimed row. Returns applied, terminal, retry or abandoned."""
        key = str(row["idempotency_key"])
        token = int(row["fencing_token"])
        op = str(row["op"])
        position_id = str(row["position_id"])
        client = self._pending_client
        retry = False
        reason = ""
        try:
            timeout = (
                None if deadline is None else max(deadline - time.monotonic(), 0.1)
            )
            await asyncio.wait_for(
                self._apply_durable(op, position_id, row.get("payload") or {}),
                timeout,
            )
            outcome = "applied"
        except TimeoutError:
            # Not finished inside our lease: leave the claim to expire. A rerun is safe (see _apply_cas).
            pending_write_outcome_total.labels(op, "abandoned").inc()
            logger.warning(
                "Pending write %s ran out of lease time; left for reclaim", key
            )
            return "abandoned"
        except APIError as exc:
            reason = f"{exc.status_code}: {exc}"
            if exc.status_code == 404:
                outcome = "terminal"
            else:
                outcome, retry = "retry", True
        except Exception as exc:
            outcome, retry, reason = "retry", True, f"{type(exc).__name__}: {exc}"
        try:
            parked = False
            if outcome == "applied":
                await client.ack(key, self._owner, token)
            else:
                status = await client.fail(
                    key, self._owner, token, reason or "unknown", retry
                )
                # A retryable failure at data-manager's attempt cap comes back as failed: it is a loss now.
                parked = retry and status == "failed"
        except APIError as exc:
            if exc.status_code == 409:
                # Our lease was taken over: the other holder owns this row now.
                pending_write_outcome_total.labels(op, "abandoned").inc()
                logger.warning(
                    "Pending write %s claim abandoned (stale token): %s", key, exc
                )
                return "abandoned"
            logger.error("Pending write %s %s not recorded: %s", key, outcome, exc)
            return "abandoned"
        except Exception as exc:
            logger.error("Pending write %s %s not recorded: %s", key, outcome, exc)
            return "abandoned"
        if parked:
            outcome = "terminal"
            reason = f"attempt cap reached ({reason})"
        pending_write_outcome_total.labels(op, outcome).inc()
        if outcome == "applied":
            self.never_persisted.discard(position_id)
            self._finish_durable(position_id)
            return outcome
        if outcome == "terminal":
            logger.error(
                "Pending write %s %s for position %s is final (%s); needs reconciliation",
                key,
                op,
                position_id,
                reason,
            )
            self.never_persisted.add(position_id)
            self._finish_durable(position_id)
        return outcome

    def _note_backoff(self, ok: bool) -> None:
        if ok:
            self._backoff_level = 0
            self._backoff_until = 0.0
            return
        self._backoff_level += 1
        delay = min(_REPLAY_BACKOFF_BASE**self._backoff_level, _REPLAY_BACKOFF_CAP)
        self._backoff_until = time.monotonic() + delay

    async def _drain_durable(self) -> None:
        """Leader-only passes over claimable pending writes; stops on empty, on a failure (with backoff) or
        on lost leadership."""
        if self._pending_client is None:
            return
        for _ in range(_MAX_PASSES):
            if not self._is_leader() or time.monotonic() < self._backoff_until:
                return
            try:
                rows = await self._pending_client.claim(self._owner, _CLAIM_LIMIT)
            except Exception as exc:
                logger.warning("Pending write claim failed: %s", exc)
                self._note_backoff(False)
                return
            if not rows:
                return
            deadline = time.monotonic() + _LEASE_WORK_SECONDS
            outcomes: list[str] = []
            for row in rows:
                # Rows of one position are never in the same claim, so each can go on its own.
                if (
                    not self._is_leader()
                    or deadline - time.monotonic() < _MIN_ROW_SECONDS
                ):
                    break  # leave the rest to lease expiry
                outcomes.append(await self._replay_durable(row, deadline))
            if len(outcomes) < len(rows) or any(
                o in ("retry", "abandoned") for o in outcomes
            ):
                self._note_backoff(False)
                return
            self._note_backoff(True)

    async def _drain_loop(self) -> None:
        """Background task: drain the queue with back-off."""
        while True:
            await asyncio.sleep(self._drain_interval)
            await self.refresh_open()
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


def divert_behind_queue(
    operation: str, position_id: str, data: dict[str, Any], symbol: str = ""
) -> PersistResult | None:
    """Send a live write behind the queued ones for the same id (te#931).

    While an older write for the id waits in the retry queue, a live write that went straight to data-manager
    would land first and the older one would then overwrite it. So it joins the queue and replays in order.
    Returns None when nothing is queued for the id (or when the queue itself is replaying).
    shortcut: the check and the direct write are not atomic, and another pod's new rows show up only at its
    next open-count reload, so a write in that window can still be overtaken once; upgrade by having
    data-manager refuse direct writes while open rows exist.
    """
    queue = persist_retry_queue
    if not position_id or replaying.get() or not queue.has_queued(position_id):
        return None
    queued = queue.enqueue(
        PendingWrite(
            operation=operation,
            data={**data, "_retry_position_id": position_id},
            symbol=symbol,
            position_id=position_id,
            last_error="queued behind earlier pending writes",
        )
    )
    if not queued:
        return PersistResult(
            ok=False,
            error="pending write queue full",
            reason="transient",
            operation=operation,
            position_id=position_id,
        )
    return PersistResult(
        ok=True,
        operation=operation,
        symbol=symbol,
        position_id=position_id,
        extra={"queued": True},
    )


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
