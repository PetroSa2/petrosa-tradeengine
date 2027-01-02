"""Strategy-layer position reconciliation (#480).

The :class:`PositionReconciler` family already reconciles the aggregated
``PositionManager`` against Binance.  This module is its analogue for the
``StrategyPositionManager`` — the per-signal virtual tracker — and exists
because the 2026-06-18 testnet diagnosis surfaced 9 ghost strategy
positions that no exchange-layer reconciler could see.

Behaviour
---------
On each pass:

1. Pull all open strategy positions from ``StrategyPositionManager``.
2. Pull the authoritative position view from ``ExchangeTruthStore``.
3. For every strategy position whose ``(symbol, side)`` is absent from the
   exchange view AND whose ``entry_time`` is older than ``min_age_seconds``,
   call ``StrategyPositionManager.evict_ghost_position`` and increment
   ``strategy_position_ghost_evicted_total``.

#831: before evicting, the reconciler reads the symbol's trade history
(``GET /fapi/v1/userTrades`` through the injected ``fills_fetcher``) and hands
the closing fills to :func:`attribute_closing_fills`, so the closed row carries
the exchange's realized P&L, or says why it can't (``unattributed`` /
``missing``).

Read-only with respect to Binance — the reconciler never places or cancels
orders.  Its only side effect is removing already-orphaned strategy rows
from the in-memory tracker and journaling the eviction to Data Manager.

AC1: startup pass.
AC2: periodic 60s task (configurable via ``interval_seconds``).
AC4: regression test in ``tests/test_strategy_position_reconciler.py``.

The reconciler intentionally does **not** depend on ``TE_EXCHANGE_TRUTH_STORE_ENABLED``
— the flag governs *risk reads* (#459) where a wrong source can mis-size
a new trade.  Ghost eviction is purely housekeeping: if the store is
populated, ghosts are real; if not, we skip the pass (no-op).  This means
the reconciler is always-on regardless of the flag.
"""

from __future__ import annotations

import asyncio
import logging
import time
from datetime import datetime
from typing import TYPE_CHECKING, Any

from shared.constants import UTC
from tradeengine.external_close_fills import (
    FillsFetcher,
    fetch_closure,
    leg_exit_reason,
    position_open_ms,
)
from tradeengine.metrics import (
    strategy_position_ghost_evicted_total,
    strategy_position_ghost_gauge,
    strategy_position_persisted_uncovered_gauge,
    strategy_position_reconcile_runs_total,
)

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable

    from tradeengine.exchange_truth_store import ExchangeTruthStore, PositionSnapshot
    from tradeengine.strategy_position_manager import StrategyPositionManager

logger = logging.getLogger(__name__)

_DEFAULT_INTERVAL_SECONDS = 60
_DEFAULT_MIN_AGE_SECONDS = 300  # 5 minutes
# #1059: how often, and how far apart, a pass looks again for the leg that closed a side.
_LEG_LOOKS = 10
_LEG_LOOK_SECONDS = 1.0


def _position_age_seconds(position: dict, now: datetime) -> float:
    """Return the age of a strategy position in seconds.

    Positions without an ``entry_time`` (legacy rows) are treated as
    arbitrarily old so they are eligible for eviction.
    """
    entry_time = position.get("entry_time")
    if entry_time is None:
        return float("inf")
    if isinstance(entry_time, str):
        try:
            entry_time = datetime.fromisoformat(entry_time)
        except ValueError:
            return float("inf")
    if entry_time.tzinfo is None:
        entry_time = entry_time.replace(tzinfo=UTC)
    return max(0.0, (now - entry_time).total_seconds())


def _has_matching_exchange_position(
    strategy_position: dict,
    exchange_positions: dict[tuple[str, str], PositionSnapshot],
) -> bool:
    """True when the strategy position's (symbol, side) has a live exchange
    counterpart.

    Hedge mode keys are ``(symbol, "LONG")`` / ``(symbol, "SHORT")`` and
    match directly.  One-way mode keys are ``(symbol, "BOTH")``.

    #505: the one-way branch previously inferred direction from the *sign* of
    the snapshot quantity (``positive = LONG, negative = SHORT``). Live Binance
    ``positionRisk`` during the 2026-07-16 incident returned a SHORT with a
    *positive* ``positionAmt`` (9470.2), so a real short failed the
    ``snap.quantity < 0`` test and was mis-classified as a ghost — putting it at
    risk of eviction. The strategy row's explicit ``side`` is authoritative, so
    a single one-way snapshot with a non-zero magnitude matches the strategy's
    declared side regardless of the sign the live data happens to carry.
    """
    symbol = strategy_position.get("symbol")
    side = str(strategy_position.get("side", "")).upper()
    if not symbol or side not in ("LONG", "SHORT"):
        # Defensive: malformed strategy position.  Treat as ghost-eligible
        # so the reconciler can drop the bad row instead of carrying it
        # forever.
        return False

    if (symbol, side) in exchange_positions:
        return True

    snap = exchange_positions.get((symbol, "BOTH"))
    if snap is None:
        return False
    # One-way (BOTH) mode: a symbol has at most one net position, so any
    # non-zero magnitude under the (symbol, "BOTH") key is *that* position.
    # Trust the strategy row's explicit side rather than the snapshot sign,
    # which live data (see #505) has been observed to violate for SHORTs.
    return snap.quantity != 0


