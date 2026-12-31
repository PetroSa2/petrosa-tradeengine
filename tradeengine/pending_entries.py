"""Durable pending entries: a fill after a restart still gets its protective legs (tradeengine#915).

Lifecycle of one record in data-manager, keyed by the entry's client order id:

    submitting -> pending -> placing -> done
         \\          \\-> dropped (cancelled or expired with nothing executed)
          \\-> dropped (exchange confirms it never accepted the order)

* ``submitting``: written BEFORE the entry is sent. If data-manager is down the entry is not sent.
* ``pending``: the exchange accepted the entry (``entry_order_id`` stored); the legs are still owed.
* ``placing``: one process holds a lease (``claimed_by``, ``claim_expires_at``) and is placing the legs. The move
  pending -> placing is a compare-and-set, and a stale ``placing`` row is re-claimed with a version guard, so two
  dispatchers cannot both place a pair. The legs also carry stable client ids, which the exchange refuses to open twice.
* ``done`` / ``dropped``: terminal. data-manager expires them after 7 days.
"""

import hashlib
import logging
import os
import time
import uuid
from collections import Counter
from decimal import Decimal, InvalidOperation
from typing import Any

from shared import pending_entry_client as pec
from shared.pending_entry_client import PendingEntryConflict

logger = logging.getLogger(__name__)

LEASE_SECONDS = float(os.getenv("PENDING_ENTRY_LEASE_SECONDS", "180"))
# An accepted order can take a moment to be visible by client id. Only after this long, and only on a definite
# "unknown order" answer, is a submitting row dropped.
SUBMIT_GRACE_SECONDS = float(os.getenv("PENDING_ENTRY_SUBMIT_GRACE_SECONDS", "300"))
ENTRY_TIMEOUT_SECONDS = float(os.getenv("PENDING_ENTRY_TIMEOUT_SECONDS", "86400"))
REFRESH_SECONDS = float(os.getenv("PENDING_ENTRY_REFRESH_SECONDS", "30"))
# A record this process is still handling inline (market entry, legs placed right after the fill) is left alone.
INLINE_GRACE_SECONDS = 120.0
MAX_LEG_ATTEMPTS = 3
# How often an unprotected entry is alerted again (log at error level plus a counter).
ALERT_SECONDS = float(os.getenv("PENDING_ENTRY_ALERT_SECONDS", "60"))
CANCELLED_STATUSES = {
    "CANCELED",
    "CANCELLED",
    "EXPIRED",
    "REJECTED",
    "EXPIRED_IN_MATCH",
}
FAILED_SUBMIT_STATUSES = {
    "rejected",
    "failed",
    "error",
    "exception",
    "deferred_oco_failed",
}


def new_instance_id() -> str:
    return f"{os.getenv('HOSTNAME', 'local')}-{uuid.uuid4().hex[:6]}"


def enabled() -> bool:
    return os.getenv("TE_PENDING_ENTRIES_ENABLED", "1") == "1"


def entry_needs_legs(order: Any) -> bool:
    """An opening entry that carries a stop or a target owes protective legs."""
    if getattr(order, "reduce_only", False) or getattr(order, "simulate", False):
        return False
    return any(
        getattr(order, name, None)
        for name in ("stop_loss", "take_profit", "stop_loss_pct", "take_profit_pct")
    )


def leg_client_id(entry_client_order_id: str, leg: str) -> str:
    """Collision-safe id of a leg: a hash of the whole entry id (never a truncation of it), at most 35 characters.

    ``sl`` and ``tp`` are the OCO legs; ``fsl`` and ``ftp`` the individual fallback legs.
    """
    digest = hashlib.sha256(entry_client_order_id.encode()).hexdigest()[:30]
    return f"p{digest}-{leg}"


def leg_client_ids(entry_client_order_id: str, kind: str) -> set[str]:
    """Every id a stop (``sl``) or target (``tp``) leg of this entry can carry."""
    return {
        leg_client_id(entry_client_order_id, kind),
        leg_client_id(entry_client_order_id, f"f{kind}"),
    }


def legs_required(order: Any) -> tuple[bool, bool]:
    return (
        bool(
            getattr(order, "stop_loss", None) or getattr(order, "stop_loss_pct", None)
        ),
        bool(
            getattr(order, "take_profit", None)
            or getattr(order, "take_profit_pct", None)
        ),
    )


