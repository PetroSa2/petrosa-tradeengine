"""Open position rows against the exchange position (petrosa-tradeengine#739).

Tradeengine writes one ``positions`` row per entry order, but the exchange holds one netted position per
(symbol, side). A row is closed only by the path that knows its ``position_id`` (its own OCO pair, the close
paths that carry its id), so when the exchange position is closed or reduced another way (a netted stop or
take-profit on the combined quantity, remediation, a manual close) the other rows of that side stay ``open`` for
ever and the ledger shows more open groups than the exchange has.

The model: **the exchange quantity is the truth for a (symbol, side)**. When the open rows add up to more than the
exchange holds, the excess is allocated oldest first (FIFO): older rows are closed in full, the next one is
reduced. #831: before booking, the symbol's closing fills are read (``fetch_closure``, the helper the ghost
reconciler shares). A row whose closing fills are attributed exactly gets the fills' exit price and commission;
any other row is booked without a P&L (``pnl_unknown``) and the reason is counted, because a made-up price
would be a made-up P&L. Rows younger than a grace period are left alone (the exchange may not show their
fill yet), and a plan must be seen on consecutive passes before it is applied. Mode ``dry_run`` (the default)
only logs and measures the plan; ``close`` applies it; ``off`` disables the pass.
"""

from __future__ import annotations

import inspect
import logging
import time
from dataclasses import dataclass, field
from datetime import UTC, datetime
from decimal import Decimal, InvalidOperation
from typing import Any, Literal

from prometheus_client import Counter, Gauge

from shared.fees import fills_fee_problem
from tradeengine.external_close_fills import (
    PNL_SOURCE_EXCHANGE_FILLS,
    SHARED_PNL_TOLERANCE_ABS,
    SHARED_PNL_TOLERANCE_NOTIONAL,
    FillsFetcher,
    attribute_closing_fills,
    closing_fill_candidates,
    fetch_closure,
    leg_exit_reason,
    position_open_ms,
)
from tradeengine.metrics import strategy_position_external_close_total

logger = logging.getLogger(__name__)

RowReconcileMode = Literal["off", "dry_run", "close"]
CLOSE_REASON = "reconciled_to_exchange"
_ENTRY_FILL_LEAD_MS = 60_000
_EPS = 1e-9

open_row_excess_quantity = Gauge(
    "tradeengine_open_row_excess_quantity",
    "Open position-row quantity above the exchange quantity, per (symbol, side) (#739)",
    ["symbol", "side"],
)
open_rows_reconciled_total = Counter(
    "tradeengine_open_rows_reconciled_total",
    "Open position rows closed or reduced to match the exchange quantity (#739)",
    ["symbol", "side", "action"],
)
open_rows_reconcile_rejected_total = Counter(
    "tradeengine_open_rows_reconcile_rejected_total",
    "Open position-row corrections rejected by a configured guardrail (#769)",
    ["symbol", "side", "reason"],
)
unattributed_exchange_close_total = Counter(
    "tradeengine_unattributed_exchange_close_total",
    "Exchange position decreases observed without a provable actor",
    ["symbol", "side"],
)


def normalise_side(value: Any) -> str:
    """LONG or SHORT (BUY / SELL rows are the same sides)."""
    side = str(value or "").strip().upper()
    return {"BUY": "LONG", "SELL": "SHORT"}.get(side, side)


def _valid_exchange_closure(closure: dict[str, Any]) -> tuple[Decimal, Decimal] | None:
    """(exit_price, realized_pnl) of a trusted exchange_fills closure, else None (#927).

    Trusted means: pnl_source is exchange_fills, the exit price and quantity are finite and
    positive, and the realized P&L is finite. Anything else keeps the row's P&L unknown.
    """
    if closure.get("pnl_source") != PNL_SOURCE_EXCHANGE_FILLS:
        return None
    try:
        price = Decimal(str(closure["exit_price"]))
        qty = Decimal(str(closure["exit_quantity"]))
        pnl = Decimal(str(closure["realized_pnl"]))
    except (KeyError, InvalidOperation, ValueError):
        return None
    if not (price.is_finite() and qty.is_finite() and pnl.is_finite()):
        return None
    if price <= 0 or qty <= 0:
        return None
    return price, pnl


@dataclass
class RowAction:
    position_id: str
    action: Literal["close", "reduce"]
    quantity: float  # the quantity taken off the row
    row_quantity: float  # the row's open quantity before


@dataclass
class RowPlan:
    symbol: str
    side: str
    exchange_quantity: float
    ledger_quantity: float  # open rows older than the grace period
    excess: float
    actions: list[RowAction] = field(default_factory=list)
    note: str | None = None

    def as_dict(self) -> dict[str, Any]:
        return {
            "symbol": self.symbol,
            "side": self.side,
            "exchange_quantity": self.exchange_quantity,
            "ledger_quantity": self.ledger_quantity,
            "excess": self.excess,
            "note": self.note,
            "actions": [a.__dict__ for a in self.actions],
        }