class StrategyPositionReconciler:
    """Periodic ghost-eviction reconciler for ``StrategyPositionManager``."""

    def __init__(
        self,
        strategy_pos_manager: StrategyPositionManager,
        store: ExchangeTruthStore,
        interval_seconds: int = _DEFAULT_INTERVAL_SECONDS,
        min_age_seconds: int = _DEFAULT_MIN_AGE_SECONDS,
        fills_fetcher: FillsFetcher | None = None,
        persisted_loader: Callable[[], Awaitable[list[dict[str, Any]]]] | None = None,
        leg_fill_pending: Callable[[str], bool] | None = None,
    ) -> None:
        self._manager = strategy_pos_manager
        self._store = store
        self._fills_fetcher = fills_fetcher
        # #837: reads the persisted open rows once, on the first pass with a ready store.
        self._persisted_loader = persisted_loader
        self._hydrated = persisted_loader is None
        # #1059: whether the side ("SYMBOL_LONG") still has a pair whose filled leg was not read yet.
        self._leg_fill_pending = leg_fill_pending
        self._interval = max(1, int(interval_seconds))
        self._min_age = max(0, int(min_age_seconds))
        self._task: asyncio.Task | None = None  # type: ignore[type-arg]
        self._running: bool = False

    @property
    def interval_seconds(self) -> int:
        return self._interval

    @property
    def min_age_seconds(self) -> int:
        return self._min_age

    async def start(self) -> None:
        """Launch the reconcile loop after running one immediate pass."""
        if self._task is not None and not self._task.done():
            return
        self._running = True
        # AC1: startup pass before the periodic loop kicks in so ghosts
        # left over from the previous boot get cleaned up immediately.
        # #1059: it does not wait for a leg, so it never holds up the start of the engine.
        await self.reconcile_once(leg_looks=0)
        self._task = asyncio.create_task(
            self._loop(), name="strategy-position-reconciler"
        )
        logger.info(
            "StrategyPositionReconciler started (interval=%ds, min_age=%ds)",
            self._interval,
            self._min_age,
        )

    async def stop(self) -> None:
        self._running = False
        if self._task is not None and not self._task.done():
            self._task.cancel()
            try:
                await self._task
            except asyncio.CancelledError:
                pass
        self._task = None
        logger.info("StrategyPositionReconciler stopped")

    async def _loop(self) -> None:
        took = 0.0
        while self._running:
            try:
                # #1059: a pass that waited for a leg does not push the next one back.
                await asyncio.sleep(max(1.0, self._interval - took))
            except asyncio.CancelledError:
                raise
            if not self._running:
                break
            started = time.monotonic()
            try:
                await self.reconcile_once()
            except asyncio.CancelledError:
                raise
            except Exception:
                logger.exception("StrategyPositionReconciler loop pass failed")
            took = time.monotonic() - started

    async def _hydrate_persisted_rows(self) -> None:
        """#837: load the persisted open rows a restart left out of memory, covered rows only.

        Only rows that cover the exchange's quantity on their (symbol, side), newest first (the
        re-base plan), are loaded, so the normal close paths and this reconciler see them. The rest
        are counted on ``strategy_position_persisted_uncovered`` and logged, never loaded (they
        would absorb today's exit fills) and never closed here: the audited one-shot re-base does
        that. A failed read is retried on the next pass.
        """
        from decimal import Decimal

        from tradeengine.strategy_position_rebase import plan_rebase

        assert self._persisted_loader is not None
        try:
            rows = await self._persisted_loader()
        except Exception as exc:
            logger.warning(
                "StrategyPositionReconciler: persisted rows not readable: %s", exc
            )
            return
        exchange_quantities = {
            key: Decimal(str(abs(snap.quantity)))
            for key, snap in self._store.get_positions().items()
            if snap.quantity
        }
        plans = plan_rebase(
            rows, exchange_quantities, datetime.now(UTC), grace_seconds=self._min_age
        )
        loaded = 0
        uncovered: dict[str, int] = {}
        for plan in plans:
            for entry in plan.keep:
                spid = str(entry["row"]["strategy_position_id"])
                if spid not in self._manager.strategy_positions:
                    self._manager.strategy_positions[spid] = dict(entry["row"])
                    loaded += 1
            if plan.close:
                reason = str(plan.reason)
                uncovered[reason] = uncovered.get(reason, 0) + len(plan.close)
        for reason in ("no_exchange_position", "exceeds_exchange_quantity"):
            strategy_position_persisted_uncovered_gauge.labels(reason=reason).set(
                uncovered.get(reason, 0)
            )
        self._hydrated = True
        logger.warning(
            "StrategyPositionReconciler: persisted open rows read=%d loaded=%d uncovered=%s",
            len(rows),
            loaded,
            uncovered,
        )

    def _leg_unread(self, pos: dict[str, Any]) -> bool:
        """Whether a leg may have closed this row's side and its monitor has not named it yet (#1059).

        Not when the side is held again: the old rows then close at once, before an exit for one of
        them can sell a part of the new position.
        """
        side_key = f"{pos.get('symbol')}_{str(pos.get('side', '')).upper()}"
        return (
            self._leg_fill_pending is not None
            and self._leg_fill_pending(side_key)
            and not _has_matching_exchange_position(pos, self._store.get_positions())
        )

    async def _evict(
        self, rows: list[dict[str, Any]], open_positions: list[dict[str, Any]]
    ) -> int:
        """Close ``rows``, whose sides were seen flat; returns how many were still there to close."""
        # Oldest first: the first read per symbol starts early enough to
        # cover every later ghost on it (fetch_closure's per-pass cache).
        rows.sort(key=lambda p: position_open_ms(p) or 0)
        trades_cache: dict[str, tuple[int, list[dict[str, Any]] | str]] = {}
        evicted = 0
        for pos in rows:
            spid = str(pos["strategy_position_id"])
            closure = await fetch_closure(
                self._fills_fetcher,
                pos,
                open_positions,
                trades_cache,
                # #831: positions sharing a symbol and side that all close in this
                # pass split the fills pro rata; a sibling still open keeps it refused.
                closing_group=rows,
            )
            reason = (
                leg_exit_reason(str(pos.get("symbol")), closure)
                or "no_exchange_position"
            )
            ok = await self._manager.evict_ghost_position(
                strategy_position_id=spid,
                reason=reason,
                closure=closure,
            )
            if ok:
                strategy_position_ghost_evicted_total.labels(
                    symbol=str(pos.get("symbol", "unknown")),
                    side=str(pos.get("side", "unknown")),
                    reason=reason,
                ).inc()
                evicted += 1
        return evicted

    async def reconcile_once(self, leg_looks: int | None = None) -> dict[str, int]:
        """Run one reconciliation pass.

        The rows to close are chosen once, when their side is seen flat. Only rows whose closing leg
        may not be read yet wait, at most ``leg_looks`` looks (#1059); every other row closes first.

        Returns a summary dict ``{open, ghosts, evicted, skipped_young}``.
        Never raises — exceptions are recorded against the runs counter.
        """
        try:
            if not getattr(self._store, "is_ready", False):
                strategy_position_reconcile_runs_total.labels(
                    result="skipped_store_not_ready"
                ).inc()
                return {"open": 0, "ghosts": 0, "evicted": 0, "skipped_young": 0}

            if not self._hydrated:
                await self._hydrate_persisted_rows()

            open_positions = self._manager.get_all_open_strategy_positions()
            exchange_positions = self._store.get_positions()
            now = datetime.now(UTC)

            ghosts = 0
            evicted = 0
            skipped_young = 0
            evictable: list[dict[str, Any]] = []

            for pos in open_positions:
                if _has_matching_exchange_position(pos, exchange_positions):
                    continue
                ghosts += 1
                age = _position_age_seconds(pos, now)
                if age < self._min_age:
                    skipped_young += 1
                    continue
                if not pos.get("strategy_position_id"):
                    continue
                evictable.append(pos)

            for looks_left in range(
                _LEG_LOOKS if leg_looks is None else leg_looks, -1, -1
            ):
                waiting = [p for p in evictable if looks_left and self._leg_unread(p)]
                due = [p for p in evictable if p not in waiting]
                evicted += await self._evict(due, open_positions)
                if not waiting:
                    break
                await asyncio.sleep(_LEG_LOOK_SECONDS)
                # Same rows, newest values. One the leg's own close took keeps its share of the
                # fills and is not closed again; one opened meanwhile is not among them.
                held = {
                    p.get("strategy_position_id"): p
                    for p in self._manager.get_all_open_strategy_positions()
                }
                evictable = [held.get(p["strategy_position_id"], p) for p in waiting]

            strategy_position_ghost_gauge.set(ghosts)
            strategy_position_reconcile_runs_total.labels(result="ok").inc()
            if ghosts:
                logger.info(
                    "StrategyPositionReconciler: open=%d ghosts=%d evicted=%d skipped_young=%d",
                    len(open_positions),
                    ghosts,
                    evicted,
                    skipped_young,
                )
            return {
                "open": len(open_positions),
                "ghosts": ghosts,
                "evicted": evicted,
                "skipped_young": skipped_young,
            }
        except Exception:
            logger.exception("StrategyPositionReconciler pass failed")
            strategy_position_reconcile_runs_total.labels(result="error").inc()
            return {"open": 0, "ghosts": 0, "evicted": 0, "skipped_young": 0}