def sanitize_keys(value: Any) -> Any:
    """data-manager refuses a payload whose keys hold '$' or '.' (Mongo operators and paths); an entry must never be
    refused for a metadata key, so those characters become '_' at every depth."""
    if isinstance(value, dict):
        return {
            str(k).replace("$", "_").replace(".", "_") or "_": sanitize_keys(v)
            for k, v in value.items()
        }
    if isinstance(value, list):
        return [sanitize_keys(v) for v in value]
    return value


def ensure_client_order_id(order: Any) -> str:
    if not order.client_order_id:
        order.client_order_id = f"te{uuid.uuid4().hex[:30]}"
    return str(order.client_order_id)


FILL_COOLDOWN_SECONDS = 60.0
_done_index: dict[tuple[str, str, str], set[str]] = {}
_done_index_at: float | None = None


def _key(order_id: Any, symbol: Any, side: Any) -> tuple[str, str, str]:
    return (str(order_id), str(symbol or "").upper(), str(side or "").upper())


async def _done_by_order(force: bool) -> dict[tuple[str, str, str], set[str]]:
    """Client order ids of done entries by (exchange order id, symbol, position side), read at most once a minute.

    Exchange order ids are unique per symbol only, so the symbol and side are part of the key. A failed read is
    cached as empty for the same minute, so a caller that re-sends never turns into a read storm.
    """
    global _done_index, _done_index_at
    now = time.monotonic()
    if (
        not force
        and _done_index_at is not None
        and now - _done_index_at < FILL_COOLDOWN_SECONDS
    ):
        return _done_index
    index: dict[tuple[str, str, str], set[str]] = {}
    try:
        done = await pec.pending_entry_store.list_status("done")
        for entry in done:
            data = entry.get("data") or {}
            order = data.get("order") or {}
            if data.get("entry_order_id") and entry.get("client_order_id"):
                index.setdefault(
                    _key(
                        data["entry_order_id"],
                        data.get("symbol"),
                        order.get("position_side"),
                    ),
                    set(),
                ).add(str(entry["client_order_id"]))
    except Exception as exc:
        logger.warning(
            "pending entries unreadable, client_order_id not filled: %s", exc
        )
    _done_index, _done_index_at = index, now
    return index


async def fill_client_order_ids(rows: list[dict[str, Any]], force: bool = False) -> int:
    """Set ``client_order_id`` on strategy rows that lack it, from the done pending entry of the same entry order.

    The entry's pending record is keyed by the client order id (the CIO position id). It names the exchange
    order, symbol and position side, and all three must equal the row's (#1010). A row with no match, or with
    two different candidates, is left alone: closing the wrong position is worse than closing none. The id is
    also written to the stored row, so it survives restarts and the 7 days data-manager keeps done records.
    Returns how many rows were set. Never raises. ``force`` skips the one-minute read cache.
    The pending entry holds no strategy id, so the strategy is not compared here (rows come per strategy).
    """
    missing = [
        r for r in rows if not r.get("client_order_id") and r.get("entry_order_id")
    ]
    if not missing:
        return 0
    index = await _done_by_order(force)
    filled = 0
    for row in missing:
        ids = index.get(
            _key(row["entry_order_id"], row.get("symbol"), row.get("side")), set()
        )
        if len(ids) != 1:
            continue
        row["client_order_id"] = next(iter(ids))
        filled += 1
        spid = row.get("strategy_position_id")
        if spid:
            await persist_row_id(str(spid), "client_order_id", row["client_order_id"])
    return filled


async def persist_row_id(strategy_position_id: str, field: str, value: str) -> None:
    """Write one filled id to the stored strategy row. Never raises: the row in memory keeps the id."""
    from shared.mysql_client import position_client

    try:
        result = await position_client.update_strategy_position(
            strategy_position_id, {field: value}
        )
        if not getattr(result, "ok", True):
            logger.warning(
                "%s not stored on %s: %s", field, strategy_position_id, result
            )
    except Exception as exc:
        logger.warning("%s not stored on %s: %s", field, strategy_position_id, exc)