def plan_rows(
    symbol: str,
    side: str,
    rows: list[dict[str, Any]],
    exchange_quantity: float,
) -> RowPlan:
    """Allocate the excess of the open rows over the exchange quantity, oldest row first.

    ``rows`` carry ``position_id``, ``quantity`` and ``entry_time`` (an ISO string or a datetime). Rows are
    taken in entry order; a row with an unknown entry time goes last. When the exchange holds more than the
    rows, nothing is planned (the note says so): the ledger is missing quantity, which closing rows cannot fix.
    """

    def key(row: dict[str, Any]) -> tuple[int, str]:
        entry = row.get("entry_time")
        text = entry.isoformat() if isinstance(entry, datetime) else str(entry or "")
        return (0 if text else 1, text)

    ordered = sorted(rows, key=key)
    ledger = sum(float(r.get("quantity") or 0.0) for r in ordered)
    excess = ledger - exchange_quantity
    plan = RowPlan(
        symbol=symbol,
        side=side,
        exchange_quantity=exchange_quantity,
        ledger_quantity=ledger,
        excess=max(excess, 0.0),
    )
    if excess <= _EPS:
        if excess < -_EPS:
            plan.note = "exchange_exceeds_ledger"
        return plan
    left = excess
    for row in ordered:
        if left <= _EPS:
            break
        quantity = float(row.get("quantity") or 0.0)
        if quantity <= _EPS:
            continue
        take = min(quantity, left)
        plan.actions.append(
            RowAction(
                position_id=str(row.get("position_id")),
                action="close" if take >= quantity - _EPS else "reduce",
                quantity=take,
                row_quantity=quantity,
            )
        )
        left -= take
    return plan


_ALGO_JOIN_WINDOW_MS = 60_000
_RIVAL_ORDER_MS = 3_600_000


def _unresolved_algo_leg_gap_ms(
    record: dict[str, Any], trades: list[dict[str, Any]], last_fill: dict[str, Any]
) -> int | None:
    """te#955: a protective leg closed the row but its fill order id was never resolved.

    Returns the ms between the flattening fill and the row's exit, or None when it must not join.

    The row then carries the conditional (algo) id as ``exit_order_id`` and no price. It joins the
    group only if that id is no order of any fill, and it closed 0 to 60 s after the flattening
    fill. shortcut: a time window, not an id link; replace by storing the resolved order id.
    """
    if not record.get("pnl_unknown") or record.get("close_reason") not in (
        "stop_loss",
        "take_profit",
    ):
        return None
    if str(record.get("exit_order_id")) in {str(t.get("orderId")) for t in trades}:
        return None
    fill_ms = position_open_ms({"entry_time": last_fill.get("time")}) or 0
    exit_ms = position_open_ms({"entry_time": record.get("exit_time")}) or 0
    gap_ms = exit_ms - fill_ms
    return gap_ms if fill_ms and 0 <= gap_ms <= _ALGO_JOIN_WINDOW_MS else None


def _entry_fill_price(
    record: dict[str, Any],
    side: str,
    quantity: Decimal,
    trades: list[dict[str, Any]],
) -> Decimal | None:
    """The average price of the row's own entry order, or None unless its fills add up to the row's quantity.

    The recorded entry price can be the order's reported price, 20 to 31 bps off the fills (#831). A row that
    was opened since the last start has no ``entry_quantity``; ``quantity``, what the stop closed, is then it.
    """
    order_id = record.get("entry_order_id")
    if not order_id:  # it must not match a trade that has no order id either
        return None
    fills = [
        t
        for t in trades
        if str(t.get("orderId")) == str(order_id)
        and str(t.get("side", "")).upper() == ("BUY" if side == "LONG" else "SELL")
    ]
    try:
        filled = sum((Decimal(str(t["qty"])) for t in fills), Decimal("0"))
        value = sum(
            (Decimal(str(t["qty"])) * Decimal(str(t["price"])) for t in fills),
            Decimal("0"),
        )
        whole = filled > 0 and filled == Decimal(
            str(record.get("entry_quantity") or quantity)
        )
    except (InvalidOperation, KeyError):
        return None
    return value / filled if whole and value.is_finite() else None


