"""
Position Manager - Tracks positions and enforces risk limits through data-manager.
"""

import asyncio
import logging
import math
import time
import zlib
from datetime import date, datetime
from decimal import Decimal, InvalidOperation
from types import SimpleNamespace
from typing import Any

from contracts.order import TradeOrder
from shared.audit import audit_logger
from shared.config import Settings
from shared.constants import (
    MAX_DAILY_LOSS_PCT,
    MAX_PORTFOLIO_EXPOSURE_PCT,
    MAX_POSITION_SIZE_PCT,
    RISK_MANAGEMENT_ENABLED,
    SUPPORTED_SYMBOLS,
    TE_EXCHANGE_TRUTH_STORE_ENABLED,
    UTC,
)
from shared.fees import fee_cost_usdt
from shared.position_identity import known_strategy, without_identity_downgrade
from shared.trading_store_client import trading_store
from tradeengine.entry_fills import EntryFillAggregator
from tradeengine.exchange_truth_store import ExchangeTruthStore
from tradeengine.exposure_caps import (
    caps_mode,
    check_projection,
    leg_stop_risk,
    net_cap,
    risk_budget,
    risk_inputs_cache,
    snapshot as caps_snapshot,
    stress_quantile,
)
from tradeengine.json_safe import json_safe
from tradeengine.metrics import (
    algo_orders_open,
    close_fill_unknown_fee_total,
    current_position_size,
    daily_pnl_persist_failures_consecutive,
    entry_fill_persist_dropped_total,
    entry_fill_persist_failed_total,
    entry_fill_unknown_fee_total,
    exchange_truth_shadow_delta_total,
    exposure_cap_check_errors_total,
    net_exposure_cap_ratio,
    net_exposure_ratio,
    net_exposure_verify_total,
    otel_algo_orders_open,
    otel_position_sync_duration_seconds,
    otel_position_sync_record_outcomes_total,
    otel_position_sync_records,
    otel_position_sync_total,
    otel_realized_loss_usd,
    otel_risk_at_stop_usd,
    portfolio_exposure_cap_ratio,
    portfolio_exposure_ratio,
    position_close_patch_404_total,
    position_close_persist_failures_total,
    position_commission_usd,
    position_duration_seconds,
    position_entry_price,
    position_exit_price,
    position_pnl_percentage,
    position_pnl_usd,
    position_roi,
    positions_breakeven_total,
    positions_closed_total,
    positions_losing_total,
    positions_opened_total,
    positions_unknown_pnl_total,
    positions_winning_total,
    realized_loss_usd,
    risk_at_stop_usd,
    total_daily_pnl_usd,
    total_position_value_usd,
    total_realized_pnl_usd,
    total_unrealized_pnl_usd,
)
from tradeengine.services.execution_event_publisher import (
    close_part_id,
    execution_event_publisher,
)
from tradeengine.services.persist_retry_queue import PendingWrite, persist_retry_queue

logger = logging.getLogger(__name__)
position_client = trading_store

# A closed record stays in memory this long after its exit, so the open-row reconciler can join the
# row a stop closed by itself to the group that stop flattened (#951). The reconcile apply runs
# about 100 s after the stop; one hour leaves room for a missed pass.
CLOSED_RECORD_RETENTION_S = 3600
# Passes (one a minute) a late stop P&L is offered to the store before it is given up with an ERROR (#1032).
LATE_CORRECTION_TRIES = 60
# Seconds all late corrections of one pass may take together: the check for positions without a stop waits (#1043).
LATE_CORRECTION_LIMIT_S = 10.0
# Seconds the loss check, and so an order, waits for the repeat of unconfirmed day totals (#1045).
DAY_TOTAL_REPEAT_LIMIT_S = 2.0
# A closed record is kept past the window until a reconcile pass has finished after its exit (a
# delayed or failing reconciler must not lose it); this hard bound keeps memory bounded.
CLOSED_RECORD_MAX_RETENTION_S = 24 * 3600


def _decimal(value: Any, default: str = "0") -> Decimal:
    try:
        return Decimal(str(value if value is not None else default))
    except (InvalidOperation, ValueError):
        return Decimal(default)


NET_CAP_VERIFY_SECONDS = 60.0
NET_CAP_VERIFY_TIMEOUT_SECONDS = 3.0


def _finite(value: Any) -> float:
    """``value`` as a float (missing or empty is 0); raise on nan or inf."""
    number = float(value or 0.0)
    if not math.isfinite(number):
        raise ValueError(f"non-finite exchange value: {value!r}")
    return number


def _notional_from_exchange(raw: list[dict[str, Any]]) -> dict[str, dict[str, float]]:
    """Per symbol gross and signed net notional (USD) from Binance position-risk rows."""
    out: dict[str, dict[str, float]] = {}
    for row in raw:
        quantity = _finite(row.get("positionAmt"))
        if abs(quantity) < 1e-9:
            continue
        side = str(row.get("positionSide", "BOTH")).upper()
        short = side == "SHORT" or (side == "BOTH" and quantity < 0)
        # No usable mark price: fall back to the exchange notional, then the entry price. A position with
        # none of them cannot be measured, so raise and let the caller reject (fail closed).
        # A nan or inf in any of them raises too: nan passes every comparison and never exceeds a cap.
        mark = _finite(row.get("markPrice"))
        notional = (
            abs(quantity) * mark if mark > 0 else abs(_finite(row.get("notional")))
        )
        if notional <= 0:
            notional = abs(quantity) * _finite(row.get("entryPrice"))
        if not math.isfinite(notional) or notional <= 0:
            raise ValueError(
                f"no mark, notional or entry price for {row.get('symbol')}"
            )
        entry = out.setdefault(
            str(row["symbol"]), {"gross": 0.0, "net": 0.0, "long": 0.0, "short": 0.0}
        )
        entry["short" if short else "long"] += notional
        entry["net"] += -notional if short else notional
        entry["gross"] += notional
    return out


def _exchange_position_value(snapshot: Any) -> float:
    quantity = abs(float(snapshot.quantity))
    if not quantity:
        return 0.0
    mark_price = float(snapshot.mark_price or 0.0)
    if mark_price <= 0 and snapshot.entry_price:
        direction = 1.0 if snapshot.side == "LONG" else -1.0
        mark_price = float(snapshot.entry_price) + (
            float(snapshot.unrealized_pnl or 0.0) / quantity * direction
        )
    return quantity * (mark_price or float(snapshot.entry_price))


class ConfigUnavailable(Exception):
    """A risk-limit config read failed while the exposure caps are enforced (petrosa-tradeengine#852)."""