def match_position_ids(
    rows: list[dict[str, Any]],
    positions: list[dict[str, Any]],
    all_rows: list[dict[str, Any]],
) -> list[dict[str, Any]]:
    """Set ``position_id`` on strategy rows that lack it, from the open positions row of the same entry order.

    The entry order id, symbol and side must all be equal (order ids are unique per symbol only). A row stays
    without an id, and is logged, when no positions row or several match, when another of ``all_rows`` has the
    same entry order, or when one already holds the id: closing the wrong row is worse than closing none
    (#1028). Returns the rows that were set. No I/O.
    """
    missing = [r for r in rows if not r.get("position_id")]
    if not missing:
        return []
    candidates: dict[tuple[str, str, str], set[str]] = {}
    for record in positions:
        if (
            record.get("position_id")
            and record.get("entry_order_id")
            and record.get("status", "open") != "closed"
        ):
            key = _key(
                record["entry_order_id"],
                record.get("symbol"),
                record.get("position_side"),
            )
            candidates.setdefault(key, set()).add(str(record["position_id"]))
    others = {str(r.get("strategy_position_id")): r for r in [*all_rows, *rows]}
    taken = {str(r["position_id"]) for r in others.values() if r.get("position_id")}
    sharing = Counter(
        _key(r.get("entry_order_id"), r.get("symbol"), r.get("side"))
        for r in others.values()
    )
    matched: list[dict[str, Any]] = []
    unmatched: list[str] = []
    for row in missing:
        key = _key(row.get("entry_order_id"), row.get("symbol"), row.get("side"))
        ids = candidates.get(key, set()) - taken if row.get("entry_order_id") else set()
        if len(candidates.get(key, set())) != 1 or not ids or sharing[key] > 1:
            unmatched.append(str(row.get("strategy_position_id")))
            continue
        row["position_id"] = next(iter(ids))
        matched.append(row)
    if unmatched:
        logger.warning(
            "strategy rows without a safe positions row match, position_id not set: %s",
            ", ".join(unmatched),
        )
    return matched


async def persist_entry_intent(oco_manager: Any, order: Any) -> bool:
    """Write the intent before the entry is sent. False means: do not send (data-manager unavailable)."""
    if not enabled() or not entry_needs_legs(order):
        return True
    cid = ensure_client_order_id(order)
    data = {
        "order": sanitize_keys(order.model_dump(mode="json")),
        "symbol": order.symbol,
        "registered_at": time.time(),
    }
    try:
        await pec.pending_entry_store.create(cid, "submitting", data)
    except Exception as exc:
        logger.error(
            "pending entry %s not persisted (%s): entry for %s is NOT submitted",
            cid,
            exc,
            order.symbol,
        )
        return False
    oco_manager.inline_registered[cid] = time.time()
    return True


def is_tracked(order: Any) -> bool:
    return enabled() and entry_needs_legs(order) and bool(order.client_order_id)


async def mark_entry_submitted(order: Any, result: dict[str, Any] | None) -> None:
    """After the submit: submitting -> pending with the exchange order id, or dropped if it was refused."""
    if not is_tracked(order):
        return
    cid = str(order.client_order_id)
    result = result or {}
    entry_id = str(result.get("order_id") or "")
    status = str(result.get("status") or "").lower()
    try:
        if entry_id:
            await pec.pending_entry_store.transition(
                cid, "submitting", "pending", {"entry_order_id": entry_id}
            )
        elif status in FAILED_SUBMIT_STATUSES:
            await pec.pending_entry_store.transition(
                cid, "submitting", "dropped", {"reason": f"submit_{status}"}
            )
        # else: no order id and no explicit refusal. Left as submitting; recovery asks the exchange by client id.
    except Exception as exc:
        logger.error(
            "pending entry %s: could not record the submit (%s). It stays submitting; recovery will "
            "look the order up by client id.",
            cid,
            exc,
        )


async def mark_legs_done(order: Any, fields: dict[str, Any] | None = None) -> None:
    """Inline path: the legs were placed right after the fill."""
    if not is_tracked(order):
        return
    await _best_effort(str(order.client_order_id), "pending", "done", fields)


async def mark_dropped(order: Any, reason: str) -> None:
    if not is_tracked(order):
        return
    await _best_effort(
        str(order.client_order_id), "pending", "dropped", {"reason": reason}
    )