def late_stop_closure(
    record: dict[str, Any],
    quantity: Decimal,
    trades: list[dict[str, Any]],
    others: list[dict[str, Any]],
) -> dict[str, Any]:
    """The closure of a row a stop closed with an unknown P&L, or ``{"reason": why not}`` (#1032).

    Proven means: one order only can be the closing one (the row's own order id, else the only closing order
    of the last hour that no row booked, inside the #955 window), no other row can claim it, and it filled
    exactly the quantity this row closed.
    """
    side = normalise_side(record.get("position_side"))
    others = [
        r
        for r in others
        if r is not record
        and r.get("symbol") == record.get("symbol")
        and normalise_side(r.get("position_side")) == side
    ]
    entry_fills_price = _entry_fill_price(record, side, quantity, trades)
    # ``trades`` starts before the entry, for that price only: an exit from then closed an earlier position.
    opened = position_open_ms(record) or 0
    trades = [
        t
        for t in trades
        if (position_open_ms({"entry_time": t.get("time")}) or 0) >= opened
    ]
    position = {**record, "side": side, "entry_quantity": quantity, "exit_quantity": 0}
    orders: dict[str, list[dict[str, Any]]] = {}
    for fill in closing_fill_candidates(position, trades):
        orders.setdefault(str(fill.get("orderId")), []).append(fill)
    booked = {str(r.get("exit_order_id")) for r in others}
    own = str(record.get("exit_order_id"))
    exit_ms = position_open_ms({"entry_time": record.get("exit_time")}) or 0
    # An hour, not the window: the engine can close a row late, and an older order is then its own. Rows that
    # booked an order stay in memory for that hour (#951). An order up to a minute after the exit counts too:
    # the exit is the engine's clock, which can be behind the exchange's.
    matches = (
        [own]
        if own in orders
        else [
            order
            for order, fills in orders.items()
            if order not in booked
            and -_ALGO_JOIN_WINDOW_MS
            <= exit_ms - (position_open_ms({"entry_time": fills[-1].get("time")}) or 0)
            <= _RIVAL_ORDER_MS
        ]
    )
    if len(matches) != 1:
        return {"reason": f"{len(matches)}_orders_could_be_the_closing_one"}
    order, fills = matches[0], orders[matches[0]]
    if order != own and _unresolved_algo_leg_gap_ms(record, trades, fills[-1]) is None:
        return {"reason": "closing_order_outside_the_window"}
    if order in booked or any(
        _unresolved_algo_leg_gap_ms(r, trades, fills[-1]) is not None for r in others
    ):
        return {"reason": "order_fits_several_rows"}
    # A missing profit must not count as 0.
    if any(f.get("realizedPnl") in (None, "") for f in fills):
        return {"reason": "fill_without_profit"}
    closure = attribute_closing_fills(position, fills, [])
    valid = _valid_exchange_closure(closure)
    if valid is None:
        return {"reason": closure.get("reason") or "fill_unreadable"}
    price, profit = valid
    try:
        entry = Decimal(str(record.get("entry_price", record.get("avg_price"))))
    except InvalidOperation:
        entry = Decimal("0")
    if not entry.is_finite() or entry <= 0:
        return {"reason": "entry_price_unknown"}
    entry = entry_fills_price or entry
    own_profit = (price - entry) * quantity * (1 if side == "LONG" else -1)
    shared = any(
        (position_open_ms(r) or 0) < exit_ms
        and (
            str(r.get("status", "open")).lower() != "closed"
            or (position_open_ms({"entry_time": r.get("exit_time")}) or 0)
            > (position_open_ms(record) or 0)
        )
        for r in others
    )
    # The exchange's profit uses the average entry of every row on the side, and a closed row can have left
    # memory. So it is only a check, and none when other rows are known to share the side.
    if not shared and abs(own_profit - profit) > max(
        SHARED_PNL_TOLERANCE_ABS, entry * quantity * SHARED_PNL_TOLERANCE_NOTIONAL
    ):
        return {"reason": "profit_disagrees_with_entry"}
    # This row's own entry against the fill's price.
    closure["realized_pnl"] = own_profit
    if fills_fee_problem(fills, quantity) is not None:
        closure["commission_by_asset"] = {}
    return closure