class PositionManager:
    """Manages trading positions and risk limits with distributed state management
    using the data-manager API backed by MongoDB."""

    _net_cap_verified_at: float = float("-inf")

    def __init__(self, exchange: Any = None) -> None:
        self.positions: dict[tuple[str, str], dict[str, Any]] = {}
        self.position_records: dict[str, dict[str, Any]] = {}
        # Set by the open-row reconciler when a pass completes; gates pruning of closed records.
        self.last_reconcile_ok_at: datetime | None = None
        self.daily_pnl: float = 0.0
        self._daily_pnl_date: date = datetime.now(UTC).date()
        self._daily_pnl_rollover_lock = asyncio.Lock()
        self._daily_pnl_refresh_stale: bool = True
        self.max_position_size_pct: float = MAX_POSITION_SIZE_PCT
        self.max_daily_loss_pct: float = MAX_DAILY_LOSS_PCT
        self.max_portfolio_exposure_pct: float = MAX_PORTFOLIO_EXPOSURE_PCT
        self.total_portfolio_value: float = 0.0  # Initialized from exchange
        self.available_margin: float = 0.0
        self.equity: float = 0.0
        self.capital_base: str = "available"
        self.capital_base_as_of: datetime | None = None
        self._daily_loss_base: float | None = None
        # True once the base has a confirmed write (or was loaded from the store).
        self._loss_base_persisted = False
        self.last_sync_time: datetime | None = None
        self.sync_lock = asyncio.Lock()
        self._store_sync_task: asyncio.Task[None] | None = None
        self._store_sync_pending = False
        # position_id -> (fingerprint of synced fields, monotonic time of last sync)
        self._synced_fingerprints: dict[str, tuple[tuple, float]] = {}
        self.settings = Settings()
        self.exchange = exchange
        self.portfolio_value_last_update: datetime | None = None
        self.portfolio_value_lock = asyncio.Lock()
        self.rejection_reason: str | None = (
            None  # Set by check_position_limits on rejection
        )
        self._portfolio_exposure_refresh_failed = False
        self._recorded_exit_order_ids: set[str] = set()
        self._recorded_exit_fill_keys: set[tuple[str, str]] = set()
        self._recorded_fill_keys: set[tuple[str, str]] = set()
        # #1032: rows a stop closed with an unknown P&L -> (quantity of that close, P&L known before it).
        # shortcut: memory only, so a restart leaves such a row unknown; store the quantity if that is ever seen.
        self.unpriced_stops: dict[str, tuple[Decimal, Decimal]] = {}
        # Late P&L booked here but not yet taken by the store: position_id -> [correction, fields, tries].
        self._unsent_corrections: dict[str, list[Any]] = {}
        # Fills that open a position, per entry order: VWAP price, summed fee, trade ids (#737)
        self.entry_fills = EntryFillAggregator()
        self._fill_ledger: dict[str, Decimal] = {}
        # Fills booked while a day's stored value was unknown (see _apply_to_ledger).
        self._pending_fills: dict[str, Decimal] = {}
        # Days whose total changed with no confirmed write yet; retried on refresh.
        self._unpersisted_days: set[str] = set()
        # Open writes per day; the value is False once another write of that day overlapped (#1045).
        self._open_day_writes: dict[str, dict[object, bool]] = {}
        self._catch_up_task: asyncio.Task[None] | None = None
        # Exit order id -> quantity whose P&L position rows have booked in the day ledger.
        self._row_booked_exits: dict[str, Decimal] = {}
        # Exit order id -> (day, P&L, quantity) booked without a position row.
        self._rowless_closes: dict[str, tuple[str, Decimal, Decimal]] = {}
        self._store_reachable = False
        self._store_health_task: asyncio.Task[None] | None = None
        self._entry_persist_failures_consecutive = 0
        # AC2 (#459 — 446-C): injected by Dispatcher.initialize() after
        # UserDataStreamConsumer starts; None until then.
        self.exchange_truth_store: ExchangeTruthStore | None = None

    async def initialize(self) -> None:
        """Initialize position manager with the data-manager API."""
        try:
            # Initialize Data Manager connection for position persistence
            try:
                await position_client.connect()
                logger.info("Data Manager client connected for position tracking")

                # Load positions from Data Manager (primary source)
                await self._load_positions_from_store()

                # Load daily P&L from Data Manager
                await self._load_daily_pnl_from_store()

                # Fetch initial portfolio value from exchange
                await self._refresh_portfolio_value()

            except Exception as data_manager_error:
                logger.error(
                    f"Data Manager connection failed: {data_manager_error}. "
                    "Position tracking disabled."
                )
                raise

            # Start periodic sync to Data Manager
            asyncio.create_task(self._periodic_sync())
            self._store_health_task = asyncio.create_task(self._store_health_loop())

            logger.info(
                f"Position manager initialized with {len(self.positions)} positions via Data Manager"
            )
        except Exception as e:
            logger.error(f"Failed to initialize position manager: {e}")
            # Fallback: load from exchange
            await self._load_positions_from_exchange()

    async def _refresh_portfolio_value(self) -> bool:
        """Refresh account balances and select the configured capital base."""
        if not self.exchange:
            logger.warning("No exchange client configured for portfolio value refresh")
            return False

        async with self.portfolio_value_lock:
            now = datetime.now(UTC)
            # Check cache (5s duration as per ticket AC)
            if (
                self.portfolio_value_last_update
                and (now - self.portfolio_value_last_update).total_seconds() < 5
            ):
                return True

            try:
                account_info = await self.exchange.get_account_info()
                available_balance = account_info.get("available_balance")
                total_wallet = account_info.get("total_wallet_balance")
                margin_balance = account_info.get("total_margin_balance")
                if available_balance is not None:
                    self.available_margin = float(available_balance)
                if margin_balance is not None:
                    self.equity = float(margin_balance)
                elif total_wallet is not None:
                    self.equity = float(total_wallet)
                    logger.warning(
                        "total_margin_balance absent — using total_wallet_balance=%s as equity fallback",
                        self.equity,
                    )

                self.capital_base = getattr(
                    self.settings, "te_capital_base", "available"
                )
                if self.capital_base not in {"available", "equity"}:
                    raise ValueError("te_capital_base must be 'available' or 'equity'")
                if self.capital_base == "equity":
                    selected_value = self.equity
                elif available_balance is not None:
                    selected_value = self.available_margin
                elif total_wallet is not None:
                    selected_value = float(total_wallet)
                    logger.warning(
                        "available_balance absent — using total_wallet_balance=%s as available-base fallback",
                        selected_value,
                    )
                else:
                    selected_value = 0.0

                if selected_value > 0:
                    self.total_portfolio_value = selected_value
                    self.capital_base_as_of = now
                    if self._daily_loss_base is None:
                        self._daily_loss_base = selected_value
                        await self._persist_loss_base()
                    self.portfolio_value_last_update = now
                    logger.info(
                        "Capital base updated: base=%s value=$%.2f equity=$%.2f available_margin=$%.2f",
                        self.capital_base,
                        self.total_portfolio_value,
                        self.equity,
                        self.available_margin,
                    )
                    return True

                logger.error(
                    "Failed to extract account capital base from "
                    f"Binance account info. Keys present: {sorted(account_info.keys())}"
                )
                return False
            except Exception as e:
                logger.error(f"Error fetching portfolio value from Binance: {e}")
                return False

    async def close(self) -> None:
        """Close position manager and sync final state"""
        try:
            # The sync writes today only; an unconfirmed past day would be lost with the process.
            await self._catch_up_held_days()
            await self._sync_positions_to_store()
            self._synced_fingerprints.clear()
            if self._store_health_task:
                self._store_health_task.cancel()
                try:
                    await self._store_health_task
                except asyncio.CancelledError:
                    pass
            await position_client.disconnect()
            logger.info("Position manager closed successfully")
        except Exception as e:
            logger.error(f"Error closing position manager: {e}")

    async def _store_health_loop(self) -> None:
        """Refresh data-manager reachability without coupling health requests to I/O."""
        while True:
            try:
                health = await trading_store.health_check()
                self._store_reachable = health.get("status") == "healthy"
            except Exception:
                self._store_reachable = False
            await asyncio.sleep(30)

    async def _load_positions_from_store(self) -> None:
        """Load positions from Data Manager with hedge mode support"""
        try:
            positions_data = await position_client.get_open_positions()
            positions = {}
            position_records = {}

            for doc in positions_data:
                symbol = doc.get("symbol")
                if not symbol:
                    continue
                position_side = doc.get("position_side", "LONG")
                position_key = (symbol, position_side)

                position = {
                    "symbol": symbol,
                    "position_side": position_side,
                    "quantity": float(doc.get("quantity", 0.0)),
                    "avg_price": float(
                        doc.get("avg_price", doc.get("entry_price", 0.0))
                    ),
                    "unrealized_pnl": float(doc.get("unrealized_pnl", 0.0)),
                    "realized_pnl": float(doc.get("realized_pnl", 0.0)),
                    "total_cost": float(doc.get("total_cost", 0.0)),
                    "total_value": float(doc.get("total_value", 0.0)),
                    "entry_time": doc.get("entry_time", datetime.now(UTC)),
                    "last_update": doc.get("last_update", datetime.now(UTC)),
                    "status": doc.get("status", "open"),
                }
                if doc.get("position_id"):
                    record = dict(doc)
                    record.setdefault("avg_price", record.get("entry_price", 0.0))
                    record.setdefault("last_update", record.get("entry_time"))
                    record.setdefault("status", "open")
                    position_records[str(doc["position_id"])] = record
                positions[position_key] = position

            self.position_records = position_records
            if TE_EXCHANGE_TRUTH_STORE_ENABLED == "on":
                self.positions = {}
                self._refresh_positions_from_exchange_truth_store()
            else:
                self.positions = positions
            self.last_sync_time = datetime.now(UTC)
            logger.info(
                "Loaded %s position records from Data Manager; risk view has %s positions",
                len(position_records),
                len(self.positions),
            )

        except Exception as e:
            logger.error(f"Failed to load positions from trading store: {e}")
            raise

    async def _load_positions_from_data_manager(self) -> None:
        """Backward-compatible name for callers outside the manager."""
        await self._load_positions_from_store()

    async def _load_daily_pnl_from_store(self) -> None:
        """Load daily P&L and require a persisted value before trading."""
        try:
            today = datetime.now(UTC).date()
            self._daily_pnl_date = today
            record = await position_client.get_daily_pnl_record(today.isoformat())
            daily_pnl = None if record is None else record["daily_pnl"]
            if record is not None and daily_pnl is not None:
                self.daily_pnl = float(daily_pnl)
                # Keep the day's start-of-day base across a restart, so the
                # loss limit is not re-sampled from the post-loss balance.
                self._restore_loss_base(record)
                # Seed the ledger so fills booked after a restart add to the
                # day's persisted P&L instead of replacing it.
                await self._persist_merged(
                    today.isoformat(), self._seed_ledger(today.isoformat(), daily_pnl)
                )
                self._daily_pnl_refresh_stale = False
                logger.info(
                    "Loaded daily P&L from MongoDB trading store: %s", self.daily_pnl
                )
            else:
                self._daily_pnl_refresh_stale = True
                logger.critical(
                    "No persisted daily P&L exists for today; trading remains "
                    "blocked until the daily-loss baseline is persisted."
                )
        except Exception as e:
            self._daily_pnl_refresh_stale = True
            logger.warning(f"Failed to load daily P&L from Data Manager: {e}")

    async def _roll_daily_pnl_if_new_day(self, *, force: bool = False) -> bool:
        """Close the previous UTC day and establish a zero baseline for today.

        The dedicated lock serializes rollover decisions without taking
        ``sync_lock``. The periodic sync can therefore call this while the
        position update path is active without creating a lock cycle.
        """
        today = datetime.now(UTC).date()
        async with self._daily_pnl_rollover_lock:
            if self._daily_pnl_date == today and not force:
                return False

            previous_date = self._daily_pnl_date
            previous_pnl = self.daily_pnl
            # A closing day that was never seeded (store down since startup) has
            # no known stored value: writing 0 plus held fills would overwrite it.
            # Keep the held fills for when the day is seeded instead.
            closing_seeded = (
                previous_date is not None
                and previous_date.isoformat() in self._fill_ledger
            )
            previous_write_ok = True
            current_write_ok = True

            if previous_date is not None and previous_date != today and closing_seeded:
                closing_day = previous_date.isoformat()
                # Fills held for the closing day must not be dropped: merge them
                # into the ledger, then write through the retrying path. The
                # write reads the live ledger, so a fill booked during the await
                # is counted, and a failed write is retried on refresh.
                self._fill_ledger[closing_day] += self._pending_fills.pop(
                    closing_day, Decimal("0")
                )
                previous_pnl = float(self._fill_ledger[closing_day])
                self._unpersisted_days.add(closing_day)
                await self._persist_merged(closing_day, Decimal("0"))
                previous_write_ok = closing_day not in self._unpersisted_days

            self._daily_pnl_date = today
            # Opening baseline: zero plus any fills already held or booked for today.
            booked = self._fill_ledger.get(today.isoformat(), Decimal("0"))
            self._seed_ledger(today.isoformat(), 0 if force else booked)
            # The next account refresh captures the new day's base. Keeping
            # this unset prevents yesterday's intraday balance from becoming
            # today's loss-limit denominator.
            self._daily_loss_base = None
            self._loss_base_persisted = False

            try:
                result = await self._write_daily_pnl(today.isoformat(), self.daily_pnl)
                current_write_ok = getattr(result, "ok", True) is not False
            except Exception as exc:
                current_write_ok = False
                logger.error(
                    "Failed to persist opening daily P&L baseline for %s: %s",
                    today,
                    exc,
                )

            self._daily_pnl_refresh_stale = not (previous_write_ok and current_write_ok)
            logger.info(
                "Daily P&L rolled from %s to %s; previous=%s, baseline=0.0",
                previous_date,
                today,
                previous_pnl,
            )
            return True

    async def _load_positions_from_exchange(self) -> None:
        """Load positions from Binance API as fallback"""
        try:
            # This would integrate with the exchange to get real positions
            # For now, we'll simulate this
            logger.info("Loading positions from exchange (simulated)")
            # In real implementation, this would call Binance API
            # account_info = await exchange.get_account_info()
            # positions = account_info.get('positions', {})

        except Exception as e:
            logger.error(f"Failed to load positions from exchange: {e}")

    def _now(self) -> float:
        return time.monotonic()

    def _refresh_due_at(self, position_id: str) -> float:
        """Next refresh time: a per-id offset in [0.5, 1.0] x refresh age.

        The offset is stable per id, so records synced in the same pass (for
        example after a restart) do not all come due in the same pass.
        """
        frac = (zlib.crc32(position_id.encode()) % 1000) / 1000
        return self._now() + self.settings.te_position_sync_refresh_s * (
            0.5 + 0.5 * frac
        )

    def _select_records_to_sync(
        self, records: list[dict[str, Any]]
    ) -> list[dict[str, Any]]:
        """New or changed records always; due refreshes oldest-first, capped."""
        now = self._now()
        selected: list[dict[str, Any]] = []
        due: list[tuple[float, dict[str, Any]]] = []
        for record in records:
            cached = self._synced_fingerprints.get(str(record.get("position_id")))
            if cached is None or cached[0] != self._record_fingerprint(record):
                selected.append(record)
            elif now >= cached[1]:
                due.append((cached[1], record))
        due.sort(key=lambda item: item[0])
        cap = max(1, self.settings.te_position_sync_refresh_max_per_pass)
        selected.extend(record for _, record in due[:cap])
        return selected

    @staticmethod
    def _record_fingerprint(record: dict[str, Any]) -> tuple:
        # Same fallbacks as the persisted values in _sync_one_record_calls.
        avg_price = record.get("avg_price", record.get("entry_price", 0.0))
        last_update = record.get("last_update", record.get("entry_time"))
        return tuple(
            repr(value)
            for value in (
                record.get("quantity"),
                avg_price,
                record.get("unrealized_pnl"),
                last_update,
            )
        )

    async def _sync_one_record(self, record: dict[str, Any]) -> str:
        """Sync one position record to the trading store."""
        position_id = record.get("position_id")
        if not position_id:
            logger.warning("Skipping position sync without position_id")
            return "success"
        fingerprint = self._record_fingerprint(record)
        outcome = await self._sync_one_record_calls(record)
        if outcome == "success":
            self._synced_fingerprints[str(position_id)] = (
                fingerprint,
                self._refresh_due_at(str(position_id)),
            )
        return outcome

    async def _sync_one_record_calls(self, record: dict[str, Any]) -> str:
        position_id = record.get("position_id")
        position_data = dict(record)
        position_data.setdefault("avg_price", position_data.get("entry_price", 0.0))
        position_data.setdefault(
            "last_update", position_data.get("entry_time", datetime.now(UTC))
        )
        position_data["updated_at"] = datetime.now(UTC)
        legacy_upsert = position_client._legacy_override("upsert_position")
        if legacy_upsert is not None:
            await legacy_upsert(position_data)
            return "success"
        mutable = {
            key: position_data[key]
            for key in (
                "quantity",
                "avg_price",
                "unrealized_pnl",
                "last_update",
                "updated_at",
            )
            if key in position_data
        }
        persist_result = await position_client.update_position(
            str(position_id), mutable
        )
        if persist_result.ok or persist_result.extra.get("queued"):
            # A te#933 diverted write waits behind queued ones and lands in order.
            return "success"
        status = persist_result.status_code
        if status == 404:
            # No open row. Keep the record only while its create is still queued.
            if persist_retry_queue.has_queued(str(position_id)):
                return "deferred"
            if str(record.get("status", "")).lower() == "closed":
                # data-manager patches open rows only, so a closed row always answers 404. The
                # reconciler's flat-side group join needs this record (#951); it ages out below.
                return "success"
            self.position_records.pop(str(position_id), None)
            return "success"
        if status == 409:
            logger.warning(
                "Data Manager sync got 409 for position %s; retrying next pass",
                position_id,
            )
            return "error"
        logger.warning(
            "Data Manager sync persist failed for position %s (non-critical): %s",
            position_id,
            persist_result.error,
        )
        return "error"

    def _schedule_store_sync(self) -> None:
        """Run the store sync in the background so it never delays risk orders.

        One sync runs at a time; a request made while one runs triggers a single
        follow-up pass, so no fill is left unsynced.
        """
        if self._store_sync_task is not None and not self._store_sync_task.done():
            self._store_sync_pending = True
            return
        self._store_sync_task = asyncio.create_task(self._run_store_sync())

    async def _run_store_sync(self) -> None:
        while True:
            self._store_sync_pending = False
            try:
                await self._sync_positions_to_store()
            except Exception as exc:
                logger.warning("Data Manager sync failed (non-critical): %s", exc)
            if not self._store_sync_pending:
                return

    def _drop_aged_closed_records(self) -> None:
        """Forget closed records once the reconcile window has passed (#951).

        A closed record stays in ``position_records`` so the open-row reconciler can join the row a
        stop closed by itself to the group that the same stop flattened. It is dropped
        ``CLOSED_RECORD_RETENTION_S`` after its exit once a reconcile pass has finished since the exit
        (never later than ``CLOSED_RECORD_MAX_RETENTION_S``), or at once when it has no readable exit time
        (the join cannot use it), so the dict stays bounded by about one hour of closes.
        """
        now = datetime.now(UTC)
        for position_id, record in list(self.position_records.items()):
            if str(record.get("status", "")).lower() != "closed":
                continue
            exit_time = record.get("exit_time")
            if isinstance(exit_time, str):
                try:
                    exit_time = datetime.fromisoformat(exit_time.replace("Z", "+00:00"))
                except ValueError:
                    exit_time = None
            if not isinstance(exit_time, datetime):
                self.position_records.pop(position_id, None)
                continue
            if exit_time.tzinfo is None:
                exit_time = exit_time.replace(tzinfo=UTC)
            age = (now - exit_time).total_seconds()
            reconciled = (
                self.last_reconcile_ok_at is not None
                and self.last_reconcile_ok_at >= exit_time
            )
            if age > CLOSED_RECORD_MAX_RETENTION_S or (
                age > CLOSED_RECORD_RETENTION_S and reconciled
            ):
                self.position_records.pop(position_id, None)

    async def _sync_positions_to_store(self) -> None:
        """Sync mutable position fields to the MongoDB-backed trading store."""
        async with self.sync_lock:
            try:
                rolled_over = await self._roll_daily_pnl_if_new_day()
                self._drop_aged_closed_records()
                records = list(getattr(self, "position_records", {}).values())
                if not records:
                    records = [
                        position
                        for position in self.positions.values()
                        if position.get("position_id")
                    ]

                # Unchanged records need no call (#867): each pass used to issue
                # two data-manager calls per record, 24 to 72 records, every 30 s.
                total_records = len(records)
                live_ids = {str(r.get("position_id")) for r in records}
                for stale in set(self._synced_fingerprints) - live_ids:
                    del self._synced_fingerprints[stale]
                records = self._select_records_to_sync(records)

                started = time.monotonic()
                budget = self.settings.te_position_sync_budget_s
                semaphore = asyncio.Semaphore(
                    max(1, self.settings.te_position_sync_concurrency)
                )

                async def _bounded(record: dict[str, Any]) -> str:
                    async with semaphore:
                        try:
                            return await asyncio.wait_for(
                                self._sync_one_record(record), timeout=budget
                            )
                        except TimeoutError:
                            logger.warning(
                                "Data Manager sync timed out for position %s "
                                "(budget %.2fs, non-critical, continuing)",
                                record.get("position_id"),
                                budget,
                            )
                            return "timeout"
                        except Exception as exc:
                            logger.warning(
                                "Data Manager sync failed for position %s "
                                "(non-critical): %s",
                                record.get("position_id"),
                                exc,
                            )
                            return "error"

                results = await asyncio.gather(*(_bounded(r) for r in records))
                outcome = (
                    "timeout"
                    if "timeout" in results
                    else "error"
                    if "error" in results
                    else "success"
                )
                labels = {"environment": self.settings.environment}
                record_outcomes = {
                    "success": "synced",
                    "timeout": "timed_out",
                    "deferred": "deferred",
                }
                for result in results:
                    otel_position_sync_record_outcomes_total.add(
                        1,
                        {
                            **labels,
                            "outcome": record_outcomes.get(result, "error"),
                        },
                    )
                otel_position_sync_total.add(1, {**labels, "outcome": outcome})
                otel_position_sync_duration_seconds.record(
                    time.monotonic() - started, labels
                )
                otel_position_sync_records.record(total_records, labels)

                # The rollover helper already persisted the new-day zero.
                if not rolled_over:
                    today = datetime.now(UTC).date().isoformat()
                    persist_result = await self._persist_today(today)
                    if persist_result.ok:
                        daily_pnl_persist_failures_consecutive.set(0)
                    else:
                        daily_pnl_persist_failures_consecutive.inc()
                        logger.error(
                            "Daily P&L persistence failed for %s (store=mongodb): %s",
                            today,
                            persist_result.error,
                        )

                self.last_sync_time = datetime.now(UTC)
                logger.debug("Positions synced to trading store")

            except Exception as e:
                logger.error(f"Failed to sync positions to trading store: {e}")

    async def _sync_positions_to_data_manager(self) -> None:
        """Backward-compatible name for the store sync loop."""
        await self._sync_positions_to_store()

    def _refresh_positions_from_exchange_truth_store(self) -> bool:
        """Refresh the risk view from the exchange-authoritative position store."""
        store = self.exchange_truth_store
        if store is None or not getattr(store, "is_ready", False):
            return False

        snapshots = store.get_positions()
        journal = self.positions
        self.positions = {
            key: {
                "symbol": snapshot.symbol,
                "position_side": snapshot.side,
                "quantity": snapshot.quantity,
                "avg_price": snapshot.entry_price,
                "unrealized_pnl": snapshot.unrealized_pnl,
                "realized_pnl": 0.0,
                "total_cost": 0.0,
                "total_value": _exchange_position_value(snapshot),
                "entry_time": journal.get(key, {}).get(
                    "entry_time", snapshot.updated_at
                ),
                "last_update": snapshot.updated_at,
                "status": "open",
            }
            for key, snapshot in snapshots.items()
        }
        return True

    async def _periodic_sync(self) -> None:
        """Periodically sync positions to Data Manager"""
        while True:
            try:
                await asyncio.sleep(30)  # Sync every 30 seconds
                await self._sync_positions_to_store()
            except Exception as e:
                logger.error(f"Error in periodic sync: {e}")

    async def update_position(self, order: TradeOrder, result: dict[str, Any]) -> None:
        """Update position after order execution with distributed state management

        CRITICAL: Positions are tracked by (symbol, position_side) tuple to support hedge mode.
        This allows tracking separate LONG and SHORT positions on the same symbol.
        """
        # CRITICAL FIX: Removed sync_lock to prevent blocking
        # MongoDB sync happens asynchronously without blocking position updates
        symbol = order.symbol

        # Determine position side for hedge mode tracking
        # buy = LONG, sell = SHORT
        position_side = order.position_side or (
            "LONG" if order.side == "buy" else "SHORT"
        )
        position_key = (symbol, position_side)

        try:
            if position_key not in self.positions:
                self.positions[position_key] = {
                    "symbol": symbol,
                    "position_side": position_side,
                    "quantity": 0.0,
                    "avg_price": 0.0,
                    "unrealized_pnl": 0.0,
                    "realized_pnl": 0.0,
                    "last_update": datetime.now(UTC),
                    "entry_time": datetime.now(UTC),
                    "total_cost": 0.0,
                    "total_value": 0.0,
                    "accumulation_count": 0,  # NEW: Track accumulations
                }
            position = self.positions[position_key]

            # Ensure all position numeric fields are floats (in case they were loaded as strings)
            position["quantity"] = float(position.get("quantity", 0.0))
            position["avg_price"] = float(position.get("avg_price", 0.0))
            position["unrealized_pnl"] = float(position.get("unrealized_pnl", 0.0))
            position["realized_pnl"] = float(position.get("realized_pnl", 0.0))
            position["total_cost"] = float(position.get("total_cost", 0.0))
            position["total_value"] = float(position.get("total_value", 0.0))

            # Get fill price from result and ensure it's a float.
            # #548: a MARKET order can return status=NEW with fill_price
            # explicitly None (Binance hasn't reported the fill yet) — the
            # key IS present, so dict.get()'s default is never applied.
            # Treat None the same as "missing" before the string/float coercion.
            fill_price = result.get("fill_price")
            if fill_price is None:
                fill_price = order.target_price or 0
            elif isinstance(fill_price, str):
                try:
                    fill_price = (
                        float(fill_price)
                        if fill_price and fill_price not in ("0", "0.0", "0.00", "")
                        else (order.target_price or 0)
                    )
                except (ValueError, TypeError):
                    fill_price = order.target_price or 0
            fill_price = float(fill_price)

            # Get fill quantity and ensure it's a float
            fill_quantity = result.get("amount", order.amount)
            if isinstance(fill_quantity, str):
                try:
                    fill_quantity = (
                        float(fill_quantity)
                        if fill_quantity
                        and fill_quantity not in ("0", "0.0", "0.00", "")
                        else order.amount
                    )
                except (ValueError, TypeError):
                    fill_quantity = order.amount
            fill_quantity = float(fill_quantity) if fill_quantity else order.amount

            # Hedge mode aware position updates
            # For LONG positions: buy adds, sell reduces
            # For SHORT positions: sell adds, buy reduces
            is_adding_to_position = (
                position_side == "LONG" and order.side == "buy"
            ) or (position_side == "SHORT" and order.side == "sell")
            durable_close_recorded = False

            if is_adding_to_position:
                # Add to position (opening or increasing)
                new_quantity = position["quantity"] + fill_quantity
                if new_quantity > 0:
                    # NEW: Increment accumulation count if adding to existing position
                    if position["quantity"] > 0:  # Was an existing position
                        position["accumulation_count"] = (
                            position.get("accumulation_count", 0) + 1
                        )
                        logger.info(
                            f"Position accumulation #{position['accumulation_count']} for {symbol} {position_side}"
                        )

                    new_avg_price = (
                        position["quantity"] * position["avg_price"]
                        + fill_quantity * fill_price
                    ) / new_quantity
                    position["quantity"] = new_quantity
                    position["avg_price"] = new_avg_price
                    position["total_cost"] += fill_quantity * fill_price
                    position["total_value"] = new_quantity * fill_price

            else:
                # Reduce position (closing or decreasing)
                if position["quantity"] > 0:
                    # Calculate realized P&L
                    # For LONG: profit when price goes up (sell_price > avg_price)
                    # For SHORT: profit when price goes down (avg_price > buy_price)
                    if position_side == "LONG":
                        realized_pnl = (fill_price - position["avg_price"]) * min(
                            fill_quantity, position["quantity"]
                        )
                    else:  # SHORT
                        realized_pnl = (position["avg_price"] - fill_price) * min(
                            fill_quantity, position["quantity"]
                        )

                    position["realized_pnl"] += realized_pnl
                    if order.position_id and order.position_id in self.position_records:
                        durable_close_recorded = (
                            await self.record_position_close(
                                position_id=order.position_id,
                                exit_price=fill_price,
                                exit_qty=fill_quantity,
                                exit_order_id=str(result.get("order_id", "")) or None,
                                exit_time=datetime.now(UTC),
                                close_reason="reduce_only"
                                if order.reduce_only
                                else "signal_reduce",
                                commission=float(result.get("commission", 0.0) or 0.0),
                            )
                            is not None
                        )
                    if not durable_close_recorded:
                        await self._roll_daily_pnl_if_new_day()
                        await self._book_rowless_close(
                            str(result.get("order_id") or ""),
                            _decimal(realized_pnl),
                            _decimal(min(fill_quantity, position["quantity"])),
                            _decimal(fill_quantity),
                        )

                    # Update position
                    position["quantity"] -= fill_quantity
                    position["total_value"] = position["quantity"] * fill_price

                    if position["quantity"] <= 0:
                        # Position closed
                        logger.info(
                            f"Position closed for {symbol} {position_side}, "
                            f"total realized P&L: {position['realized_pnl']:.2f}"
                        )
                        audit_logger.log_position(position, status="closed")

                        # Emit realized PnL metric
                        total_realized_pnl_usd.labels(
                            exchange=order.exchange,
                        ).set(position["realized_pnl"])

                        # Update daily PnL
                        total_daily_pnl_usd.labels(
                            exchange=order.exchange,
                        ).set(self.daily_pnl)

                        # Reset position size gauge
                        current_position_size.labels(
                            symbol=symbol,
                            position_side=position_side,
                            exchange=order.exchange,
                        ).set(0)

                        logger.info(
                            f"📊 Position metrics updated on close: "
                            f"realized_pnl=${position['realized_pnl']:.2f}, "
                            f"daily_pnl=${self.daily_pnl:.2f}"
                        )

                        if not durable_close_recorded:
                            await self._close_position_in_data_manager(
                                position_key, position
                            )
                        del self.positions[position_key]
                        return

            position["last_update"] = datetime.now(UTC)

            # Calculate unrealized PnL (hedge mode aware)
            # For LONG: profit when current price > avg price
            # For SHORT: profit when current price < avg price
            if position_side == "LONG":
                position["unrealized_pnl"] = (
                    fill_price - position["avg_price"]
                ) * position["quantity"]
            else:  # SHORT
                position["unrealized_pnl"] = (
                    position["avg_price"] - fill_price
                ) * position["quantity"]

            logger.info(
                f"Updated position for {symbol} {position_side}: "
                f"quantity={position['quantity']:.6f}, "
                f"avg_price={position['avg_price']:.2f}"
            )
            audit_logger.log_position(position, status="updated")

            # Emit business metrics for position size and PnL monitoring
            current_position_size.labels(
                symbol=symbol,
                position_side=position_side,
                exchange=order.exchange,
            ).set(position["quantity"])

            total_unrealized_pnl_usd.labels(
                exchange=order.exchange,
            ).set(position["unrealized_pnl"])

            # Update total position value
            total_value = sum(
                pos["total_value"]
                for pos in self.positions.values()
                if pos.get("total_value", 0) > 0
            )
            total_position_value_usd.labels(
                exchange=order.exchange,
            ).set(total_value)

            # Update daily PnL gauge
            total_daily_pnl_usd.labels(
                exchange=order.exchange,
            ).set(self.daily_pnl)

            logger.debug(
                f"📊 Business metrics updated: "
                f"position_size={position['quantity']:.6f}, "
                f"unrealized_pnl=${position['unrealized_pnl']:.2f}, "
                f"total_value=${total_value:.2f}"
            )

            # Data Manager sync must NOT block risk management orders: run it in
            # the background; position is already updated in memory.
            self._schedule_store_sync()

        except Exception as e:
            logger.error(f"Error updating position for {symbol} {position_side}: {e}")
            audit_logger.log_error(
                {"error": str(e)},
                context={"order": order.model_dump(), "result": result},
            )

    async def _close_position_in_data_manager(
        self, position_key: tuple[str, str], position: dict[str, Any]
    ) -> None:
        """Mark position as closed in Data Manager"""
        symbol, position_side = position_key
        try:
            await position_client.close_position(
                symbol,
                position_side,
                {
                    "status": "closed",
                    "exit_price": position.get(
                        "last_price", position.get("avg_price", 0.0)
                    ),
                    "exit_time": datetime.now(UTC),
                    "pnl": position["realized_pnl"],
                    "pnl_pct": 0.0,
                    "pnl_after_fees": position["realized_pnl"],
                    "duration_seconds": 0,
                    "close_reason": "signal_reduce",
                    "final_commission": 0.0,
                },
            )
            logger.info(
                f"Position {symbol} {position_side} marked as closed in Data Manager"
            )
        except Exception as e:
            logger.error(
                f"Failed to close position {symbol} {position_side} in Data Manager: {e}"
            )

    async def create_position_record(
        self, order: TradeOrder, result: dict[str, Any]
    ) -> None:
        """Create position record on order execution with dual persistence and metrics"""
        try:
            if not order.position_id:
                logger.warning("Order missing position_id, cannot track position")
                return

            # Extract data from order and result
            # Ensure fill_price is a float, not a string.
            # #548: same None-vs-missing gap as update_position() — a NEW
            # (unfilled) MARKET order returns fill_price=None explicitly, so
            # dict.get()'s default does not apply; guard for None first.
            fill_price = result.get("fill_price")
            if fill_price is None:
                fill_price = order.target_price or 0
            elif isinstance(fill_price, str):
                try:
                    fill_price = (
                        float(fill_price)
                        if fill_price and fill_price not in ("0", "0.0", "0.00", "")
                        else (order.target_price or 0)
                    )
                except (ValueError, TypeError):
                    fill_price = order.target_price or 0
            fill_price = float(fill_price)

            # Ensure amount is a float
            amount = result.get("amount", order.amount)
            if isinstance(amount, str):
                try:
                    fill_amount = (
                        float(amount)
                        if amount and amount not in ("0", "0.0", "0.00", "")
                        else order.amount
                    )
                except (ValueError, TypeError):
                    fill_amount = order.amount
            else:
                fill_amount = amount if amount and amount > 0 else order.amount
            fill_amount = float(fill_amount)

            # Ensure stop_loss and take_profit are floats if provided
            stop_loss = None
            if order.stop_loss:
                stop_loss = (
                    float(order.stop_loss)
                    if not isinstance(order.stop_loss, str)
                    else float(order.stop_loss)
                )

            take_profit = None
            if order.take_profit:
                take_profit = (
                    float(order.take_profit)
                    if not isinstance(order.take_profit, str)
                    else float(order.take_profit)
                )

            # Ensure commission is a float
            commission = result.get("commission", 0.0)
            if isinstance(commission, str):
                try:
                    commission = float(commission) if commission else 0.0
                except (ValueError, TypeError):
                    commission = 0.0
            commission = float(commission)

            position_data = {
                "position_id": order.position_id,
                "strategy_id": order.strategy_metadata.get("strategy_id", "unknown"),
                "exchange": order.exchange,
                "symbol": order.symbol,
                "position_side": order.position_side or "LONG",
                "entry_price": fill_price,
                "quantity": fill_amount,
                "entry_time": datetime.now(UTC),
                "stop_loss": stop_loss,
                "take_profit": take_profit,
                "status": "open",
                "metadata": order.strategy_metadata,
                # Exchange-specific data
                "exchange_position_id": result.get("position_id"),
                "entry_order_id": result.get("order_id", order.order_id),
                "entry_trade_ids": result.get("trade_ids", []),
                "commission_asset": result.get("commission_asset", "USDT"),
                "commission_total": commission,
            }
            # The position carries the economics of its fills, not of the signal: when the fills have
            # already arrived (the user-data stream beats the REST response) take the VWAP price, the
            # summed commission and the trade ids from them (#737).
            fills = self.entry_fills.aggregate(position_data["entry_order_id"])
            if fills:
                position_data["entry_price"] = fills["entry_price"]
                position_data["entry_trade_ids"] = fills["trade_ids"]
                if fills["commission_total"] is not None:
                    position_data["commission_total"] = fills["commission_total"]
                if fills["commission_asset"]:
                    position_data["commission_asset"] = fills["commission_asset"]
            if not hasattr(self, "position_records"):
                self.position_records = {}
            self.position_records[order.position_id] = dict(position_data)

            # AC-1 (#352): durable write with retry — a silent timeout drop here causes
            # MySQL positions table to be empty, which triggers every subsequent signal to
            # open a new entry + OCO pair, accumulating orders until Binance limit.
            _create_ok = False
            for _attempt in range(1, 4):
                try:
                    result = await asyncio.wait_for(
                        position_client.upsert_position(position_data), timeout=5.0
                    )
                    if result.ok:
                        logger.info(
                            "Position %s created via trading store for %s %s (attempt %s)",
                            order.position_id,
                            order.symbol,
                            order.position_side,
                            _attempt,
                        )
                        _create_ok = True
                        break
                    logger.warning(
                        "Trading-store position insert failed for %s (attempt %s/3): %s",
                        order.position_id,
                        _attempt,
                        result.error,
                    )
                except TimeoutError:
                    logger.warning(
                        f"⚠️  Data Manager position insert timed out for {order.position_id} "
                        f"(attempt {_attempt}/3)"
                    )
                except Exception as data_manager_error:
                    logger.warning(
                        f"⚠️  Data Manager position insert failed for {order.position_id} "
                        f"(attempt {_attempt}/3): {data_manager_error}"
                    )
            if not _create_ok:
                persist_retry_queue.enqueue(
                    PendingWrite(
                        operation="upsert_position",
                        data=dict(position_data),
                        symbol=order.symbol,
                        position_id=order.position_id,
                        last_error="trading-store create failed",
                    )
                )
                logger.critical(
                    f"❌ CRITICAL: Position {order.position_id} ({order.symbol} {order.position_side}) "
                    f"could NOT be persisted after 3 attempts. "
                    f"Manual reconciliation required — check Data Manager health."
                )

            # Export metrics (with timeout to prevent blocking)
            try:
                await asyncio.wait_for(
                    self._export_position_opened_metrics(position_data), timeout=1.0
                )
            except TimeoutError:
                logger.warning(
                    f"⚠️  Metrics export timed out for {order.position_id} (non-critical)"
                )

        except Exception as e:
            logger.error(f"Error creating position record: {e}")

    async def persist_entry_fill(self, data: dict[str, Any]) -> bool:
        """Persist one exchange entry fill without blocking order flow."""
        data = json_safe(
            data
        )  # a non-JSON value must never fail the write and its retries (#755)
        symbol = str(data.get("symbol", "unknown"))
        commission = data.get("commission")
        if commission is None:
            data["fee_status"] = "unknown"
            entry_fill_unknown_fee_total.labels(symbol=symbol).inc()
        else:
            data["fee_status"] = "known"

        fill_key = (str(data.get("order_id", "")), str(data.get("trade_id", "")))
        fill_time = (
            data.get("trade_time") or data.get("event_time") or data.get("timestamp")
        )
        if isinstance(fill_time, str):
            fill_time = datetime.fromisoformat(fill_time.replace("Z", "+00:00"))
        if not isinstance(fill_time, datetime):
            fill_time = datetime.now(UTC)
        if fill_key not in self._recorded_fill_keys:
            self._recorded_fill_keys.add(fill_key)
            await self._book_fill(
                fill_time,
                Decimal("0"),
                _decimal(commission),
                data.get("fee_asset") or data.get("commission_asset"),
            )

        try:
            result = await position_client.upsert_position(data)
        except Exception as exc:
            result = None
            error = str(exc)
        else:
            error = result.error

        if result is not None and result.ok:
            self._entry_persist_failures_consecutive = 0
            return True

        reason = (result.reason if result is not None else "transient") or "unknown"
        self._entry_persist_failures_consecutive += 1
        entry_fill_persist_failed_total.labels(symbol=symbol, reason=reason).inc()
        logger.error(
            "Entry fill position persist failed symbol=%s order_id=%s trade_id=%s: %s",
            symbol,
            data.get("order_id"),
            data.get("trade_id"),
            error,
        )
        queued = persist_retry_queue.enqueue(
            PendingWrite(
                operation="upsert_position",
                data=dict(data),
                symbol=symbol,
                position_id=str(data.get("position_id", "")),
                last_error=error,
                order_id=str(data.get("order_id", "")),
                trade_id=str(data.get("trade_id", "")),
                idempotency_key=str(data.get("idempotency_key", "")),
            )
        )
        if not queued:
            entry_fill_persist_dropped_total.labels(symbol=symbol, reason=reason).inc()
        return False

    async def _book_fill(
        self,
        fill_time: datetime,
        realized_pnl: Decimal,
        commission: Decimal,
        fee_asset: str | None = None,
    ) -> None:
        """Book one fill exactly once on its exchange UTC day."""
        day = fill_time.astimezone(UTC).date().isoformat()
        if not await self._apply_to_ledger(
            day, realized_pnl - fee_cost_usdt(commission, fee_asset, f"day={day}")
        ):
            return
        await self._persist_merged(day, Decimal("0"))

    def _restore_loss_base(self, record: dict[str, float | None]) -> None:
        """Adopt the stored start-of-day base unless a confirmed one is held."""
        stored_base = record.get("daily_loss_base")
        if (
            stored_base is not None
            and float(stored_base) > 0
            and not self._loss_base_persisted
        ):
            self._daily_loss_base = float(stored_base)
            self._loss_base_persisted = True

    async def _write_daily_pnl(self, day: str, value: float) -> Any:
        """Write a day's P&L, sending today's loss base along when it is known.

        Every write of a day total goes through here. A day leaves the
        unconfirmed list only when the store confirmed the current total and no
        other write of that day overlapped: the answers do not tell which of two
        overlapping writes landed last.
        """
        writes = self._open_day_writes.setdefault(day, {})
        write, alone = object(), not writes
        writes.update(dict.fromkeys(writes, False))
        writes[write] = alone
        try:
            base = self._daily_loss_base
            if (
                base is None
                or self._daily_pnl_date is None
                or day != self._daily_pnl_date.isoformat()
            ):
                result = await position_client.update_daily_pnl(day, value)
            else:
                result = await position_client.update_daily_pnl(
                    day, value, daily_loss_base=base
                )
                if getattr(result, "ok", True) is not False:
                    self._loss_base_persisted = True
        finally:
            alone = writes.pop(write)
        if (
            alone
            and getattr(result, "ok", True) is not False
            and day in self._fill_ledger
            and float(self._fill_ledger[day]) == value
        ):
            self._unpersisted_days.discard(day)
        return result

    async def _persist_today(self, today: str) -> Any:
        """Write today's ledger total for the sync, which never replaces an unread one.

        After a failed read at start the stored total is loaded first: writing
        without it would put zero over a loss (#1055). No stored row means zero.
        """
        if today not in self._fill_ledger:
            try:
                record = await position_client.get_daily_pnl_record(today)
            except Exception as exc:
                return SimpleNamespace(ok=False, error=str(exc) or repr(exc))
            if record is not None:
                self._restore_loss_base(record)
            if today not in self._fill_ledger and self._seed_ledger(
                today, (record or {}).get("daily_pnl") or 0
            ):
                self._unpersisted_days.add(today)
        # Not ``daily_pnl``: the loss check may have set it to an older stored total.
        return await self._write_daily_pnl(today, float(self._fill_ledger[today]))

    async def _persist_loss_base(self) -> None:
        """Persist a freshly captured base once, with the seeded day total.

        An unseeded day is skipped (writing its P&L would overwrite the stored
        value); the base then goes with the next write of that day.
        """
        if self._loss_base_persisted or self._daily_pnl_date is None:
            return
        day = self._daily_pnl_date.isoformat()
        if day not in self._fill_ledger:
            return
        try:
            await self._write_daily_pnl(day, float(self._fill_ledger[day]))
        except Exception as exc:
            logger.error("Failed to persist daily loss base for %s: %s", day, exc)

    def _seed_ledger(self, day: str, stored: Any) -> Decimal:
        """Seed a day's ledger from the stored value plus fills held before it.

        Returns the held amount that was merged, so the caller can persist the
        merged total. ``daily_pnl`` follows the ledger for today.
        """
        pending = self._pending_fills.pop(day, Decimal("0"))
        self._fill_ledger[day] = _decimal(stored) + pending
        if day == self._daily_pnl_date.isoformat():
            self.daily_pnl = float(self._fill_ledger[day])
        return pending

    async def _persist_merged(self, day: str, pending: Decimal) -> None:
        """Persist the day's total after a booking or held fills changed it.

        The day stays marked until ``_write_daily_pnl`` sees its total confirmed,
        so the next refresh retries it after an exception or an ok=false result.
        """
        if pending != 0:
            self._unpersisted_days.add(day)
        if day not in self._unpersisted_days:
            return
        try:
            result = await self._write_daily_pnl(day, float(self._fill_ledger[day]))
        except Exception as exc:
            logger.error("Failed to persist merged ledger for %s: %s", day, exc)
            return
        if getattr(result, "ok", True) is False:
            logger.error("Merged ledger write for %s not confirmed; will retry", day)

    async def _load_day(self, day: str) -> None:
        """Seed the day's ledger from the store when it is not loaded yet."""
        if day in self._fill_ledger:
            return
        try:
            stored = await position_client.get_daily_pnl(day)
        except Exception as exc:
            stored = None
            logger.error("Failed to read daily P&L for %s: %s", day, exc)
        # Re-check after the await: a concurrent seed must not be overwritten.
        if day not in self._fill_ledger and stored is not None:
            self._seed_ledger(day, stored)

    def _add_to_ledger(self, day: str, delta: Decimal) -> bool:
        """Add to the day's total, or hold the value until the day is seeded (False)."""
        if day not in self._fill_ledger:
            self._pending_fills[day] = (
                self._pending_fills.get(day, Decimal("0")) + delta
            )
            logger.error("Daily P&L for %s unseeded; fill held, not persisted", day)
            return False
        self._fill_ledger[day] += delta
        # The store lacks this value until a write is confirmed; a failed write is repeated on refresh (#1045).
        self._unpersisted_days.add(day)
        if day == self._daily_pnl_date.isoformat():
            self.daily_pnl = float(self._fill_ledger[day])
        return True

    async def _apply_to_ledger(self, day: str, delta: Decimal) -> bool:
        """Add a fill to the day's ledger, seeding it from the store first.

        Returns False (nothing persisted) while the stored value is unknown;
        the delta is kept and added when the day is seeded.
        """
        await self._load_day(day)
        return self._add_to_ledger(day, delta)

    async def _book_rowless_close(
        self, exit_order_id: str, pnl: Decimal, quantity: Decimal, filled: Decimal
    ) -> None:
        """Book the part of a reduce order that no position row has booked, once per order.

        An order has one result: a second one, also a different one, is not booked.
        ``filled`` is the whole fill of the order. ``quantity``, which ``pnl`` is for, is at
        most what memory still holds: a part a row booked may already be gone from it.
        Nothing is written here: a slow write would make the caller repeat the
        update. The day is on the unconfirmed list; the next sync or loss check
        stores it.
        """
        day = datetime.now(UTC).date().isoformat()
        await self._load_day(day)
        # No await from here on: a row that books the same order cannot come in between.
        booked = self._row_booked_exits.get(exit_order_id, Decimal("0"))
        rest = min(quantity, filled - booked)
        if rest <= 0 or exit_order_id in self._rowless_closes:
            return
        pnl = pnl * rest / quantity
        self._add_to_ledger(day, pnl)
        if exit_order_id:
            self._rowless_closes[exit_order_id] = (day, pnl, rest)

    def _row_booked_exit(self, exit_order_id: str, quantity: Decimal) -> None:
        """Note what a row booked for an exit order; take that part of a rowless booking back."""
        self._row_booked_exits[exit_order_id] = (
            self._row_booked_exits.get(exit_order_id, Decimal("0")) + quantity
        )
        rowless = self._rowless_closes.pop(exit_order_id, None)
        if rowless is None:
            return
        day, pnl, rest = rowless
        part = pnl * min(quantity, rest) / rest
        if quantity < rest:
            self._rowless_closes[exit_order_id] = (day, pnl - part, rest - quantity)
        self._add_to_ledger(day, -part)

    async def update_position_risk_orders(
        self,
        position_id: str,
        stop_loss_order_id: str | None = None,
        take_profit_order_id: str | None = None,
    ) -> None:
        """Update position record with stop loss and take profit order IDs"""
        try:
            update_data = {}
            if stop_loss_order_id:
                update_data["stop_loss_order_id"] = stop_loss_order_id
            if take_profit_order_id:
                update_data["take_profit_order_id"] = take_profit_order_id

            if not update_data:
                return

            # Update Data Manager
            try:
                risk_result = await position_client.update_position_risk_orders(
                    position_id, update_data
                )
                if getattr(risk_result, "status_code", None) == 404:
                    if persist_retry_queue.has_pending(position_id):
                        # The create is still queued: queue the risk ids behind
                        # it (FIFO) so they are not lost when the row lands.
                        persist_retry_queue.enqueue(
                            PendingWrite(
                                operation="update_position",
                                data={**update_data, "_retry_position_id": position_id},
                                symbol="",
                                position_id=position_id,
                                last_error="risk-order PATCH 404 before create",
                            )
                        )
                        logger.warning(
                            "Risk-order PATCH got 404 for position %s; queued behind pending create",
                            position_id,
                        )
                    else:
                        logger.warning(
                            "Risk-order PATCH got 404 for position %s; row not found",
                            position_id,
                        )
                    return
                logger.info(
                    f"Updated position {position_id} risk orders via Data Manager: {update_data}"
                )
            except Exception as data_manager_error:
                logger.error(
                    f"Failed to update position risk orders via Data Manager: {data_manager_error}"
                )

        except Exception as e:
            logger.error(f"Error updating position risk orders: {e}")

    async def get_position_data(self, position_id: str) -> dict[str, Any] | None:
        """Get position data by position_id

        Args:
            position_id: The position ID to lookup

        Returns:
            Position data dict or None if not found
        """
        try:
            # Try Data Manager first
            try:
                position = await position_client.get_position(position_id)
                if position:
                    logger.debug(f"Found position {position_id} in Data Manager")
                    return position
            except Exception as data_manager_error:
                logger.warning(
                    f"Failed to get position from Data Manager: {data_manager_error}"
                )

            # Fallback to in-memory positions (search by position_id in metadata)
            for position_key, position in self.positions.items():
                if position.get("position_id") == position_id:
                    logger.debug(f"Found position {position_id} in memory")
                    return position

            logger.warning(f"Position {position_id} not found")
            return None

        except Exception as e:
            logger.error(f"Error getting position data: {e}")
            return None

    async def close_position_record(
        self, position_id: str, exit_result: dict[str, Any]
    ) -> None:
        """Compatibility wrapper for the fill-aware close routine."""
        if position_id not in self.position_records:
            # Older callers provide the complete position snapshot inline. Keep
            # those callers working while routing all persistence through the
            # position-id keyed implementation.
            self.position_records[position_id] = {
                "position_id": position_id,
                "strategy_id": exit_result.get("strategy_id", "unknown"),
                "exchange": exit_result.get("exchange", "binance"),
                "symbol": exit_result.get("symbol", ""),
                "position_side": exit_result.get("position_side", "LONG"),
                "entry_price": exit_result.get("entry_price", 0.0),
                "quantity": exit_result.get("quantity", 0.0),
                "entry_time": exit_result.get("entry_time", datetime.now(UTC)),
                "commission_total": exit_result.get("entry_commission", 0.0),
                "status": "open",
            }
        await self.record_position_close(
            position_id=position_id,
            exit_price=exit_result.get("exit_price", 0.0),
            exit_qty=exit_result.get("quantity", 0.0),
            exit_order_id=exit_result.get("order_id")
            or exit_result.get("exit_order_id"),
            exit_time=exit_result.get("exit_time", datetime.now(UTC)),
            close_reason=exit_result.get(
                "close_reason", exit_result.get("reason", "manual")
            ),
            commission=exit_result.get(
                "exit_commission", exit_result.get("commission")
            ),
            trade_id=exit_result.get("trade_id"),
            fee_asset=exit_result.get("fee_asset"),
            closed_by_strategy_id=exit_result.get("closed_by_strategy_id"),
            pnl_unknown=bool(exit_result.get("pnl_unknown", False)),
        )

    async def position_strategy_id(self, position_id: str) -> str | None:
        """The position's real strategy: from memory, else from the stored row (#969).

        None when the row names none. Raises when memory does not know and the row cannot be read in time.
        """
        record = self.position_records.get(position_id)
        strategy_id = known_strategy((record or {}).get("strategy_id"))
        if strategy_id is None:
            strategy_id = known_strategy(
                await position_client.stored_strategy_id(position_id)
            )
            if record is not None and strategy_id is not None:
                record["strategy_id"] = strategy_id
        return strategy_id

    async def record_position_close(
        self,
        position_id: str,
        exit_price: float | None,
        exit_qty: float,
        exit_order_id: str | None,
        exit_time: datetime | None,
        close_reason: str,
        commission: float | None = None,
        pnl_unknown: bool = False,
        trade_id: str | None = None,
        fee_asset: str | None = None,
        closed_by_strategy_id: str | None = None,
        close_actor: str | None = None,
        realized_pnl: Decimal | float | str | None = None,
        closure_reason: str | None = None,
        candidate_fills: list[dict[str, Any]] | None = None,
        commission_by_asset: dict[str, float] | None = None,
    ) -> dict[str, Any] | None:
        """Record a full or partial exchange fill against a position row.

        ``realized_pnl`` is the exchange's own gross realized P&L for this close (#927). When
        it parses to a finite value and the P&L is known, it replaces the price recomputation.

        The operation is keyed by ``position_id`` and is idempotent on the
        exchange fill order id. Persistence failures remain best-effort: the
        durable update is placed on the existing retry queue and never blocks
        the order path.
        """
        try:
            fill_key = (str(exit_order_id or ""), str(trade_id or ""))
            if exit_order_id and (
                fill_key in self._recorded_exit_fill_keys
                or (
                    not trade_id and str(exit_order_id) in self._recorded_exit_order_ids
                )
            ):
                return None
            record = self.position_records.get(position_id)
            if record is None:
                record = await position_client.get_position(position_id)
            if not record:
                logger.error("Position %s not found for close fill", position_id)
                return None

            entry_price = _decimal(
                record.get("entry_price", record.get("avg_price", 0.0))
            )
            position_side = str(record.get("position_side", "LONG"))
            current_qty = _decimal(
                record.get("quantity", record.get("entry_quantity", 0.0))
            )
            close_qty = min(max(_decimal(exit_qty), Decimal("0")), current_qty)
            if close_qty <= 0:
                return None
            exit_price_decimal = (
                _decimal(exit_price) if exit_price is not None else None
            )
            fee_known = commission is not None
            commission_decimal = _decimal(commission)
            if _decimal(exit_qty) > close_qty:
                # #1028: one stop can close several rows; this row pays its share of the fee, not all of it.
                share = close_qty / _decimal(exit_qty)
                commission_decimal *= share
                commission_by_asset = {
                    asset: float(_decimal(amount) * share)
                    for asset, amount in (commission_by_asset or {}).items()
                }
            if not fee_known:
                close_fill_unknown_fee_total.labels(
                    symbol=str(record.get("symbol", "unknown"))
                ).inc()
            exchange_gross: Decimal | None = None
            if realized_pnl is not None:
                try:
                    parsed = Decimal(str(realized_pnl))
                    exchange_gross = parsed if parsed.is_finite() else None
                except (InvalidOperation, ValueError):
                    exchange_gross = None
            pnl_unknown = pnl_unknown or (
                exit_price_decimal is None and exchange_gross is None
            )
            if pnl_unknown:
                gross_pnl = None
            elif exchange_gross is not None:
                gross_pnl = exchange_gross
            else:
                assert exit_price_decimal is not None
                gross_pnl = (
                    (exit_price_decimal - entry_price) * close_qty
                    if position_side == "LONG"
                    else (entry_price - exit_price_decimal) * close_qty
                )
            previous_pnl = _decimal(record.get("pnl", record.get("realized_pnl", 0.0)))
            previous_commission = _decimal(record.get("final_commission", 0.0))
            cumulative_pnl = None if pnl_unknown else previous_pnl + gross_pnl
            cumulative_commission = previous_commission + commission_decimal
            remaining_qty = max(current_qty - close_qty, Decimal("0"))
            status = "closed" if remaining_qty <= Decimal("0.000000000001") else "open"
            raw_entry_time = record.get("entry_time")
            entry_time = (
                raw_entry_time
                if isinstance(raw_entry_time, datetime)
                else (exit_time or datetime.now(UTC))
            )
            effective_exit_time = exit_time or datetime.now(UTC)
            if isinstance(entry_time, str):
                entry_time = datetime.fromisoformat(
                    str(entry_time).replace("Z", "+00:00")
                )
            if isinstance(effective_exit_time, str):
                effective_exit_time = datetime.fromisoformat(
                    str(effective_exit_time).replace("Z", "+00:00")
                )
            duration_seconds = max(
                int((effective_exit_time - entry_time).total_seconds()), 0
            )
            original_qty = _decimal(
                record.get(
                    "entry_quantity", record.get("original_quantity", current_qty)
                )
            )
            pnl_pct = (
                (
                    float(cumulative_pnl / (entry_price * original_qty) * 100)
                    if entry_price > 0 and original_qty > 0
                    else 0.0
                )
                if cumulative_pnl is not None
                else None
            )
            update_data = {
                "status": status,
                "quantity": float(remaining_qty),
                "exit_price": float(exit_price_decimal)
                if exit_price_decimal is not None
                else None,
                "exit_time": effective_exit_time,
                "exit_order_id": exit_order_id,
                "pnl": float(cumulative_pnl) if cumulative_pnl is not None else None,
                "pnl_pct": pnl_pct,
                "pnl_after_fees": None
                if cumulative_pnl is None
                else float(cumulative_pnl)
                - float(
                    fee_cost_usdt(
                        record.get("commission_total", 0.0),
                        record.get("fee_asset") or record.get("commission_asset"),
                        "record",
                    )
                )
                - float(fee_cost_usdt(cumulative_commission, fee_asset, "exit")),
                "duration_seconds": duration_seconds,
                "close_reason": close_reason,
                "close_actor": close_actor
                or self._close_actor_for_reason(close_reason),
                "final_commission": cumulative_commission,
                "pnl_unknown": pnl_unknown,
                "fee_status": "known" if fee_known else "unknown",
                "fee_asset": fee_asset,
                "strategy_id": record.get("strategy_id", "unknown"),
                "closed_by_strategy_id": known_strategy(closed_by_strategy_id)
                or record.get("strategy_id", "unknown"),
                "trade_id": trade_id,
            }
            update_data["final_commission"] = float(cumulative_commission)
            fee_parts: Any = record.get("exit_commission_by_asset")
            if commission_by_asset or fee_parts:
                # #977: ``commission`` holds one asset; the row also keeps every part, over all closes.
                parts = dict(
                    fee_parts
                    or (
                        {record.get("fee_asset") or "USDT": float(previous_commission)}
                        if previous_commission
                        else {}
                    )
                )
                added = commission_by_asset or (
                    {fee_asset or "USDT": float(commission_decimal)}
                    if fee_known
                    else {}
                )
                for asset, amount in added.items():
                    parts[asset] = parts.get(asset, 0.0) + amount
                update_data["exit_commission_by_asset"] = parts
            if pnl_unknown and not close_reason:
                update_data["close_reason"] = "pnl_unavailable"
            if (
                pnl_unknown
                and status == "closed"
                and close_reason in ("stop_loss", "take_profit")
                # An earlier part with an unknown P&L stays unknown, so the row's total does too.
                and not record.get("pnl_unknown")
            ):
                self.unpriced_stops[position_id] = (close_qty, previous_pnl)

            record.update(update_data)
            self.position_records[position_id] = record
            if exit_order_id:
                self._recorded_exit_order_ids.add(str(exit_order_id))
                self._recorded_exit_fill_keys.add(fill_key)

            # Only now, with the fill marked as recorded: a second report of it must not pass during this read.
            if known_strategy(record.get("strategy_id")) is None:
                try:
                    owner = await self.position_strategy_id(position_id)
                except Exception as read_error:
                    logger.warning(
                        "Strategy of position %s not readable at close (%s); left out of the write",
                        position_id,
                        read_error,
                    )
                    update_data = without_identity_downgrade(update_data)
                else:
                    if owner is not None:
                        update_data["strategy_id"] = owner
                        if known_strategy(update_data["closed_by_strategy_id"]) is None:
                            update_data["closed_by_strategy_id"] = owner
                            record["closed_by_strategy_id"] = owner

            try:
                result = await position_client.update_position(position_id, update_data)
            except Exception as persist_error:
                result = SimpleNamespace(ok=False, error=str(persist_error))
            if getattr(result, "ok", True) is False:
                if getattr(
                    result, "status_code", None
                ) == 404 and not persist_retry_queue.has_pending(position_id):
                    # 404 is terminal unless the create is still queued: then
                    # the close must queue behind it (FIFO) or the row lands open.
                    position_close_patch_404_total.labels(
                        symbol=str(record.get("symbol", "unknown")),
                        position_side=str(record.get("position_side", "unknown")),
                    ).inc()
                    logger.warning(
                        "Close PATCH got 404 for position %s; not retrying",
                        position_id,
                    )
                else:
                    self._queue_close_retry(position_id, record, update_data, result)

            await self._roll_daily_pnl_if_new_day()
            booking_day = effective_exit_time.astimezone(UTC).date().isoformat()
            fill_value = (gross_pnl or Decimal("0")) - (
                fee_cost_usdt(commission_decimal, fee_asset, f"day={booking_day}")
                if fee_known
                else Decimal("0")
            )
            seeded = await self._apply_to_ledger(booking_day, fill_value)
            if exit_order_id and gross_pnl is not None:
                self._row_booked_exit(str(exit_order_id), close_qty)
            if seeded:
                await self._persist_merged(booking_day, Decimal("0"))
                if booking_day == self._daily_pnl_date.isoformat():
                    total_daily_pnl_usd.labels(
                        exchange=record.get("exchange", "binance")
                    ).set(self.daily_pnl)

            position_data = {
                **record,
                **update_data,
                "gross_pnl": float(gross_pnl) if gross_pnl is not None else None,
            }
            await self._export_position_closed_metrics(position_data)
            client_order_id = record.get("client_order_id") or record.get(
                "position_id", position_id
            )
            part_id = close_part_id(
                "row",
                exit_order_id,
                record.get("entry_order_id") or position_id,
                # closed in one piece: no part, no id
                trade_id if status == "open" or current_qty < original_qty else None,
            )
            await execution_event_publisher.publish(
                event_type="position_closed",
                strategy_id=str(record.get("strategy_id", "unknown")),
                order_id=str(exit_order_id or ""),
                reason=close_reason,
                decision_id=record.get("decision_id"),
                timestamp=effective_exit_time,
                client_order_id=str(client_order_id),
                idempotency_key=(
                    f"position_closed:{exit_order_id}:{client_order_id}"
                    + (f":{part_id}" if part_id else "")
                    if exit_order_id
                    else None
                ),
                extra={
                    "position_id": position_id,
                    "entry_order_id": record.get("entry_order_id"),
                    "closed_quantity": float(close_qty),
                    "remaining_quantity": float(remaining_qty),
                    "exit_price": update_data["exit_price"],
                    "exit_time": effective_exit_time,
                    "reason": close_reason,
                    "actor": update_data["close_actor"],
                    "exit_order_id": exit_order_id,
                    "pnl_basis": "unknown" if pnl_unknown else "fifo_attributed",
                    "pnl_from_exchange": exchange_gross is not None and not pnl_unknown,
                    "closure_reason": closure_reason,
                    "candidate_fills": candidate_fills or [],
                    # #1027: of this part only; without a part id it stays the running total of the row
                    "pnl": position_data["gross_pnl"]
                    if part_id
                    else update_data["pnl"],
                    "fee": float(commission_decimal) if fee_known else None,
                    **({"trade_id": part_id} if part_id else {}),
                },
            )
            return position_data
        except Exception as e:
            logger.error("Error recording position close %s: %s", position_id, e)
            return None

    async def record_close_fee_share(
        self,
        position_id: str,
        commission: float,
        fee_asset: str,
        exit_order_id: str,
        exit_time: datetime | None,
    ) -> dict[str, Any] | None:
        """Book the missing exit fee of a row another path already closed (#946).

        Only the fee is booked: the row's gross P&L stays as it was. Refused (None) unless the
        row is closed with no exit fee yet, so the share is never booked twice.
        """
        try:
            record = self.position_records.get(position_id)
            fill_key = (str(exit_order_id), f"fee:{position_id}")
            if (
                not record
                or str(record.get("status")).lower() != "closed"
                or _decimal(record.get("final_commission") or 0.0) != 0
                or fill_key in self._recorded_exit_fill_keys
            ):
                return None
            fee = _decimal(commission)
            if not fee.is_finite() or fee <= 0:
                return None
            after_fees = record.get("pnl_after_fees")
            update_data: dict[str, Any] = {
                "final_commission": float(fee),
                "fee_status": "known",
                "fee_asset": fee_asset,
                "pnl_after_fees": None
                if after_fees is None
                else float(
                    _decimal(after_fees) - fee_cost_usdt(fee, fee_asset, "exit")
                ),
            }
            record.update(update_data)
            self._recorded_exit_fill_keys.add(fill_key)
            result: Any
            try:
                result = await position_client.update_position(position_id, update_data)
            except Exception as persist_error:
                result = SimpleNamespace(ok=False, error=str(persist_error))
            if getattr(result, "ok", True) is False:
                self._queue_close_retry(position_id, record, update_data, result)
            booking_day = (
                (exit_time or datetime.now(UTC)).astimezone(UTC).date().isoformat()
            )
            seeded = await self._apply_to_ledger(
                booking_day, -fee_cost_usdt(fee, fee_asset, f"day={booking_day}")
            )
            if seeded:
                await self._persist_merged(booking_day, Decimal("0"))
            return update_data
        except Exception as e:
            logger.error("Error booking exit fee share for %s: %s", position_id, e)
            return None

    async def record_late_stop_pnl(
        self,
        position_id: str,
        exit_price: Decimal,
        exit_quantity: Decimal,
        realized_pnl: Decimal,
        exit_order_id: str,
        commission: float | None,
    ) -> bool:
        """Book the P&L of a stop whose fill was unreadable at the close, once (#1032).

        Row and day total change here; the store is written by ``send_late_corrections``. ``commission`` is
        the USDT fee, None when unknown; a fee booked at the close is kept. False when nothing was booked.
        No event is sent: data-manager keeps the first event of a close, so a second one is dropped or counted twice.
        """
        record = self.position_records.get(position_id)
        closed = self.unpriced_stops.get(position_id)
        if not record or closed is None or not record.get("pnl_unknown"):
            return False
        quantity, known_before = closed
        if abs(exit_quantity - quantity) > Decimal("1e-8"):
            return False
        del self.unpriced_stops[position_id]  # before any await: once only
        pnl = known_before + realized_pnl
        late_fee = Decimal("0")
        if commission is not None and record.get("fee_status") != "known":
            late_fee = _decimal(commission)
            record["final_commission"] = float(
                _decimal(record.get("final_commission")) + late_fee
            )
            record["fee_status"] = "known"
            record["fee_asset"] = "USDT"
        entry_value = _decimal(
            record.get("entry_price", record.get("avg_price"))
        ) * _decimal(record.get("entry_quantity") or quantity)
        fields = {
            "exit_order_id": exit_order_id,
            "pnl_pct": float(pnl / entry_value * 100) if entry_value > 0 else 0.0,
            "pnl_after_fees": float(
                pnl
                - fee_cost_usdt(
                    record.get("commission_total", 0.0),
                    record.get("fee_asset") or record.get("commission_asset"),
                    "record",
                )
                - fee_cost_usdt(
                    record["final_commission"], record.get("fee_asset"), "exit"
                )
            ),
        }
        correction = {
            "exit_price": float(exit_price),
            "pnl": float(pnl),
            "final_commission": record["final_commission"],
            "fee_status": record["fee_status"],
            "fee_asset": record.get("fee_asset"),
            "correction_source": f"te1032-stop-fill:{exit_order_id}",
            "evidence": {
                "exit_order_id": exit_order_id,
                "exit_algo_id": str(record.get("exit_order_id")),
            },
        }
        record.update(
            fields, exit_price=float(exit_price), pnl=float(pnl), pnl_unknown=False
        )
        self._unsent_corrections[position_id] = [correction, fields, 0]
        # The day the row closed, as a good read books it, even when the fill was just before midnight.
        exit_time = record["exit_time"]
        if exit_time.tzinfo is None:
            exit_time = exit_time.replace(tzinfo=UTC)
        day = exit_time.astimezone(UTC).date().isoformat()
        await self._roll_daily_pnl_if_new_day()
        if await self._apply_to_ledger(day, realized_pnl - late_fee):
            await self._persist_merged(day, Decimal("0"))
        logger.info(
            "Late stop P&L booked for %s: order=%s pnl=%s day=%s",
            position_id,
            exit_order_id,
            pnl,
            day,
        )
        return True

    async def send_late_corrections(self) -> None:
        """Write booked late P&L to the store; a refused one is sent again on the next pass (#1032).

        One limit holds for the whole step (#1043). A correction it cuts off may have reached the store;
        sending the same values again is a no-op there.
        """
        deadline = asyncio.get_running_loop().time() + LATE_CORRECTION_LIMIT_S
        for position_id, entry in list(self._unsent_corrections.items()):
            correction, fields, tries = entry
            limit = asyncio.timeout_at(deadline)
            try:
                async with limit:
                    result: Any = await position_client.correct_closed_position(
                        position_id, correction, fields
                    )
            except Exception as exc:
                result = SimpleNamespace(ok=False, error=str(exc) or repr(exc))
            del self._unsent_corrections[position_id]
            if getattr(result, "ok", True) is not False:
                continue
            entry[2] = tries + 1
            give_up = entry[2] >= LATE_CORRECTION_TRIES
            if not give_up:
                # To the back, so one that hangs does not use up the limit of the others every pass.
                self._unsent_corrections[position_id] = entry
            logger.log(
                logging.ERROR if give_up else logging.WARNING,
                "Late stop P&L of %s not stored (try %d of %d): %s",
                position_id,
                entry[2],
                LATE_CORRECTION_TRIES,
                getattr(result, "error", result),
            )
            if limit.expired():
                logger.warning(
                    "Late stop P&L: limit of %.0f s reached, %d correction(s) still wait",
                    LATE_CORRECTION_LIMIT_S,
                    len(self._unsent_corrections),
                )
                break

    @staticmethod
    def _close_actor_for_reason(close_reason: str) -> str:
        if close_reason in {"stop_loss", "take_profit"}:
            return "protective_leg"
        if close_reason == "reconciled_to_exchange":
            return "reconciler"
        if close_reason in {"naked_position_grace_expired", "malformed_position"}:
            return "remediator"
        if close_reason == "manual":
            return "manual"
        if close_reason in {"exposure_cap", "cio_scale_out"}:
            return "exposure_cap"
        return "tradeengine"

    async def publish_unattributed_exchange_close(
        self,
        *,
        position_id: str,
        symbol: str,
        side: str,
        quantity: float,
        exit_price: float | None,
        exit_order_id: str,
        exit_time: datetime,
        closure_reason: str | None = None,
        candidate_fills: list[dict[str, Any]] | None = None,
    ) -> None:
        await execution_event_publisher.publish(
            event_type="unattributed_exchange_close",
            strategy_id="unknown",
            order_id=exit_order_id,
            reason="unattributed_exchange_close",
            timestamp=exit_time,
            client_order_id=position_id,
            idempotency_key=f"unattributed_exchange_close:{exit_order_id}:{position_id}",
            extra={
                "position_id": position_id,
                "symbol": symbol,
                "position_side": side,
                "closed_quantity": quantity,
                "exit_price": exit_price,
                "exit_time": exit_time,
                "actor": "unknown",
                "closure_reason": closure_reason,
                "candidate_fills": candidate_fills or [],
            },
        )

    def _queue_close_retry(
        self,
        position_id: str,
        record: dict[str, Any],
        update_data: dict[str, Any],
        result: Any,
    ) -> None:
        """Queue a failed close update without raising into order flow."""
        symbol = str(record.get("symbol", "unknown"))
        side = str(record.get("position_side", "unknown"))
        position_close_persist_failures_total.labels(
            symbol=symbol, position_side=side
        ).inc()
        logger.error(
            "Position close persistence failed for %s: %s",
            position_id,
            getattr(result, "error", result),
        )
        try:
            data = dict(update_data)
            data["_retry_position_id"] = position_id
            persist_retry_queue.enqueue(
                PendingWrite(
                    operation="update_position",
                    data=data,
                    symbol=symbol,
                    position_id=position_id,
                    last_error=str(getattr(result, "error", "") or ""),
                )
            )
        except Exception as exc:
            logger.error(
                "Failed to enqueue close persistence retry for %s: %s", position_id, exc
            )

    async def _export_position_opened_metrics(
        self, position_data: dict[str, Any]
    ) -> None:
        """Export metrics when position is opened"""
        try:
            strategy_id = position_data.get("strategy_id", "unknown")
            symbol = position_data.get("symbol", "unknown")
            position_side = position_data.get("position_side", "LONG")
            exchange = position_data.get("exchange", "binance")
            entry_price = position_data.get("entry_price", 0.0)

            # Increment position opened counter
            positions_opened_total.labels(
                strategy_id=strategy_id,
                symbol=symbol,
                position_side=position_side,
                exchange=exchange,
            ).inc()

            # Record entry price
            position_entry_price.labels(
                symbol=symbol, position_side=position_side, exchange=exchange
            ).observe(entry_price)

            logger.debug(
                f"Position opened metrics exported for {position_data.get('position_id')}"
            )

        except Exception as e:
            logger.error(f"Error exporting position opened metrics: {e}")

    async def _export_position_closed_metrics(
        self, position_data: dict[str, Any]
    ) -> None:
        """Export metrics when position is closed"""
        try:
            strategy_id = position_data.get("strategy_id", "unknown")
            symbol = position_data.get("symbol", "unknown")
            position_side = position_data.get("position_side", "LONG")
            exchange = position_data.get("exchange", "binance")
            close_reason = position_data.get("close_reason", "manual")
            pnl_after_fees = position_data.get("pnl_after_fees")
            pnl_pct = position_data.get("pnl_pct")
            duration_seconds = position_data.get("duration_seconds")
            exit_price = position_data.get("exit_price")
            entry_commission = position_data.get("commission_total") or 0.0
            final_commission = position_data.get("final_commission") or 0.0
            total_commission = entry_commission + final_commission

            if position_data.get("status") == "closed" and pnl_after_fees is not None:
                labels = {
                    "strategy_id": strategy_id,
                    "symbol": symbol,
                    "exchange": exchange,
                }
                entry_price_decimal = _decimal(position_data.get("entry_price"))
                stop_price = position_data.get("stop_loss_price")
                quantity = _decimal(
                    position_data.get(
                        "entry_quantity", position_data.get("quantity", 0.0)
                    )
                )
                stop_risk = (
                    abs(entry_price_decimal - _decimal(stop_price)) * quantity
                    if stop_price is not None
                    else Decimal("0")
                )
                realized_loss_usd.labels(**labels).set(float(pnl_after_fees))
                risk_at_stop_usd.labels(**labels).set(float(stop_risk))
                otel_realized_loss_usd.set(float(pnl_after_fees), labels)
                otel_risk_at_stop_usd.set(float(stop_risk), labels)

            # Increment position closed counter (final closes only)
            if position_data.get("status") == "closed":
                positions_closed_total.labels(
                    strategy_id=strategy_id,
                    symbol=symbol,
                    position_side=position_side,
                    close_reason=close_reason,
                    exchange=exchange,
                ).inc()

            if pnl_after_fees is not None:
                position_pnl_usd.labels(
                    strategy_id=strategy_id,
                    symbol=symbol,
                    position_side=position_side,
                    exchange=exchange,
                ).observe(pnl_after_fees)

            if pnl_pct is not None:
                position_pnl_percentage.labels(
                    strategy_id=strategy_id,
                    symbol=symbol,
                    position_side=position_side,
                    exchange=exchange,
                ).observe(pnl_pct)

            if duration_seconds is not None:
                position_duration_seconds.labels(
                    strategy_id=strategy_id,
                    symbol=symbol,
                    position_side=position_side,
                    close_reason=close_reason,
                    exchange=exchange,
                ).observe(duration_seconds)

            if exit_price is not None:
                position_exit_price.labels(
                    symbol=symbol, position_side=position_side, exchange=exchange
                ).observe(exit_price)

            # Record commission
            position_commission_usd.labels(
                strategy_id=strategy_id, symbol=symbol, exchange=exchange
            ).observe(total_commission)

            # Track win/loss once per final close. Partial closes are skipped so
            # wins + losses + breakeven + unknown equals closed (te#984). All
            # four series are created together so the first win of a label set
            # is visible to increase() (a series born at 1 reads as 0).
            if position_data.get("status") == "closed":
                outcomes = {
                    name: counter.labels(
                        strategy_id=strategy_id,
                        symbol=symbol,
                        position_side=position_side,
                        exchange=exchange,
                    )
                    for name, counter in (
                        ("win", positions_winning_total),
                        ("loss", positions_losing_total),
                        ("breakeven", positions_breakeven_total),
                        ("unknown", positions_unknown_pnl_total),
                    )
                }
                if pnl_after_fees is None:
                    outcomes["unknown"].inc()
                elif pnl_after_fees > 0:
                    outcomes["win"].inc()
                elif pnl_after_fees < 0:
                    outcomes["loss"].inc()
                else:
                    outcomes["breakeven"].inc()

            # Calculate and record ROI
            entry_price = position_data.get("entry_price")
            if entry_price is not None and exit_price is not None and entry_price > 0:
                roi = (exit_price - entry_price) / entry_price
                position_roi.labels(
                    strategy_id=strategy_id,
                    symbol=symbol,
                    position_side=position_side,
                    exchange=exchange,
                ).observe(roi)

            logger.debug(
                f"Position closed metrics exported for {position_data.get('position_id')}: "
                f"PnL={'unknown' if pnl_after_fees is None else f'${pnl_after_fees:.2f}'}, "
                f"Duration={'unknown' if duration_seconds is None else f'{duration_seconds}s'}"
            )

        except Exception as e:
            logger.error(f"Error exporting position closed metrics: {e}")

    @staticmethod
    def _config_error_fails_closed(reason: str) -> None:
        """In enforce mode a config read error must not fall back to a permissive default (petrosa-tradeengine#852).

        Counts it and raises ``ConfigUnavailable``; ``check_position_limits`` rejects an exposure-increasing
        order and lets a reducing one through on the default. report and off modes keep the default.
        """
        mode = caps_mode()
        if mode == "enforce":
            exposure_cap_check_errors_total.labels(reason=reason, mode=mode).inc()
            raise ConfigUnavailable(reason)

    async def _get_allowed_symbols(self) -> list[str]:
        """Return allowed_symbols from live config, falling back to DEFAULT_TRADING_PARAMETERS.

        Empty list means all symbols are permitted (safe default).
        """
        try:
            from tradeengine.api_filter_routes import get_config_manager

            mgr = get_config_manager()
            global_config = await mgr.get_config()
            if global_config and "allowed_symbols" in global_config:
                value = global_config["allowed_symbols"]
                if isinstance(value, list):
                    return value
        except Exception as e:
            logger.warning("Failed to get allowed_symbols from config: %s", e)
            self._config_error_fails_closed("allowed_symbols_error")

        from tradeengine.defaults import DEFAULT_TRADING_PARAMETERS

        return DEFAULT_TRADING_PARAMETERS.get("allowed_symbols", [])

    async def get_position_size_limit(self, symbol: str) -> float:
        """Get position size limit for symbol (checks config, then default)"""
        try:
            # Use the live config manager (started with MongoDB in api.py lifespan).
            # Importing the cold singleton from config_manager.py would always return
            # hardcoded defaults because it has no MongoDB client.
            from tradeengine.api_filter_routes import get_config_manager

            mgr = get_config_manager()
            symbol_config = await mgr.get_config(symbol=symbol)
            if symbol_config and symbol_config.get("max_position_size"):
                return float(symbol_config["max_position_size"])

            # Check global config
            global_config = await mgr.get_config()
            if global_config and global_config.get("max_position_size"):
                return float(global_config["max_position_size"])

        except Exception as e:
            logger.warning(f"Failed to get config limit for {symbol}: {e}")
            self._config_error_fails_closed("position_size_limit_error")

        # Fall back to environment variable default
        from shared.constants import MAX_POSITION_SIZE

        return MAX_POSITION_SIZE

    def get_risk_at_stop(self, *, gross: bool) -> float:
        total = 0.0
        by_symbol: dict[str, list[float]] = {}
        for key, record in self.positions.items():
            quantity = float(record.get("quantity", 0.0) or 0.0)
            entry = float(
                record.get(
                    "entry_price", record.get("avg_price", record.get("price", 0.0))
                )
                or 0.0
            )
            stop = record.get("stop_loss") or record.get("stop_loss_price")
            if not stop or entry <= 0:
                continue
            risk = quantity * abs(entry - float(stop))
            symbol = str(
                key[0] if isinstance(key, tuple) else record.get("symbol", key)
            )
            by_symbol.setdefault(symbol, []).append(risk)
        for values in by_symbol.values():
            total += (
                sum(values)
                if gross
                else abs(values[0] - values[1])
                if len(values) > 1
                else values[0]
            )
        return total

    async def check_position_limits(self, order: TradeOrder) -> bool:
        """Check if order meets position size limits with distributed state"""
        if not RISK_MANAGEMENT_ENABLED:
            self.rejection_reason = None
            return True

        # P6.3: Symbol whitelist check — runs before any expensive portfolio refresh.
        # Empty / unset list means all symbols are allowed (safe default).
        try:
            allowed_symbols = await self._get_allowed_symbols()
        except ConfigUnavailable as err:
            if self._order_increases_exposure(order):
                self.rejection_reason = str(err)
                logger.error("⛔ RISK REJECTION: %s for %s", err, order.symbol)
                return False
            allowed_symbols = []  # a reducing order must never be trapped
        if allowed_symbols and order.symbol not in allowed_symbols:
            self.rejection_reason = "symbol_not_allowed"
            logger.warning(
                "⛔ RISK REJECTION: Symbol %s not in allowed_symbols whitelist",
                order.symbol,
            )
            return False

        # Refresh portfolio value before checks (mandatory as per AC)
        if not await self._refresh_portfolio_value():
            self.rejection_reason = "refresh_failure"
            logger.error(
                f"⛔ RISK REJECTION: Failed to refresh portfolio value for {order.symbol} - aborting entry"
            )
            return False

        # AC-1 (#352): Explicit zero-capital guard — return a distinct reason before
        # _calculate_portfolio_exposure() hits the "safest for risk" 1.0 fallback.
        if self.total_portfolio_value <= 0:
            self.rejection_reason = "insufficient_margin"
            logger.error(
                f"⛔ RISK REJECTION: Insufficient margin — available capital is "
                f"${self.total_portfolio_value:.2f} (total_portfolio_value <= 0). "
                f"Order {order.symbol} rejected; check exchange account funding."
            )
            return False

        if await self._refresh_positions_from_data_manager() is False:
            self.rejection_reason = "refresh_failure"
            logger.error(
                "⛔ RISK REJECTION: Failed to refresh live positions for %s",
                order.symbol,
            )
            return False

        # NEW: Check absolute position size limit (from config or default)
        position_side = "LONG" if order.side == "buy" else "SHORT"
        position_key = (order.symbol, position_side)

        # AC2 (#459): when flag=on, source existing qty from ExchangeTruthStore.
        # Local self.positions used as fallback and for off/shadow modes.
        _use_exchange_qty = (
            TE_EXCHANGE_TRUTH_STORE_ENABLED == "on"
            and self.exchange_truth_store is not None
        )
        if _use_exchange_qty:
            _snap = self.exchange_truth_store.get_positions().get(position_key)  # type: ignore[union-attr]
            current_quantity = _snap.quantity if _snap is not None else 0.0
            _has_position = _snap is not None
        else:
            _has_position = position_key in self.positions
            current_quantity = (
                self.positions[position_key]["quantity"] if _has_position else 0.0
            )

        if _has_position or _use_exchange_qty:
            new_quantity = current_quantity + order.amount

            # Get limit from config (symbol-specific or global)
            try:
                max_position_size = await self.get_position_size_limit(order.symbol)
            except ConfigUnavailable as err:
                if self._order_increases_exposure(order):
                    self.rejection_reason = str(err)
                    logger.error("⛔ RISK REJECTION: %s for %s", err, order.symbol)
                    return False
                # a reducing order must never be trapped by an unreadable limit
                max_position_size = float("inf")

            if new_quantity > max_position_size:
                logger.warning(
                    f"Position size would exceed limit: {order.symbol} {position_side} "
                    f"current={current_quantity}, new={new_quantity}, max={max_position_size} "
                    f"(source={'exchange' if _use_exchange_qty else 'local'})"
                )
                self.rejection_reason = "absolute_position_size"
                return False

        # Check individual position size limit
        if (
            order.position_size_pct
            and order.position_size_pct > self.max_position_size_pct
        ):
            logger.warning(
                f"Position size {order.position_size_pct} exceeds limit "
                f"{self.max_position_size_pct}"
            )
            self.rejection_reason = "position_size_pct"
            return False

        # Algo order limits (prevent -4045 error). Every limit that is not the exposure gate runs
        # first, so an order that skips the exposure check (reduce-only, closes) or that cannot be
        # priced still meets it.
        if not await self.check_algo_order_limits(order):
            self.rejection_reason = "algo_order_limits"
            return False

        # Check portfolio exposure limit. Exposure is based on equity, and the
        # pending order is included only when it increases the position.
        current_exposure = self._calculate_portfolio_exposure()
        if self._portfolio_exposure_refresh_failed:
            self.rejection_reason = "refresh_failure"
            logger.error(
                "⛔ RISK REJECTION: Could not determine exchange position notional "
                "for %s — failing closed",
                order.symbol,
            )
            return False
        available_exposure = self._calculate_portfolio_exposure(
            denominator=self.total_portfolio_value
        )
        portfolio_exposure_ratio.labels(base="equity").set(current_exposure)
        portfolio_exposure_ratio.labels(base="available").set(available_exposure)
        portfolio_exposure_cap_ratio.set(self.max_portfolio_exposure_pct)

        projected_exposure = current_exposure
        exposure_gate_applies = self._order_increases_exposure(order)
        equity = getattr(self, "equity", 0.0)
        if exposure_gate_applies and equity <= 0:
            # The exposure cap is measured on equity: without it an increasing order cannot be projected.
            self.rejection_reason = "insufficient_margin"
            logger.error(
                f"⛔ RISK REJECTION: Insufficient margin — equity is ${equity:.2f} "
                f"(equity <= 0). Order {order.symbol} rejected; check exchange account funding."
            )
            return False
        if exposure_gate_applies:
            order_notional = self._order_notional(order)
            if order_notional is None:
                self.rejection_reason = "refresh_failure"
                logger.error(
                    "⛔ RISK REJECTION: Could not determine order notional for %s",
                    order.symbol,
                )
                return False
            projected_exposure += order_notional / equity

        if exposure_gate_applies and not self._check_exposure_caps(
            order, order_notional, equity
        ):
            if not (
                self._cap_rejection == "net_exposure_cap"
                and await self._verify_net_cap_breach(order, order_notional, equity)
            ):
                self.rejection_reason = self._cap_rejection or "exposure_cap"
                return False

        if (
            exposure_gate_applies
            and projected_exposure > self.max_portfolio_exposure_pct
        ):
            logger.warning(
                f"Portfolio exposure base=equity current={current_exposure:.2%} "
                f"projected={projected_exposure:.2%} available={available_exposure:.2%} "
                f"exceeds limit {self.max_portfolio_exposure_pct:.2%}"
            )
            self.rejection_reason = "portfolio_exposure"
            return False

        self.rejection_reason = None
        return True

    async def check_algo_order_limits(self, order: TradeOrder) -> bool:
        """Check if we have enough room for SL/TP orders on Binance"""
        # If exchange is not initialized or doesn't support the method, skip check
        if not self.exchange or not hasattr(self.exchange, "get_open_algo_orders"):
            return True

        try:
            # 1. Check Symbol-specific limit (max 10 OPEN orders only)
            # get_open_algo_orders queries Binance API for currently-open orders;
            # filled or cancelled orders are never included in this count.
            algo_orders = await self.exchange.get_open_algo_orders(symbol=order.symbol)
            open_count = len(algo_orders)
            # #569: refresh the open-algo-orders gauge on every check (i.e. on
            # every order attempt) so it reflects current exchange state.
            # symbol-labelled only — bounded to actively traded symbols.
            algo_orders_open.labels(symbol=order.symbol).set(open_count)
            otel_algo_orders_open.set(open_count, {"symbol": order.symbol})
            if open_count >= 9:  # Need 2 free slots for a new OCO pair (SL + TP)
                logger.warning(
                    f"⛔ RISK REJECTION: Algo order limit reached for {order.symbol} "
                    f"({open_count}/10 open orders). Cannot place OCO."
                )
                logger.debug(
                    f"Algo limit detail for {order.symbol}: only open (active) orders "
                    f"are counted; filled/cancelled orders do not contribute."
                )
                return False

            # 2. Check Account-wide limit (max 100 OPEN orders only)
            all_algo_orders = await self.exchange.get_open_algo_orders()
            global_open_count = len(all_algo_orders)
            if global_open_count >= 98:  # Leave room for simultaneous orders
                logger.warning(
                    f"⛔ RISK REJECTION: Global account algo order limit reached "
                    f"({global_open_count}/100 open orders). Cannot place OCO."
                )
                return False

            logger.debug(
                f"✅ Algo order limits OK for {order.symbol}: "
                f"symbol={open_count}/10, account={global_open_count}/100 open orders"
            )
            return True
        except Exception as e:
            # #600: was "return True  # Fail-safe to allow trades if API
            # check fails" — that comment lied: it was fail-OPEN, not
            # fail-safe. An algo-order-limit API failure now blocks the
            # entry order until the exchange query succeeds again, rather
            # than admitting an order whose SL/TP OCO may be rejected with
            # -4045 (max algo orders), leaving the position naked.
            logger.error(
                f"⛔ RISK REJECTION: Error checking algo order limits for "
                f"{order.symbol} — failing CLOSED (order rejected) rather "
                f"than risk placing an entry with no room for its SL/TP "
                f"OCO: {e}"
            )
            return False

    async def _refresh_positions_from_data_manager(self) -> bool:
        """Refresh the risk view from its configured authoritative source."""
        if TE_EXCHANGE_TRUTH_STORE_ENABLED == "on":
            return self._refresh_positions_from_exchange_truth_store()

        try:
            positions_data = await position_client.get_open_positions()
            refreshed_positions = {}

            for doc in positions_data:
                symbol = doc.get("symbol")
                if not symbol:
                    logger.warning("Skipping Data Manager document without symbol")
                    continue

                # Get position_side, default to LONG for backward compatibility
                position_side = doc.get("position_side", "LONG")
                position_key = (symbol, position_side)

                refreshed_positions[position_key] = {
                    "symbol": symbol,
                    "position_side": position_side,
                    "quantity": float(doc.get("quantity", 0.0)),
                    "avg_price": float(doc.get("avg_price", 0.0)),
                    "unrealized_pnl": float(doc.get("unrealized_pnl", 0.0)),
                    "realized_pnl": float(doc.get("realized_pnl", 0.0)),
                    "total_cost": float(doc.get("total_cost", 0.0)),
                    "total_value": float(doc.get("total_value", 0.0)),
                    "entry_time": doc.get("entry_time", datetime.now(UTC)),
                    "last_update": doc.get("last_update", datetime.now(UTC)),
                    "status": doc.get("status", "open"),
                }

            # Only update if positions have changed
            if refreshed_positions != self.positions:
                logger.info("Refreshing positions from Data Manager for consistency")
                self.positions = refreshed_positions
            return True

        except Exception as e:
            logger.error(f"Failed to refresh positions from Data Manager: {e}")
            return False

    async def check_daily_loss_limits(self) -> bool:
        """Check daily loss limits with distributed state"""
        await self._roll_daily_pnl_if_new_day()
        if not RISK_MANAGEMENT_ENABLED:
            return True

        # Refresh portfolio value before checks
        if not await self._refresh_portfolio_value():
            logger.error(
                "⛔ RISK REJECTION: Failed to refresh portfolio value - aborting check"
            )
            return False

        # Refresh daily P&L from Data Manager
        await self._refresh_daily_pnl_from_store()

        # #600: a failed refresh must not leave the kill-switch evaluating
        # against a stale/zero daily_pnl — fail CLOSED (reject new entries)
        # rather than trade blind through a Data Manager outage.
        if self._daily_pnl_refresh_stale:
            logger.warning(
                "⛔ RISK REJECTION: Daily P&L refresh failed (Data Manager "
                "unreachable) — failing CLOSED rather than evaluating the "
                "daily-loss kill-switch against a stale/zero value."
            )
            return False

        daily_loss_base = self._daily_loss_base or self.total_portfolio_value
        max_daily_loss = daily_loss_base * self.max_daily_loss_pct

        if self.daily_pnl < -max_daily_loss:
            logger.warning(
                f"Daily loss {self.daily_pnl:.2f} exceeds limit {-max_daily_loss:.2f}"
            )
            return False

        return True

    async def _catch_up_held_days(self) -> None:
        """Repeat unconfirmed day totals; the caller waits DAY_TOTAL_REPEAT_LIMIT_S at most.

        The step itself is not cancelled: a write given up on could still land
        later, over a newer total, and nobody would know. One step runs at a time.
        """
        if self._catch_up_task is None or self._catch_up_task.done():
            self._catch_up_task = asyncio.create_task(self._persist_held_days())
        task = self._catch_up_task
        await asyncio.wait({task}, timeout=DAY_TOTAL_REPEAT_LIMIT_S)
        if task.done():
            task.result()
        else:
            logger.warning(
                "Day total repeat still open after %ss; unconfirmed days: %s",
                DAY_TOTAL_REPEAT_LIMIT_S,
                sorted(self._unpersisted_days),
            )

    async def _persist_held_days(self) -> None:
        """Merge and persist fills held for past days once the store answers.

        Without this a held closing day waits for a later same-day fill and
        is lost on restart if none arrives.
        """
        today = datetime.now(UTC).date().isoformat()
        for day in sorted(self._unpersisted_days, reverse=True):  # today first
            await self._persist_merged(day, Decimal("0"))
        for day in [d for d in self._pending_fills if d != today]:
            if day in self._fill_ledger:
                continue
            try:
                stored = await position_client.get_daily_pnl(day)
            except Exception as exc:
                logger.error("Catch-up read of daily P&L for %s failed: %s", day, exc)
                continue
            # Re-check after the await: a concurrent fill may have seeded the day.
            if day in self._fill_ledger:
                continue
            # No stored row (None) means zero; read errors were skipped above.
            await self._persist_merged(day, self._seed_ledger(day, stored or 0))

    async def _refresh_daily_pnl_from_store(self) -> None:
        """Refresh daily P&L from the MongoDB-backed trading store.

        A missing row is treated as an untrusted baseline and fails closed.
        """
        try:
            if await self._roll_daily_pnl_if_new_day():
                return
            await self._catch_up_held_days()
            today = datetime.now(UTC).date().isoformat()
            before = self._fill_ledger.get(today)
            unconfirmed = today in self._unpersisted_days
            record = await position_client.get_daily_pnl_record(today)
            daily_pnl = None if record is None else record["daily_pnl"]
            if record is not None and daily_pnl is not None:
                self.daily_pnl = float(daily_pnl)
                # The stored total may lack a booking that is unconfirmed or was made during
                # the read. Use the lower of the two totals: that can stop an order the
                # stored total allows, never the other way round (#1055).
                total = self._fill_ledger.get(today)
                if total is not None and (unconfirmed or total != before):
                    self.daily_pnl = min(self.daily_pnl, float(total))
                # The startup load may have failed: restore the stored base
                # before unblocking, so a post-loss sample does not replace it.
                self._restore_loss_base(record)
                # Seed so later fills add.
                if today not in self._fill_ledger:
                    await self._persist_merged(
                        today, self._seed_ledger(today, daily_pnl)
                    )
                self._daily_pnl_refresh_stale = False
            else:
                self._daily_pnl_refresh_stale = True
                logger.critical(
                    "No persisted daily P&L exists for today; daily-loss "
                    "risk check fails closed until a baseline is persisted."
                )
        except Exception as e:
            logger.error(
                f"⛔ Failed to refresh daily P&L from MongoDB trading store — the "
                f"daily-loss kill-switch will fail CLOSED until refresh "
                f"succeeds again: {e}"
            )
            self._daily_pnl_refresh_stale = True

    @staticmethod
    def _snapshot_price(snapshot: Any) -> float:
        """The price to value an exchange position at: its mark price; else the mark implied by its entry price
        and unrealized P&L (``entry + upnl / quantity`` on a LONG, ``entry - upnl / quantity`` on a SHORT);
        else its entry price. 0.0 only when the snapshot carries none of them (then the check fails closed)."""
        mark = float(snapshot.mark_price or 0.0)
        if mark > 0:
            return mark
        entry = float(snapshot.entry_price or 0.0)
        quantity = abs(float(snapshot.quantity))
        if entry > 0 and quantity > 0:
            side = str(snapshot.side or "").upper()
            direction = (
                1.0
                if side == "LONG"
                else -1.0
                if side == "SHORT"
                else (1.0 if snapshot.quantity > 0 else -1.0)
            )
            implied = (
                entry + direction * float(snapshot.unrealized_pnl or 0.0) / quantity
            )
            return implied if implied > 0 else entry
        return entry if entry > 0 else 0.0

    def _position_notional(self) -> float:
        """Return current position notional from the selected hedge policy."""
        self._portfolio_exposure_refresh_failed = False
        policy = getattr(self.settings, "te_hedge_netting_policy", "allow_both")

        def total_by_policy(values: dict[str, dict[str, float]]) -> float:
            if policy != "net":
                return sum(sum(sides.values()) for sides in values.values())
            return sum(
                abs(sides.get("LONG", 0.0) - sides.get("SHORT", 0.0))
                for sides in values.values()
            )

        if TE_EXCHANGE_TRUTH_STORE_ENABLED == "on":
            store = self.exchange_truth_store
            if store is None or not store.is_ready:
                self._portfolio_exposure_refresh_failed = True
                return 0.0

            by_symbol: dict[str, dict[str, float]] = {}
            for snapshot in store.get_positions().values():
                if abs(snapshot.quantity) < 1e-9:
                    continue
                notional = abs(snapshot.notional)
                if notional <= 0:
                    # A snapshot from a fresh ACCOUNT_UPDATE has the quantity, the entry price and the
                    # unrealized P&L but neither a notional nor a mark price: price it from what it does
                    # carry instead of failing the whole check (#755).
                    price = self._snapshot_price(snapshot)
                    if price <= 0:
                        self._portfolio_exposure_refresh_failed = True
                        return 0.0
                    notional = abs(snapshot.quantity) * price
                side = str(snapshot.side or "").upper()
                if side not in {"LONG", "SHORT"}:
                    side = "LONG" if snapshot.quantity > 0 else "SHORT"
                by_symbol.setdefault(str(snapshot.symbol), {}).setdefault(side, 0.0)
                by_symbol[str(snapshot.symbol)][side] += notional
            return total_by_policy(by_symbol)

        by_symbol = {}
        for position in self.positions.values():
            quantity = abs(float(position.get("quantity", 0)))
            price = float(position.get("mark_price", position.get("avg_price", 0.0)))
            symbol = str(position.get("symbol", ""))
            side = str(position.get("side", "")).upper()
            if side not in {"LONG", "SHORT"}:
                side = "LONG" if float(position.get("quantity", 0)) >= 0 else "SHORT"
            by_symbol.setdefault(symbol, {}).setdefault(side, 0.0)
            by_symbol[symbol][side] += quantity * price
        return total_by_policy(by_symbol)

    def _order_increases_exposure(self, order: TradeOrder) -> bool:
        """Return whether an order adds gross notional to an existing position."""
        if order.reduce_only:
            return False

        explicit_side = order.position_side
        position_side = (
            explicit_side or ("LONG" if order.side == "buy" else "SHORT")
        ).upper()
        position_key = (order.symbol, position_side)
        if explicit_side is None:
            opposite_side = "SHORT" if position_side == "LONG" else "LONG"
            opposite_key = (order.symbol, opposite_side)
            if opposite_key in self.positions:
                position_side, position_key = opposite_side, opposite_key
        if TE_EXCHANGE_TRUTH_STORE_ENABLED == "on" and self.exchange_truth_store:
            snapshots = self.exchange_truth_store.get_positions()
            snapshot = snapshots.get(position_key)
            if snapshot is None and explicit_side is None:
                opposite_side = "SHORT" if position_side == "LONG" else "LONG"
                snapshot = snapshots.get((order.symbol, opposite_side))
                if snapshot is not None:
                    position_side = opposite_side
            current_quantity = abs(snapshot.quantity) if snapshot else 0.0
        else:
            position = self.positions.get(position_key)
            current_quantity = (
                abs(float(position.get("quantity", 0))) if position else 0.0
            )

        if current_quantity <= 0:
            return True
        is_same_direction = (position_side == "LONG" and order.side == "buy") or (
            position_side == "SHORT" and order.side == "sell"
        )
        return is_same_direction or order.amount > current_quantity

    def _order_notional(self, order: TradeOrder) -> float | None:
        """Estimate pending order notional using its price or a current mark."""
        explicit_price = order.target_price
        price = None if order.type.lower() == "market" else explicit_price
        if (
            not price
            and TE_EXCHANGE_TRUTH_STORE_ENABLED == "on"
            and self.exchange_truth_store
        ):
            position_side = (
                order.position_side or ("LONG" if order.side == "buy" else "SHORT")
            ).upper()
            snapshots = self.exchange_truth_store.get_positions()
            snapshot = snapshots.get((order.symbol, position_side))
            if snapshot is None and order.position_side is None:
                opposite_side = "SHORT" if position_side == "LONG" else "LONG"
                snapshot = snapshots.get((order.symbol, opposite_side))
            price = snapshot.mark_price if snapshot else None
        if not price:
            position_side = (
                order.position_side or ("LONG" if order.side == "buy" else "SHORT")
            ).upper()
            position = self.positions.get((order.symbol, position_side))
            if position:
                price = position.get("mark_price", position.get("avg_price"))
        if not price:
            price = explicit_price
        if not price or price <= 0:
            return None
        return abs(order.amount) * float(price)

    def _calculate_portfolio_exposure(self, denominator: float | None = None) -> float:
        """Calculate current portfolio exposure

        Returns 1.0 (100%) when portfolio value is zero/negative as a safety
        guard. The zero-capital guard in check_position_limits() (AC-1 #352)
        intercepts this case first with a distinct ``insufficient_margin``
        rejection reason; callers should inspect rejection_reason rather than
        relying on this float value alone for diagnostics.
        """
        equity = getattr(self, "equity", 0.0)
        if equity <= 0:
            return 1.0
        if denominator is None:
            denominator = equity
        if denominator <= 0:
            return 1.0
        total_notional = self._position_notional()
        if self._portfolio_exposure_refresh_failed:
            return 1.0
        return total_notional / denominator

    def get_cio_portfolio_summary(self, symbol: str) -> dict[str, Any]:
        """
        Calculates real-time portfolio metrics for the CIO reasoning loop.

        #587: sources positions via ``get_positions()`` rather than the raw
        ``self.positions`` journal dict, so this mirrors exactly what
        ``/positions`` returns. When TE_EXCHANGE_TRUTH_STORE_ENABLED=on,
        ``get_positions()`` returns exchange-authoritative snapshots —
        before this fix, ``/state``'s ``open_positions_count`` read the
        local audit journal directly and could diverge from exchange truth
        (e.g. stale entries never pruned on close), while ``/positions``
        (via ``get_positions()``) already reported the exchange-
        authoritative count. Using the same accessor here makes both
        endpoints agree by construction instead of patching the count
        independently.
        """
        total_value = self.total_portfolio_value
        if total_value <= 0:
            return {
                "gross_exposure": 0.0,
                "same_asset_pct": 0.0,
                "open_positions_count": 0,
            }

        total_exposure = 0.0
        same_asset_value = 0.0
        open_count = 0

        for key, pos in self.get_positions().items():
            qty = pos.get("quantity", 0.0)
            if qty != 0:
                open_count += 1
                pos_value = abs(qty * pos.get("avg_price", 0.0))
                total_exposure += pos_value
                # Check if this position is for the requested symbol
                pos_symbol = key[0] if isinstance(key, tuple) else str(key)
                if pos_symbol == symbol:
                    same_asset_value += pos_value

        return {
            "gross_exposure": total_exposure / total_value,
            "same_asset_pct": same_asset_value / total_value,
            "open_positions_count": open_count,
        }

    def get_positions(self) -> dict[tuple[str, str], dict[str, Any]]:
        """Get all current positions.

        When TE_EXCHANGE_TRUTH_STORE_ENABLED=on and the store is seeded, returns
        exchange-authoritative snapshots (AC2/AC3 — #459).  Local self.positions
        continues to be populated as an audit journal regardless of the flag.

        When TE_EXCHANGE_TRUTH_STORE_ENABLED=shadow, reads BOTH sources, emits
        tradeengine_exchange_truth_shadow_delta_total on any divergence, and
        returns local (authority unchanged — AC1 of #461).
        """
        if (
            TE_EXCHANGE_TRUTH_STORE_ENABLED == "on"
            and self.exchange_truth_store is not None
        ):
            snapshots = self.exchange_truth_store.get_positions()
            return {
                k: {
                    "symbol": v.symbol,
                    "position_side": v.side,
                    "quantity": v.quantity,
                    "avg_price": v.entry_price,
                    "mark_price": v.mark_price,
                    "notional": v.notional,
                    "unrealized_pnl": v.unrealized_pnl,
                    "realized_pnl": 0.0,
                    # The cost basis of the open quantity: the exchange's entry price is its average, so a
                    # position of 0.673 ETH at 2710.40 costs 1824, not just the last fill (#737).
                    "total_cost": v.quantity * v.entry_price,
                    "total_value": _exchange_position_value(v),
                    "entry_time": self.positions.get(k, {}).get(
                        "entry_time", v.updated_at
                    ),
                    "last_update": v.updated_at,
                    "status": "open",
                    "source": "exchange",
                }
                for k, v in snapshots.items()
            }

        # AC1 (#461): shadow mode — compare local vs exchange, emit deltas, return local.
        if (
            TE_EXCHANGE_TRUTH_STORE_ENABLED == "shadow"
            and self.exchange_truth_store is not None
        ):
            exchange_snaps = self.exchange_truth_store.get_positions()
            local_copy = self.positions.copy()

            for key, local_pos in local_copy.items():
                symbol, side = key
                exchange_snap = exchange_snaps.get(key)
                if exchange_snap is None:
                    exchange_truth_shadow_delta_total.labels(
                        symbol=symbol, side=side, field="missing_in_exchange"
                    ).inc()
                    logger.warning(
                        "shadow_delta: %s/%s present locally but absent from exchange",
                        symbol,
                        side,
                    )
                    continue
                local_qty = float(local_pos.get("quantity", 0))
                if abs(local_qty - exchange_snap.quantity) > 1e-8:
                    exchange_truth_shadow_delta_total.labels(
                        symbol=symbol, side=side, field="quantity"
                    ).inc()
                    logger.warning(
                        "shadow_delta: %s/%s quantity local=%.6f exchange=%.6f",
                        symbol,
                        side,
                        local_qty,
                        exchange_snap.quantity,
                    )

            for key in exchange_snaps:
                if key not in local_copy:
                    symbol, side = key
                    exchange_truth_shadow_delta_total.labels(
                        symbol=symbol, side=side, field="missing_in_local"
                    ).inc()
                    logger.warning(
                        "shadow_delta: %s/%s present on exchange but absent locally",
                        symbol,
                        side,
                    )

        return self.positions.copy()

    def get_positions_source(self) -> str:
        """Return the source represented by the current position accessor."""
        return (
            "exchange"
            if TE_EXCHANGE_TRUTH_STORE_ENABLED == "on"
            and self.exchange_truth_store is not None
            else "local"
        )

    def get_position(
        self, symbol: str, position_side: str | None = None
    ) -> dict[str, Any] | None:
        """Get specific position

        Args:
            symbol: Trading symbol (e.g., BTCUSDT)
            position_side: Position side (LONG or SHORT). If None, returns first found position.

        Returns:
            Position data dict or None if not found
        """
        if position_side:
            # Get specific position by symbol and side
            position_key = (symbol, position_side)
            return self.positions.get(position_key)
        else:
            # Get first position for symbol (backward compatibility)
            for key, position in self.positions.items():
                if isinstance(key, tuple):
                    pos_symbol, _ = key
                else:
                    pos_symbol = str(key)

                if pos_symbol == symbol:
                    return position
            return None

    def get_positions_by_symbol(self, symbol: str) -> list[dict[str, Any]]:
        """Get all positions for a symbol (useful in hedge mode)

        Args:
            symbol: Trading symbol (e.g., BTCUSDT)

        Returns:
            List of position dicts for the symbol (may include both LONG and SHORT)
        """
        positions = []
        for key, position in self.positions.items():
            if isinstance(key, tuple):
                pos_symbol, _ = key
            else:
                pos_symbol = str(key)

            if pos_symbol == symbol:
                positions.append(position)
        return positions

    def get_daily_pnl(self) -> float:
        """Get current daily P&L"""
        return self.daily_pnl

    def get_total_unrealized_pnl(self) -> float:
        """Get total unrealized P&L across all positions"""
        total_unrealized = 0.0
        for position in self.positions.values():
            total_unrealized += position.get("unrealized_pnl", 0.0)
        return total_unrealized

    def get_notional_summary(self) -> tuple[float, float]:
        """Return gross and signed net notional using mark prices when present."""
        gross = 0.0
        net = 0.0
        for position in self.get_positions().values():
            quantity = abs(float(position.get("quantity", 0.0)))
            mark_price = float(
                position.get("mark_price")
                or position.get("current_price")
                or position.get("avg_price", 0.0)
            )
            notional = quantity * mark_price
            signed_notional = (
                notional
                if str(position.get("position_side", "LONG")).upper() == "LONG"
                else -notional
            )
            gross += abs(notional)
            net += signed_notional
        return gross, net

    def _stop_floor_fraction(self, symbol: str) -> float:
        """The stop floor as a fraction: the derived floor when that provider exists, else the fixed value."""
        try:
            from tradeengine.stop_floor import stop_floor  # petrosa-tradeengine#742

            return stop_floor.floor(symbol).fraction
        except Exception:
            from shared.config import Settings

            try:
                return float(Settings().te_min_sl_distance_pct) / 100.0
            except Exception:
                return 0.06

    def stop_risk_usd(self) -> float:
        """Worst-case loss if every aggregated leg's stop is hit (rule 23's stop-risk budget).

        One netted leg per (symbol, side): the leg's quantity from the exchange-authoritative positions, its
        stop the quantity-weighted stop of the rows that opened it, measured from the mark.
        """
        total = 0.0
        records = list(getattr(self, "position_records", {}).values())
        for key, position in self.get_positions().items():
            symbol = str(
                position.get("symbol") or (key[0] if isinstance(key, tuple) else key)
            )
            side = str(position.get("position_side", "LONG")).upper()
            side = {"BUY": "LONG", "SELL": "SHORT"}.get(side, side)
            quantity = abs(float(position.get("quantity", 0.0)))
            mark = float(
                position.get("mark_price")
                or position.get("current_price")
                or position.get("avg_price", 0.0)
            )
            weighted = weight = 0.0
            for record in records:
                if (
                    str(record.get("symbol")) == symbol
                    and str(record.get("position_side", "LONG")).upper()
                    in (side, "BUY" if side == "LONG" else "SELL")
                    and record.get("stop_loss")
                ):
                    q = abs(float(record.get("quantity") or 0.0))
                    weighted += q * float(record["stop_loss"])
                    weight += q
            stop = weighted / weight if weight > 0 else None
            total += leg_stop_risk(
                quantity, mark, stop, side, self._stop_floor_fraction(symbol)
            )
        return total

    async def _verify_net_cap_breach(
        self, order: TradeOrder, order_notional: float, equity: float
    ) -> bool:
        """True when a ``net_exposure_cap`` breach does not hold against fresh inputs (petrosa-tradeengine#883).

        The cap reads cached exchange positions and cached risk inputs; once either is wrong every increasing
        order is rejected and nothing refreshes them. Before rejecting, fetch the exchange positions and the risk
        inputs once and recheck. At most one fetch per ``NET_CAP_VERIFY_SECONDS``: inside the window
        an order that breaches is rejected without a fetch, even right after a recheck cleared one, so a breach
        adds no call per order. A failed or slow fetch keeps the rejection.
        """
        now = time.monotonic()
        if now - self._net_cap_verified_at < NET_CAP_VERIFY_SECONDS:
            net_exposure_verify_total.labels(outcome="skipped").inc()
            return False
        self._net_cap_verified_at = now
        try:
            raw, _ = await asyncio.wait_for(
                asyncio.gather(
                    self.exchange.get_position_info(), risk_inputs_cache.refresh()
                ),
                timeout=NET_CAP_VERIFY_TIMEOUT_SECONDS,
            )
            by_symbol = _notional_from_exchange(raw)
        except Exception:
            logger.exception("Net exposure cap verification failed; rejecting")
            net_exposure_verify_total.labels(outcome="failed").inc()
            return False
        if self._check_exposure_caps(order, order_notional, equity, by_symbol):
            net_exposure_verify_total.labels(outcome="cleared").inc()
            logger.warning(
                "EXPOSURE_CAP net_exposure_cap cleared on fresh exchange positions and risk inputs: %s",
                order.symbol,
            )
            return True
        net_exposure_verify_total.labels(outcome="confirmed").inc()
        return False

    def _check_exposure_caps(
        self,
        order: TradeOrder,
        order_notional: float,
        equity: float,
        by_symbol: dict[str, dict[str, float]] | None = None,
    ) -> bool:
        """Volatility-derived net and per-symbol caps and the stop-risk budget (petrosa-tradeengine#731).

        In ``report`` mode (the default) a breach is logged and the order goes on; in ``enforce`` mode it is
        rejected. If the check itself raises, ``enforce`` fails closed (reason ``exposure_cap_error``);
        ``report`` lets the order through. Only exposure-increasing orders reach this check, so a
        broken check cannot trap an open position. Always counted and logged once. Never raises.
        """
        self._cap_rejection = None
        mode = caps_mode()
        if mode == "off":
            return True
        try:
            if by_symbol is None:
                by_symbol = self.get_notional_by_symbol()
            net = {s: v["net"] for s, v in by_symbol.items()}
            gross = {s: v["gross"] for s, v in by_symbol.items()}
            if equity > 0:
                cap = net_cap(
                    net, risk_inputs_cache.current(), risk_budget(), stress_quantile()
                )
                net_exposure_ratio.set(abs(sum(net.values())) / equity)
                net_exposure_cap_ratio.labels(source=cap.source).set(cap.ratio)
            side = (
                order.position_side or ("LONG" if order.side == "buy" else "SHORT")
            ).upper()
            signed = order_notional if side == "LONG" else -order_notional
            price = float(order.target_price or 0.0) or (
                order_notional / float(order.amount) if order.amount else 0.0
            )
            stop = (
                abs(price - float(order.stop_loss)) / price
                if order.stop_loss and price > 0
                else float(order.stop_loss_pct or 0.0)
            )
            new_risk = order_notional * max(
                stop, self._stop_floor_fraction(order.symbol)
            )
            breaches = check_projection(
                symbol=order.symbol,
                signed_notional=signed,
                equity=equity,
                net_by_symbol=net,
                gross_by_symbol=gross,
                stop_risk_usd=self.stop_risk_usd(),
                new_stop_risk_usd=new_risk,
                inputs=risk_inputs_cache.current(),
            )
        except Exception:
            exposure_cap_check_errors_total.labels(
                reason="exposure_cap_error", mode=mode
            ).inc()
            if mode == "enforce":
                logger.exception(
                    "Exposure caps check failed; the order is blocked (enforce mode)"
                )
                self._cap_rejection = "exposure_cap_error"
                return False
            logger.exception(
                "Exposure caps check failed; the order is not blocked (%s mode)", mode
            )
            return True
        for breach in breaches:
            logger.warning(
                "EXPOSURE_CAP %s (%s): %s %s",
                breach.cap,
                mode,
                order.symbol,
                breach.detail,
            )
        if breaches and mode == "enforce":
            self._cap_rejection = breaches[0].cap
            return False
        return True

    def exposure_caps_state(self) -> dict[str, Any]:
        """``/state`` ``risk_limits.exposure_caps``."""
        by_symbol = self.get_notional_by_symbol()
        return caps_snapshot(
            equity=float(getattr(self, "equity", 0.0) or 0.0),
            net_by_symbol={s: v["net"] for s, v in by_symbol.items()},
            gross_by_symbol={s: v["gross"] for s, v in by_symbol.items()},
            symbols=list(SUPPORTED_SYMBOLS),
            stop_risk_usd=self.stop_risk_usd(),
            inputs=risk_inputs_cache.current(),
            gross_ratio=self.max_portfolio_exposure_pct,
        )

    def get_notional_by_symbol(self) -> dict[str, dict[str, float]]:
        """Per symbol: gross, signed net, long and short notional (USD), from the open positions.

        Uses mark prices when present, like ``get_notional_summary`` (whose totals these add up to). A
        symbol with both a LONG and a SHORT (hedge mode) shows both legs and their net.
        """
        out: dict[str, dict[str, float]] = {}
        for key, position in self.get_positions().items():
            symbol = str(
                position.get("symbol") or (key[0] if isinstance(key, tuple) else key)
            )
            quantity = abs(float(position.get("quantity", 0.0)))
            mark_price = float(
                position.get("mark_price")
                or position.get("current_price")
                or position.get("avg_price", 0.0)
            )
            notional = quantity * mark_price
            if notional == 0.0:
                continue
            entry = out.setdefault(
                symbol, {"gross": 0.0, "net": 0.0, "long": 0.0, "short": 0.0}
            )
            if str(position.get("position_side", "LONG")).upper() == "LONG":
                entry["long"] += notional
                entry["net"] += notional
            else:
                entry["short"] += notional
                entry["net"] -= notional
            entry["gross"] += notional
        return out

    def get_portfolio_summary(self) -> dict[str, Any]:
        """Get portfolio summary"""
        total_positions = len(self.positions)
        total_exposure = self._calculate_portfolio_exposure()
        total_unrealized = self.get_total_unrealized_pnl()
        gross_notional, net_notional = self.get_notional_summary()

        return {
            "total_positions": total_positions,
            "total_exposure": total_exposure,
            "exposure_base": "equity",
            "equity_exposure": total_exposure,
            "available_exposure": self._calculate_portfolio_exposure(
                denominator=self.total_portfolio_value
            ),
            "daily_pnl": self.daily_pnl,
            "total_unrealized_pnl": total_unrealized,
            "portfolio_value": self.total_portfolio_value,
            "capital_base": self.capital_base,
            "equity": self.equity,
            "available_margin": self.available_margin,
            "capital_base_as_of": (
                self.capital_base_as_of.isoformat() if self.capital_base_as_of else None
            ),
            "gross_notional": gross_notional,
            "net_notional": net_notional,
            "max_position_size_pct": self.max_position_size_pct,
            "max_daily_loss_pct": self.max_daily_loss_pct,
            "max_portfolio_exposure_pct": self.max_portfolio_exposure_pct,
            "last_sync_time": (
                self.last_sync_time.isoformat() if self.last_sync_time else None
            ),
            "positions_store": "data-manager",
            "store_reachable": self._store_reachable,
        }

    async def reset_daily_pnl(self) -> None:
        """Compatibility wrapper for the rollover helper's forced reset."""
        await self._roll_daily_pnl_if_new_day(force=True)

    def set_portfolio_value(self, value: float) -> None:
        """Set total portfolio value"""
        self.total_portfolio_value = value
        if self._daily_loss_base is None:
            self._daily_loss_base = value
        logger.info(f"Portfolio value updated to {value:.2f}")

    def set_risk_limits(
        self,
        max_position_size_pct: float,
        max_daily_loss_pct: float,
        max_portfolio_exposure_pct: float,
    ) -> None:
        """Set risk management limits"""
        self.max_position_size_pct = max_position_size_pct
        self.max_daily_loss_pct = max_daily_loss_pct
        self.max_portfolio_exposure_pct = max_portfolio_exposure_pct
        logger.info(
            f"Risk limits updated: position={max_position_size_pct:.1%}, "
            f"daily_loss={max_daily_loss_pct:.1%}, "
            f"exposure={max_portfolio_exposure_pct:.1%}"
        )

    async def health_check(self) -> dict[str, Any]:
        """Health check for position manager"""
        settings = getattr(self, "settings", None)
        threshold = max(
            1, int(getattr(settings, "te_position_persist_failure_threshold", 3))
        )
        failures = getattr(self, "_entry_persist_failures_consecutive", 0)
        degraded = failures >= threshold
        positions = self.get_positions()
        return {
            "status": "degraded" if degraded else "healthy",
            "positions_count": len(positions),
            "positions_source": self.get_positions_source(),
            "last_sync": (
                self.last_sync_time.isoformat() if self.last_sync_time else None
            ),
            "positions_store": "data-manager",
            "store_reachable": self._store_reachable,
            "entry_persist_failures_consecutive": failures,
            "entry_persist_failure_threshold": threshold,
        }


# Global position manager instance
position_manager = PositionManager()