async def read_position_qty(exchange: Any, order: Any, symbol: str) -> float | None:
    """|positionAmt| on the order's side from the exchange; None when it cannot be read (never read as zero)."""
    try:
        raw = await exchange.get_position_info()
    except Exception:
        return None
    side = _side_of(order)
    total = 0.0
    for pos in raw or []:
        if pos.get("symbol") != symbol:
            continue
        amt = _number(pos.get("positionAmt"))
        pos_side = str(pos.get("positionSide", "BOTH")).upper()
        if pos_side == "BOTH":
            pos_side = "LONG" if amt > 0 else "SHORT"
        if pos_side == side:
            total += abs(amt)
    return total


def strict_quantity(value: Any) -> Decimal | None:
    """A present, finite, positive number (numeric strings allowed); anything else is None. NaN, Infinity,
    booleans, empty and non-numeric text never count as an executed quantity."""
    if value is None or isinstance(value, bool):
        return None
    try:
        number = Decimal(str(value).strip())
    except (InvalidOperation, ValueError):
        return None
    return number if number.is_finite() and number > 0 else None


async def _close_outcome(
    exchange: Any, symbol: str, close: dict[str, Any]
) -> tuple[str, Decimal | None]:
    """(status, executed quantity) of the rollback close. An ACK-shaped reply (no executedQty) is completed by
    reading the order itself; if that read fails the outcome stays unconfirmed."""
    status = str(close.get("status") or "").upper()
    executed = strict_quantity(close.get("executed_qty"))
    order_id = close.get("order_id")
    if (status != "FILLED" or executed is None) and order_id:
        try:
            read = await exchange.get_order_status(symbol, int(order_id))
        except Exception as exc:
            logger.warning(
                "rollback close %s could not be read back: %s", order_id, exc
            )
            return status, executed
        status = str(read.get("status") or status).upper()
        executed = strict_quantity(read.get("executed_qty"))
    return status, executed


async def settle_after_rollback(
    order: Any, exchange: Any, close_result: Any, filled_qty: float
) -> None:
    """After a rollback close: drop the entry only for a confirmed FULL terminal close, that is a FILLED close
    order whose reported executed quantity is >= the quantity the rollback set out to close (exact decimal
    comparison, no tolerance). A NEW, partial, unknown, unreported or short close keeps the row open as
    needs_protection.

    The whole-side position read is NOT the gate: other strategies hold the same side, and the rollback closes
    only this entry's quantity. It is logged for the operator.
    """
    if not is_tracked(order):
        return
    close = close_result if isinstance(close_result, dict) else {}
    status, executed = await _close_outcome(exchange, order.symbol, close)
    if status != "FILLED":
        await mark_needs_protection(
            order, f"rollback_close_{status.lower() or 'unknown'}"
        )
        return
    wanted = strict_quantity(filled_qty)
    # Only the exchange-reported executed quantity counts: ``amount`` can be the requested size.
    if executed is None or wanted is None or executed < wanted:
        await mark_needs_protection(order, "rollback_close_short")
        return
    side_qty = await read_position_qty(exchange, order, order.symbol)
    logger.info(
        "pending entry %s: rollback close filled %s (side %s now holds %s, other strategies included)",
        order.client_order_id,
        executed,
        _side_of(order),
        side_qty,
    )
    await mark_dropped(order, "atomic_rollback_oco_failure")


async def mark_needs_protection(order: Any, reason: str) -> None:
    """A rollback could not confirm the position flat: keep the entry open (recovery re-checks the exchange)."""
    if not is_tracked(order):
        return
    await _best_effort(
        str(order.client_order_id), "pending", "needs_protection", {"reason": reason}
    )


async def _best_effort(
    cid: str, expected: str, status: str, fields: dict[str, Any] | None
) -> None:
    try:
        await pec.pending_entry_store.transition(cid, expected, status, fields)
    except PendingEntryConflict:
        logger.info("pending entry %s already left %s", cid, expected)
    except Exception as exc:
        logger.error(
            "pending entry %s: %s -> %s not recorded: %s", cid, expected, status, exc
        )