class OpenRowReconciler:
    """Plans (and in ``close`` mode applies) the row allocation for every (symbol, side) on each pass."""

    def __init__(
        self,
        position_manager: Any,
        mode: str = "dry_run",
        grace_seconds: float = 300.0,
        confirm_passes: int = 2,
        max_excess_quantity: float = 0.0,
        max_excess_ratio: float = 0.0,
        clock: Any = time.time,
        fills_fetcher: FillsFetcher | None = None,
    ) -> None:
        self._pm = position_manager
        self._fills_fetcher = fills_fetcher
        self.mode: RowReconcileMode = self._coerce(mode)
        self._grace = float(grace_seconds)
        self._confirm = max(int(confirm_passes), 1)
        self._max_excess_quantity = max(float(max_excess_quantity), 0.0)
        self._max_excess_ratio = min(max(float(max_excess_ratio), 0.0), 1.0)
        self._clock = clock
        self._seen: dict[tuple[str, str], tuple[float, int]] = {}
        self.last_plans: list[dict[str, Any]] = []
        self._named_unpriced: set[str] = set()

    @staticmethod
    def _coerce(mode: str) -> RowReconcileMode:
        normalized = (mode or "dry_run").strip().lower()
        if normalized not in ("off", "dry_run", "close"):
            logger.warning("OpenRowReconciler: unknown mode %r; using dry_run", mode)
            return "dry_run"
        return normalized  # type: ignore[return-value]

    def _open_rows(self) -> dict[tuple[str, str], list[dict[str, Any]]]:
        grouped: dict[tuple[str, str], list[dict[str, Any]]] = {}
        now = self._clock()
        for record in list(getattr(self._pm, "position_records", {}).values()):
            if str(record.get("status", "open")).lower() not in (
                "open",
                "partially_closed",
            ):
                continue
            if float(record.get("quantity") or 0.0) <= _EPS or not record.get(
                "position_id"
            ):
                continue
            entry = record.get("entry_time")
            if isinstance(entry, str):
                try:
                    entry = datetime.fromisoformat(entry.replace("Z", "+00:00"))
                except ValueError:
                    entry = None
            if isinstance(entry, datetime):
                stamp = (
                    entry if entry.tzinfo else entry.replace(tzinfo=UTC)
                ).timestamp()
                if now - stamp < self._grace:
                    continue  # too young: the exchange may not show its fill yet
            key = (
                str(record.get("symbol")),
                normalise_side(record.get("position_side")),
            )
            grouped.setdefault(key, []).append(record)
        return grouped

    async def reconcile(
        self, binance_positions: dict[tuple[str, str], dict[str, Any]]
    ) -> list[dict[str, Any]]:
        """One pass against the exchange positions of ``reconcile_once``; returns the plans with an excess."""
        if self.mode == "off":
            self._pm.last_reconcile_ok_at = datetime.now(UTC)
            return []
        results: list[dict[str, Any]] = []
        grouped = self._open_rows()
        for (symbol, side), rows in sorted(grouped.items()):
            exchange = binance_positions.get((symbol, side))
            quantity = abs(float((exchange or {}).get("positionAmt", 0.0)))
            plan = plan_rows(symbol, side, rows, quantity)
            open_row_excess_quantity.labels(symbol=symbol, side=side).set(plan.excess)
            if not plan.actions:
                self._seen.pop((symbol, side), None)
                continue
            previous = self._seen.get((symbol, side))
            passes = (
                previous[1] + 1
                if previous is not None and abs(previous[0] - plan.excess) <= 1e-6
                else 1
            )
            self._seen[(symbol, side)] = (plan.excess, passes)
            record = {
                **plan.as_dict(),
                "passes": passes,
                "mode": self.mode,
                "applied": False,
            }
            rejection = self._rejection_reason(plan)
            if rejection is not None:
                record["rejected"] = True
                record["rejection_reason"] = rejection
                open_rows_reconcile_rejected_total.labels(
                    symbol=symbol, side=side, reason=rejection
                ).inc()
            else:
                record["rejected"] = False
            logger.warning(
                "OPEN_ROWS_EXCESS %s/%s: ledger %.8f vs exchange %.8f, %d row(s) to take off (%s, pass %d/%d)",
                symbol,
                side,
                plan.ledger_quantity,
                plan.exchange_quantity,
                len(plan.actions),
                self.mode,
                passes,
                self._confirm,
            )
            if self.mode == "close" and rejection is None and passes >= self._confirm:
                record["applied"] = await self._apply(
                    plan, exchange or {}, actor="reconciler"
                )
                if record["applied"]:
                    self._seen.pop((symbol, side), None)
            results.append(record)
        self.last_plans = results
        if self.mode == "close":
            try:
                await self._price_unknown_stops()
            except Exception:
                logger.exception("OpenRowReconciler: late stop P&L pass failed")
        # A completed pass has seen every closed record that exists now (#951 follow-up).
        self._pm.last_reconcile_ok_at = datetime.now(UTC)
        return results

    def _rejection_reason(self, plan: RowPlan) -> str | None:
        if (
            self._max_excess_quantity > 0
            and plan.excess > self._max_excess_quantity + _EPS
        ):
            return "max_excess_quantity"
        if (
            self._max_excess_ratio > 0
            and plan.ledger_quantity > _EPS
            and plan.excess / plan.ledger_quantity > self._max_excess_ratio + _EPS
        ):
            return "max_excess_ratio"
        return None

    async def _apply(
        self,
        plan: RowPlan,
        exchange: dict[str, Any],
        actor: str = "reconciler",
    ) -> bool:
        stamp = int(self._clock())
        mark_price = exchange.get("markPrice") or exchange.get("mark_price")
        try:
            mark_price = float(mark_price) if mark_price is not None else None
        except (TypeError, ValueError):
            mark_price = None
        closures = await self._closures(plan) if actor == "reconciler" else {}
        # #946: a younger open row of a flat side that the group split proves is closed with the rest.
        extras = [
            a
            for a in (self._flat_side_extras(plan) if actor == "reconciler" else [])
            if _valid_exchange_closure(closures.get(a.position_id) or {}) is not None
        ]
        ok = True
        for action in [*plan.actions, *extras]:
            exit_price = mark_price
            exit_order_id = (
                f"reconcile-{plan.symbol}-{plan.side}-{action.position_id}-{stamp}"
            )
            trade_id: str | None = None
            commission: float | None = None
            fee_asset: str | None = None
            pnl_unknown = True
            realized_pnl: Decimal | None = None
            leg_reason: str | None = None
            closure = closures.get(action.position_id)
            if closure is not None:
                if closure.get("pnl_source") != PNL_SOURCE_EXCHANGE_FILLS:
                    # #946: name the group and both quantities so a repair can find the rows.
                    logger.warning(
                        "EXTERNAL_CLOSE_REFUSED %s/%s row=%s reason=%s group=%s "
                        "remaining_quantity=%s closing_quantity=%s",
                        plan.symbol,
                        plan.side,
                        action.position_id,
                        closure.get("reason"),
                        closure.get("sharing_positions"),
                        closure.get("remaining_quantity"),
                        closure.get("closing_quantity"),
                    )
                strategy_position_external_close_total.labels(
                    ledger="positions",
                    pnl_source=str(closure.get("pnl_source")),
                    reason=str(closure.get("reason") or "-"),
                ).inc()
                valid = _valid_exchange_closure(closure)
                if valid is not None:
                    leg_reason = leg_exit_reason(plan.symbol, closure)
                    exit_price = float(valid[0])
                    realized_pnl = valid[1]
                    order_ids = closure.get("exit_order_ids") or []
                    if order_ids:
                        exit_order_id = str(order_ids[-1])
                    trade_id = ",".join(
                        str(fill.get("trade_id")) for fill in closure.get("fills", [])
                    )
                    if closure.get("reason") in ("pro_rata_shared", "dust_residual"):
                        # Every member shares the exit order and carries no fills, so give
                        # each its own fill key, or record_position_close drops all but the
                        # first as a duplicate (review of #864).
                        trade_id = f"pro_rata:{action.position_id}:{','.join(map(str, order_ids))}"
                    by_asset = closure.get("commission_by_asset") or {}
                    # Only a quote-asset (USDT) commission is netted. A BNB-paid or
                    # mixed-asset fee is not converted: commission stays None, so the
                    # row is booked fee_status="unknown" and counted, never netted
                    # as if it were USDT.
                    if set(by_asset) == {"USDT"}:
                        fee_asset = "USDT"
                        commission = float(by_asset["USDT"])
                    elif by_asset:
                        fee_asset = ",".join(sorted(by_asset))
                    # Cleared only for a valid exchange closure (#927); the exchange's own
                    # realizedPnl is booked, never a price recomputation.
                    pnl_unknown = False
            try:
                if actor == "reconciler" and leg_reason is None:
                    unattributed_exchange_close_total.labels(
                        symbol=plan.symbol, side=plan.side
                    ).inc()
                    logger.warning(
                        "UNATTRIBUTED_EXCHANGE_CLOSE %s/%s qty=%s price=%s row=%s "
                        "pnl_source=%s reason=%s",
                        plan.symbol,
                        plan.side,
                        action.quantity,
                        exit_price,
                        action.position_id,
                        (closure or {}).get("pnl_source", "-"),
                        (closure or {}).get("reason", "-"),
                    )
                result = await self._pm.record_position_close(
                    position_id=action.position_id,
                    exit_price=exit_price,
                    exit_qty=action.quantity,
                    exit_order_id=exit_order_id,
                    exit_time=(closure or {}).get("exit_time") or datetime.now(UTC),
                    close_reason=leg_reason or CLOSE_REASON,
                    commission=commission,
                    pnl_unknown=pnl_unknown,
                    trade_id=trade_id,
                    fee_asset=fee_asset,
                    close_actor="protective_leg" if leg_reason else actor,
                    realized_pnl=realized_pnl,
                    closure_reason=(closure or {}).get("reason"),
                    candidate_fills=(closure or {}).get("candidate_fills"),
                )
                if result is None:
                    ok = False
                    logger.error(
                        "OpenRowReconciler: close returned no mutation for row %s",
                        action.position_id,
                    )
                    continue
                if actor == "reconciler" and leg_reason is None:
                    publish = getattr(
                        self._pm, "publish_unattributed_exchange_close", None
                    )
                    if publish is not None:
                        published = publish(
                            position_id=action.position_id,
                            symbol=plan.symbol,
                            side=plan.side,
                            quantity=action.quantity,
                            exit_price=exit_price,
                            exit_order_id=result.get("exit_order_id") or exit_order_id,
                            exit_time=datetime.now(UTC),
                            closure_reason=(closure or {}).get("reason"),
                            candidate_fills=(closure or {}).get("candidate_fills"),
                        )
                        if inspect.isawaitable(published):
                            await published
                open_rows_reconciled_total.labels(
                    symbol=plan.symbol, side=plan.side, action=action.action
                ).inc()
            except Exception:
                ok = False
                logger.exception(
                    "OpenRowReconciler: could not %s row %s",
                    action.action,
                    action.position_id,
                )
        await self._book_missing_fee_shares(closures)
        return ok

    async def _price_unknown_stops(self) -> None:
        """#1032: give rows a stop closed with an unknown P&L their value, once the fills prove it."""
        unpriced = getattr(self._pm, "unpriced_stops", None)
        if not isinstance(unpriced, dict):
            return
        records = self._pm.position_records
        self._named_unpriced &= set(unpriced)
        for pid, (quantity, _) in list(unpriced.items()):
            record = records.get(pid)
            if record is None:  # aged out of memory (#951)
                unpriced.pop(pid, None)
                continue
            exit_ms = position_open_ms({"entry_time": record.get("exit_time")}) or 0
            if self._clock() * 1000 - exit_ms < _ALGO_JOIN_WINDOW_MS:
                continue  # its own fill, or the close of the row next to it, may not be there yet
            start = position_open_ms(record)
            if start is None or self._fills_fetcher is None:
                closure = {"reason": "entry_time_or_fills_unavailable"}
            else:
                try:
                    # The entry time is the engine's clock after the entry filled, so its fills are older.
                    trades = await self._fills_fetcher(
                        str(record.get("symbol")), start - _ALGO_JOIN_WINDOW_MS
                    )
                    closure = late_stop_closure(
                        record, quantity, trades, list(records.values())
                    )
                except Exception as exc:
                    closure = {"reason": f"fills_unreadable: {exc}"}
            if await self._book_late_stop(pid, closure) or pid in self._named_unpriced:
                continue
            self._named_unpriced.add(pid)
            logger.warning(
                "UNKNOWN_STOP_PNL %s/%s row=%s exit_order_id=%s quantity=%s stays unknown: %s",
                record.get("symbol"),
                record.get("position_side"),
                pid,
                record.get("exit_order_id"),
                quantity,
                closure.get("reason"),
            )
        await self._pm.send_late_corrections()

    async def _book_late_stop(self, pid: str, closure: dict[str, Any]) -> bool:
        """Book ``closure`` on a row that waits for its stop P&L; False when it cannot be (#1032)."""
        valid = _valid_exchange_closure(closure)
        if valid is None or pid not in getattr(self._pm, "unpriced_stops", {}):
            return False
        by_asset = closure.get("commission_by_asset") or {}
        booked: bool = await self._pm.record_late_stop_pnl(
            position_id=pid,
            exit_price=valid[0],
            exit_quantity=Decimal(str(closure["exit_quantity"])),
            realized_pnl=valid[1],
            exit_order_id=str(closure["exit_order_ids"][-1]),
            commission=float(by_asset["USDT"]) if set(by_asset) == {"USDT"} else None,
        )
        return booked

    async def _book_missing_fee_shares(
        self, closures: dict[str, dict[str, Any]]
    ) -> None:
        """#946: a row another path closed keeps its gross; only its USDT exit fee share is added.

        #1032: a stop row with an unknown P&L gets its share of the profit too.
        """
        book = getattr(self._pm, "record_close_fee_share", None)
        if book is None:
            return
        for pid, closure in closures.items():
            if not closure.get("already_closed"):
                continue
            if _valid_exchange_closure(closure) is None:
                continue
            by_asset = closure.get("commission_by_asset") or {}
            order_ids = closure.get("exit_order_ids") or []
            try:
                if await self._book_late_stop(pid, closure):
                    continue
                if set(by_asset) != {"USDT"}:
                    continue
                await book(
                    position_id=pid,
                    commission=float(by_asset["USDT"]),
                    fee_asset="USDT",
                    exit_order_id=str(order_ids[-1]) if order_ids else "",
                    exit_time=closure.get("exit_time"),
                )
            except Exception:
                logger.exception(
                    "OpenRowReconciler: could not book fee share for %s", pid
                )

    @staticmethod
    def _flat_and_closed_in_full(plan: RowPlan) -> bool:
        return plan.exchange_quantity == 0 and all(
            action.action == "close" for action in plan.actions
        )

    def _flat_side_extras(self, plan: RowPlan) -> list[RowAction]:
        """Open same-side rows the plan skipped, when the exchange side is flat (#946).

        They stay open unless the group split proves their share (see ``_apply``).
        """
        if not self._flat_and_closed_in_full(plan):
            return []
        planned = {a.position_id for a in plan.actions}
        records = getattr(self._pm, "position_records", {}) or {}
        extras: list[RowAction] = []
        for pid, record in list(records.items()):
            quantity = float(record.get("quantity") or 0.0)
            if (
                str(pid) in planned
                or str(record.get("position_id", pid)) in planned
                or str(record.get("status", "open")).lower()
                not in ("open", "partially_closed")
                or record.get("symbol") != plan.symbol
                or normalise_side(record.get("position_side")) != plan.side
                or quantity <= _EPS
            ):
                continue
            extras.append(
                RowAction(
                    str(record.get("position_id", pid)), "close", quantity, quantity
                )
            )
        return extras

    async def _closures(self, plan: RowPlan) -> dict[str, dict[str, Any]]:
        """#831: the closing-fills closure for every row this plan takes off.

        Each row is matched on its own (entry time, the quantity taken off). Another open row
        on the same (symbol, side) shares the fills, so attribution is refused, unless the
        exchange is flat on that side and the plan closes every row there in full: then the
        fills are split pro rata under te#862's guards (concurrency, exact quantity, the
        exchange's own realizedPnl), petrosa-tradeengine#863.
        """
        records = getattr(self._pm, "position_records", {}) or {}
        same_side = [
            {
                "strategy_position_id": str(record.get("position_id")),
                "symbol": record.get("symbol"),
                "side": normalise_side(record.get("position_side")),
            }
            for record in list(records.values())
            if str(record.get("status", "open")).lower() in ("open", "partially_closed")
            and record.get("symbol") == plan.symbol
            and normalise_side(record.get("position_side")) == plan.side
            # #863: dust the planner already ignores (_open_rows) must not block the group.
            and float(record.get("quantity") or 0.0) > _EPS
        ]
        cache: dict[str, tuple[int, list[dict[str, Any]] | str]] = {}
        closures: dict[str, dict[str, Any]] = {}
        rows: list[dict[str, Any]] = []
        extras = self._flat_side_extras(plan)
        for action in [*plan.actions, *extras]:
            record = records.get(action.position_id) or {}
            raw_original = record.get("entry_quantity")
            if (
                raw_original is None
                and str(record.get("status", "open")).lower() == "open"
                and not record.get("exit_order_id")
                and not record.get("exit_time")
            ):
                # #863: a never-reduced row (no exit recorded) has its open quantity as entry
                # quantity, so the exit quantity is 0 and the #927 entry-fill repair can run.
                # A partly closed row stays "open" with the remainder, so it is left None.
                raw_original = record.get("quantity")
            try:
                original_quantity = (
                    float(raw_original) if raw_original is not None else None
                )
            except (TypeError, ValueError):
                original_quantity = None
            rows.append(
                {
                    "strategy_position_id": action.position_id,
                    "symbol": plan.symbol,
                    "side": plan.side,
                    "entry_time": record.get("entry_time"),
                    "entry_quantity": original_quantity
                    if original_quantity is not None
                    else action.quantity,
                    # What an earlier partial close already took off; None when the row's
                    # original quantity is unknown, so nothing can be proven from entry fills.
                    "exit_quantity": round(
                        max(original_quantity - action.quantity, 0), 12
                    )
                    if original_quantity is not None
                    else None,
                    # The same lookup record_position_close books from (key presence), so
                    # the price the split is checked on is the price it is booked from.
                    "entry_price": record.get("entry_price", record.get("avg_price")),
                    "entry_order_id": record.get("entry_order_id")
                    or record.get("order_id"),
                }
            )
        # Only a fully flat side closed in full is a shared close the fills can be split for.
        # #946: open rows of the side that the planner skipped (younger than the grace period) are
        # part of the group too: the stop that flattened the side closed them as well.
        closing_group = rows if self._flat_and_closed_in_full(plan) else None
        already_closed: set[str] = set()
        if closing_group is not None:
            already_closed = await self._join_closed_members(plan, rows, cache)
            # #1028: they share the fills too. Without them one row left open is compared with the whole fill.
            same_side += [
                r for r in rows if r["strategy_position_id"] in already_closed
            ]
        for row in rows:
            closure = await fetch_closure(
                self._fills_fetcher, row, same_side, cache, closing_group=closing_group
            )
            spid = str(row["strategy_position_id"])
            closures[spid] = (
                {**closure, "already_closed": True}
                if spid in already_closed
                else closure
            )
        return closures

    async def _join_closed_members(
        self,
        plan: RowPlan,
        rows: list[dict[str, Any]],
        cache: dict[str, tuple[int, list[dict[str, Any]] | str]],
    ) -> set[str]:
        """Add to ``rows`` the same-side rows another path closed by the flattening order (#946).

        A stop that flattens a side can close one row by its own path (stop_loss) before this
        pass; the group then no longer equals the fill and the split is refused. A closed row
        joins only when its exit order is the order whose fill flattened the side (the last
        closing fill since the earliest open member's entry) and it exited at or after that
        entry; it is never booked again,
        only given its missing exit fee share (``_apply``). Its quantity comes from its record or
        its own entry fills (#927 repair: exit quantity 0). shortcut: only closed rows still in
        memory join; a row pruned or lost to a restart keeps the group refused for the repair.
        """
        records = getattr(self._pm, "position_records", {}) or {}
        member_ids = {str(r["strategy_position_id"]) for r in rows}
        closed = [
            record
            for record in list(records.values())
            if str(record.get("status", "")).lower() == "closed"
            and record.get("symbol") == plan.symbol
            and normalise_side(record.get("position_side")) == plan.side
            and str(record.get("position_id")) not in member_ids
            and record.get("exit_order_id")
            and not str(record.get("exit_order_id")).startswith("reconcile-")
        ]
        if not closed or self._fills_fetcher is None:
            return set()
        # The window and the flattening order come from the OPEN members only (review of
        # #947): a row an older order closed stays in memory and must never join.
        open_starts = [o for o in (position_open_ms(m) for m in rows) if o is not None]
        if not open_starts:
            return set()
        open_start = min(open_starts)
        closed = [
            record
            for record in closed
            # Strict: a row that exited in the same millisecond as the entry cannot be proven
            # to have closed after it (review of #947).
            if (position_open_ms({"entry_time": record.get("exit_time")}) or 0)
            > open_start
        ]
        if not closed:
            return set()
        # Read from the closed rows' entries too, so their own entry fills are in the read.
        # te#955: a row's entry_time is booked after its entry fill (0.5 to 1.5 s on live rows), so a
        # read that starts at the entry time misses the fill that proves a joined row's quantity.
        # shortcut: fixed margin, not the entry fill's own time; widen if a live lag exceeds it.
        start = (
            min(
                [
                    open_start,
                    *(o for o in map(position_open_ms, closed) if o is not None),
                ]
            )
            - _ENTRY_FILL_LEAD_MS
        )
        try:
            trades = await self._fills_fetcher(plan.symbol, start)
        except Exception as exc:
            logger.warning(
                "OpenRowReconciler: fills read failed for %s: %s", plan.symbol, exc
            )
            return set()
        if not isinstance(trades, list):
            return set()
        # One read covers every member: fetch_closure reuses it for later starts.
        cache[plan.symbol] = (start, trades)
        earliest = {"symbol": plan.symbol, "side": plan.side, "entry_time": open_start}
        candidates = closing_fill_candidates(earliest, trades)
        if not candidates:
            return set()
        # The order that flattened the side: the one with the last closing fill. Candidates are
        # sorted by (time, trade id), so a same-millisecond tie goes to the higher trade id.
        last = candidates[-1]
        flattening_order = str(last.get("orderId"))
        joined: set[str] = set()
        for record in closed:
            pid = str(record.get("position_id"))
            if str(record.get("exit_order_id")) != flattening_order:
                gap_ms = _unresolved_algo_leg_gap_ms(record, trades, last)
                if gap_ms is None:
                    continue
                logger.warning(
                    "OpenRowReconciler: %s %s row %s joined by the algo-id window: "
                    "exit_order_id=%s flattening_order=%s gap_ms=%d",
                    plan.symbol,
                    plan.side,
                    pid,
                    record.get("exit_order_id"),
                    flattening_order,
                    gap_ms,
                )
            raw = record.get("entry_quantity", record.get("original_quantity"))
            try:
                entry_quantity = float(raw) if raw is not None else 0.0
            except (TypeError, ValueError):
                entry_quantity = 0.0
            rows.append(
                {
                    "strategy_position_id": pid,
                    "symbol": plan.symbol,
                    "side": plan.side,
                    "entry_time": record.get("entry_time"),
                    "entry_quantity": entry_quantity,
                    "exit_quantity": 0,
                    "already_booked": True,
                    "entry_price": record.get("entry_price", record.get("avg_price")),
                    "entry_order_id": record.get("entry_order_id")
                    or record.get("order_id"),
                }
            )
            joined.add(pid)
        return joined