def fill_of(status_resp: dict[str, Any]) -> tuple[float, float]:
    """(executed quantity, average price) of an exchange order. USDM futures report avgPrice and cumQuote; a
    MARKET entry has price 0, so the price is only the last fallback."""
    executed = _number(status_resp.get("executed_qty"))
    avg = _number(status_resp.get("avg_price"))
    if avg <= 0:
        quote = _number(status_resp.get("cummulative_quote_qty"))
        if executed > 0 and quote > 0:
            avg = quote / executed
    if avg <= 0:
        avg = _number(status_resp.get("price"))
    return executed, avg


def _side_of(order: Any) -> str:
    side = str(getattr(order, "position_side", "") or "").upper()
    if side in ("LONG", "SHORT"):
        return side
    return "LONG" if str(getattr(order, "side", "")).lower() == "buy" else "SHORT"


def _number(value: Any) -> float:
    try:
        return float(value or 0)
    except (TypeError, ValueError):
        return 0.0


class PendingEntryProcessor:
    """Hydrates open records and drives each one to done or dropped. Runs inside the OCO monitor tick."""

    def __init__(self, manager: Any) -> None:
        self.m = manager
        self.log = manager.logger

    # -- hydration -------------------------------------------------------------------------------------------
    async def refresh(self, force: bool = False) -> None:
        if not enabled():
            return
        now = time.time()
        if not force and now - self.m.pending_refreshed_at < REFRESH_SECONDS:
            return
        self.m.pending_refreshed_at = now
        try:
            records = await pec.pending_entry_store.list_open()
        except Exception as exc:
            self.log.warning("pending entries: could not list open records: %s", exc)
            return
        tracked = {i.get("client_order_id") for i in self.m.pending_entries.values()}
        for record in records:
            cid = str(record.get("client_order_id") or "")
            if not cid or cid in tracked:
                continue
            if now - self.m.inline_registered.get(cid, 0.0) < INLINE_GRACE_SECONDS:
                continue
            try:
                await self._hydrate(cid, record)
            except Exception as exc:
                self.log.error("pending entries: cannot recover %s: %s", cid, exc)
        if self.m.pending_entries and not self.m.monitoring_active:
            await self.m.start_monitoring()

    async def _hydrate(self, cid: str, record: dict[str, Any]) -> None:
        from contracts.order import TradeOrder

        data = dict(record.get("data") or {})
        status = str(record.get("status"))
        info: dict[str, Any] = {
            "order": TradeOrder(**data["order"]),
            "symbol": data.get("symbol") or data["order"].get("symbol"),
            "entry_order_id": str(data.get("entry_order_id") or ""),
            "client_order_id": cid,
            "registered_at": float(data.get("registered_at") or time.time()),
            "state": status,
            "recovered": True,
            "attempts": int(data.get("attempts") or 0),
        }
        if status == "placing":
            if (
                _number(data.get("claim_expires_at")) > time.time()
                and data.get("claimed_by") != self.m.instance_id
            ):
                return  # another dispatcher holds a live lease
            try:
                claimed = await pec.pending_entry_store.transition(
                    cid,
                    "placing",
                    "placing",
                    {
                        "claimed_by": self.m.instance_id,
                        "claim_expires_at": time.time() + LEASE_SECONDS,
                    },
                    expected_version=int(record["version"]),
                )
            except PendingEntryConflict:
                return  # lost the race for the stale lease
            info["claimed"] = True
            info["qty"] = _number(data.get("qty"))
            info["avg_price"] = _number(data.get("avg_price"))
            info["version"] = claimed.get("version")
        key = info["entry_order_id"] or cid
        self.m.pending_entries[key] = info
        self.log.warning(
            "pending entries: recovered %s (%s, state=%s)", cid, info["symbol"], status
        )

    # -- one tick --------------------------------------------------------------------------------------------
    async def run(self) -> None:
        await self.refresh()
        for key, info in list(self.m.pending_entries.items()):
            try:
                await self._step(key, info)
            except Exception as exc:
                self.log.error("pending entry %s: step failed: %s", key, exc)

    async def _step(self, key: str, info: dict[str, Any]) -> None:
        order = info["order"]
        symbol = info["symbol"]
        cid = str(info.get("client_order_id") or "")
        state = info.get("state", "pending")
        exchange = self.m.exchange
        age = time.time() - float(info.get("registered_at") or time.time())

        if state == "needs_protection":
            await self._confirm_protection(key, info)
            return

        if state == "placing" and info.get("claimed"):
            await self._place_legs(
                key, info, _number(info.get("qty")), _number(info.get("avg_price"))
            )
            return

        if state == "submitting":
            found = await exchange.get_order_by_client_id(symbol, cid)
            if found is None:
                if age < SUBMIT_GRACE_SECONDS:
                    return
                # The exchange does not know the id. Before dropping, make sure no position stands that this
                # entry could have opened (an accepted order can be invisible for a moment, or a fill can race
                # the lookup). A failed position read keeps the row.
                held = await self._position_qty(order, symbol)
                if held is None:
                    return
                if held > 0:
                    await self._hold(
                        key, info, "submitting", "unknown_order_with_open_position"
                    )
                    return
                await self._finish(
                    key, info, "submitting", "dropped", {"reason": "never_accepted"}
                )
                return
            entry_id = str(found.get("order_id") or "")
            try:
                await pec.pending_entry_store.transition(
                    cid, "submitting", "pending", {"entry_order_id": entry_id}
                )
            except PendingEntryConflict:
                self.m.pending_entries.pop(key, None)
                return
            self.m.pending_entries.pop(key, None)
            info.update(entry_order_id=entry_id, state="pending")
            key = entry_id
            self.m.pending_entries[key] = info
            status_resp = found
        else:
            try:
                status_resp = await exchange.get_order_status(
                    symbol, info["entry_order_id"] or key
                )
            except Exception as exc:
                self.log.warning(
                    f"⚠ Pending-entry status check failed for {key} ({symbol}): {exc}"
                )
                return

        status = str(status_resp.get("status") or "").upper()
        executed, avg = fill_of(status_resp)

        if status == "FILLED" or (status in CANCELLED_STATUSES and executed > 0):
            qty = executed
            if qty <= 0 and status == "FILLED":
                qty = _number(status_resp.get("quantity"))
            if qty <= 0:
                if not cid:
                    # Legacy in-memory entry (no durable record to park): the original behaviour.
                    self.log.warning(
                        f"⚠ Cannot place deferred OCO for {symbol}: no fill quantity. "
                        f"Dropping pending entry {key}."
                    )
                    self.m.pending_entries.pop(key, None)
                    return
                # A durable filled entry with no usable quantity is never dropped: the position may exist.
                await self._hold(key, info, "pending", "fill_quantity_unknown")
                return
            # avg == 0 is allowed: placement then anchors on the live market price.
            self.log.info(
                f"▶ Deferred OCO trigger: entry {key} {status} at avg_price={avg} "
                f"qty={qty}. Placing OCO now."
            )
            await self._place_legs(key, info, qty, avg)
        elif status in CANCELLED_STATUSES:
            # Confirmed terminal status with nothing executed.
            await self._finish(
                key, info, "pending", "dropped", {"reason": f"entry_{status.lower()}"}
            )
        elif age > ENTRY_TIMEOUT_SECONDS:
            # Cancel, then let the next tick read the terminal status and the executed quantity from the exchange.
            self.log.warning(
                f"pending entry {key} timed out after {age:.0f}s: cancelling"
            )
            try:
                await exchange.cancel_order(symbol, int(info["entry_order_id"]))
            except Exception as exc:
                self.log.warning(f"pending entry {key}: cancel failed: {exc}")

    # -- unprotected entries ---------------------------------------------------------------------------------
    async def _position_qty(self, order: Any, symbol: str) -> float | None:
        """|positionAmt| on the entry's side; None when the exchange cannot be read (never read as zero)."""
        qty = await read_position_qty(self.m.exchange, order, symbol)
        if qty is None:
            self.log.warning("pending entries: position read failed for %s", symbol)
        return qty

    async def _hold(
        self, key: str, info: dict[str, Any], expected: str, reason: str
    ) -> None:
        """Park the entry as needs_protection. It is NOT terminal: it stays until the exchange shows legs or a
        flat position, and it is alerted every tick."""
        cid = str(info.get("client_order_id") or "")
        version = info.get("version") if expected == "placing" else None
        if cid:
            try:
                await pec.pending_entry_store.transition(
                    cid,
                    expected,
                    "needs_protection",
                    {"reason": reason, "attempts": int(info.get("attempts") or 0)},
                    expected_version=version,
                )
            except PendingEntryConflict:
                self.m.pending_entries.pop(key, None)
                return
            except Exception as exc:
                self.log.error(
                    "pending entry %s: needs_protection not stored (%s); retrying next tick",
                    cid,
                    exc,
                )
                return
        info.pop("claimed", None)
        info["state"] = "needs_protection"
        info["hold_reason"] = reason
        info["last_alert"] = 0.0
        await self._confirm_protection(key, info)

    async def _confirm_protection(self, key: str, info: dict[str, Any]) -> None:
        order = info["order"]
        symbol = info["symbol"]
        held = await self._position_qty(order, symbol)
        if held is None:
            return
        if held <= 0:
            await self._finish(
                key, info, "needs_protection", "dropped", {"reason": "position_flat"}
            )
            return
        try:
            covered = await self.m._exchange_has_protective_pair(
                symbol, _side_of(order)
            )
        except Exception as exc:
            self.log.warning(
                "pending entries: protection check failed for %s: %s", symbol, exc
            )
            return
        if covered:
            await self._finish(
                key, info, "needs_protection", "done", {"legs": "confirmed_on_exchange"}
            )
            return
        now = time.time()
        if now - float(info.get("last_alert") or 0.0) >= ALERT_SECONDS:
            info["last_alert"] = now
            reason = str(info.get("hold_reason") or "legs_missing")
            self.log.error(
                "[CRITICAL] pending entry %s (%s %s): position %s is open and no protective legs are on the "
                "exchange (%s). The naked-position remediator must re-arm it; this entry stays open until the "
                "exchange shows legs or a flat position.",
                info.get("client_order_id"),
                symbol,
                _side_of(order),
                held,
                reason,
            )
            try:
                from tradeengine.metrics import pending_entry_unprotected_total

                pending_entry_unprotected_total.labels(
                    symbol=symbol, reason=reason
                ).inc()
            except Exception:
                self.log.debug("unprotected counter failed", exc_info=True)

    # -- the legs --------------------------------------------------------------------------------------------
    async def _legs_present(self, order: Any, symbol: str) -> tuple[bool, bool] | None:
        """(stop standing or not owed, target standing or not owed); None when the exchange cannot be read."""
        try:
            algo = await self.m.exchange.get_open_algo_orders(symbol)
        except Exception as exc:
            self.log.warning(
                "pending entries: leg lookup failed for %s: %s", symbol, exc
            )
            return None
        ids = {str(o.get("clientAlgoId") or o.get("clientOrderId") or "") for o in algo}
        cid = str(order.client_order_id)
        need_sl, need_tp = legs_required(order)
        return (
            not need_sl or bool(ids & leg_client_ids(cid, "sl")),
            not need_tp or bool(ids & leg_client_ids(cid, "tp")),
        )

    async def _place_legs(
        self, key: str, info: dict[str, Any], qty: float, avg: float
    ) -> None:
        order = info["order"]
        symbol = info["symbol"]
        cid = info.get("client_order_id")
        entry_id = info.get("entry_order_id") or key
        synthetic = {
            "order_id": entry_id,
            "status": "filled",
            "fill_price": avg,
            "amount": qty,
            "symbol": symbol,
        }
        if not cid or not enabled():
            # Legacy in-memory entry (no durable record): the original behaviour.
            self.m.pending_entries.pop(key, None)
            try:
                if self.m.dispatcher:
                    await self.m.dispatcher._place_risk_management_orders(
                        order, synthetic
                    )
            except Exception as exc:
                self.log.error(
                    f"❌ Deferred OCO placement failed for {symbol} (entry {key}): {exc}"
                )
            return

        if not info.get("claimed"):
            try:
                claimed = await pec.pending_entry_store.transition(
                    cid,
                    "pending",
                    "placing",
                    {
                        "claimed_by": self.m.instance_id,
                        "claim_expires_at": time.time() + LEASE_SECONDS,
                        "qty": qty,
                        "avg_price": avg,
                    },
                )
                info["claimed"] = True
                info["version"] = claimed.get("version")
            except PendingEntryConflict:
                # Another dispatcher owns it now; refresh() re-adopts it if its lease lapses.
                self.m.pending_entries.pop(key, None)
                return
            except Exception as exc:
                # No confirmed claim, no legs: with a lease two dispatchers cannot both place, without one they
                # could. The claim is retried on the next tick; the exchange-authoritative naked-position
                # remediator covers the position meanwhile.
                info["claim_failures"] = int(info.get("claim_failures") or 0) + 1
                self.log.error(
                    "pending entry %s: claim not confirmed (%s), attempt %s; legs NOT placed, retrying next tick",
                    cid,
                    exc,
                    info["claim_failures"],
                )
                return

        legs = await self._legs_present(order, symbol)
        if legs is None:
            await self._release(cid, info)
            return
        if not all(legs):
            self._adopt_strategy_position(order, entry_id)
            try:
                await self.m.dispatcher._place_risk_management_orders(order, synthetic)
            except Exception as exc:
                info["attempts"] = int(info.get("attempts") or 0) + 1
                self.log.error(
                    f"❌ Deferred OCO placement failed for {symbol} (entry {key}), attempt "
                    f"{info['attempts']}: {exc}"
                )
                if info["attempts"] < MAX_LEG_ATTEMPTS:
                    await self._release(cid, info)
                    return
                await self._hold(key, info, "placing", "placement_failed")
                return
            legs = await self._legs_present(order, symbol)
            if legs is None:
                await self._release(cid, info)
                return

        if not all(legs):
            # Placement returned without a leg of ours standing (for example Binance -2021, or an existing pair
            # that covers the side). Nothing confirms who owns the position now, so the entry is NOT closed: it
            # stays needs_protection until the exchange shows protective legs or a flat position, and alerts.
            await self._hold(key, info, "placing", "legs_missing_after_placement")
            return
        await self._finish(key, info, "placing", "done", {"legs": "placed"})

    def _adopt_strategy_position(self, order: Any, entry_id: str) -> None:
        """After a restart the order to strategy-position map is empty: look it up by the entry order id."""
        dispatcher = self.m.dispatcher
        mapping = getattr(dispatcher, "order_to_strategy_position", None)
        if mapping is None or mapping.get(order.order_id):
            return
        try:
            from tradeengine.strategy_position_manager import strategy_position_manager

            position = (
                strategy_position_manager.get_strategy_position_by_entry_order_id(
                    entry_id
                )
            )
        except Exception:
            position = None
        spid = (position or {}).get("strategy_position_id") or (position or {}).get(
            "id"
        )
        if spid:
            mapping[order.order_id] = str(spid)

    async def _release(self, cid: str, info: dict[str, Any]) -> None:
        """Give the claim back (placing -> pending) so the next tick retries. Compare-and-set on the claim's
        version: an expired owner can never flip a newer lease back to pending."""
        if not info.pop("claimed", None):
            return
        try:
            await pec.pending_entry_store.transition(
                cid,
                "placing",
                "pending",
                {"attempts": int(info.get("attempts") or 0), "claimed_by": ""},
                expected_version=info.get("version"),
            )
        except PendingEntryConflict:
            # Someone else owns the row now; this process stops handling it.
            self.m.pending_entries.pop(
                next(
                    (
                        k
                        for k, v in self.m.pending_entries.items()
                        if v.get("client_order_id") == cid
                    ),
                    None,
                ),
                None,
            )
            self.log.warning(
                "pending entry %s: claim was superseded; released nothing", cid
            )
        except Exception as exc:
            self.log.warning("pending entry %s: claim not released: %s", cid, exc)

    async def _finish(
        self,
        key: str,
        info: dict[str, Any],
        expected: str,
        status: str,
        fields: dict[str, Any],
    ) -> None:
        """Move to a terminal status; forget it in memory only once that is stored (or it was already moved)."""
        cid = info.get("client_order_id")
        if cid:
            try:
                await pec.pending_entry_store.transition(
                    cid,
                    expected,
                    status,
                    fields,
                    expected_version=info.get("version")
                    if expected == "placing"
                    else None,
                )
            except PendingEntryConflict:
                pass
            except Exception as exc:
                self.log.error(
                    "pending entry %s: %s not stored (%s); kept for the next tick",
                    cid,
                    status,
                    exc,
                )
                return
        self.m.pending_entries.pop(key, None)
