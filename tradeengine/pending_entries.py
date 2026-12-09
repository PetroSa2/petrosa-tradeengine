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

import logging
import os
import time
import uuid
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
    """Stable id of a leg (at most 35 characters, inside the exchange's 36)."""
    return f"{entry_client_order_id[:32]}-{leg}"


def ensure_client_order_id(order: Any) -> str:
    if not order.client_order_id:
        order.client_order_id = f"te{uuid.uuid4().hex[:30]}"
    return str(order.client_order_id)


async def persist_entry_intent(oco_manager: Any, order: Any) -> bool:
    """Write the intent before the entry is sent. False means: do not send (data-manager unavailable)."""
    if not enabled() or not entry_needs_legs(order):
        return True
    cid = ensure_client_order_id(order)
    data = {
        "order": order.model_dump(mode="json"),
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
        executed = _number(status_resp.get("executed_qty"))
        quote = _number(status_resp.get("cummulative_quote_qty"))
        avg = (
            quote / executed
            if executed > 0 and quote > 0
            else _number(status_resp.get("price"))
        )

        if status == "FILLED" or (status in CANCELLED_STATUSES and executed > 0):
            if avg <= 0 or executed <= 0:
                self.log.warning(
                    f"⚠ Cannot place deferred OCO for {symbol}: avg_price={avg}, "
                    f"executed_qty={executed}. Dropping pending entry {key}."
                )
                await self._finish(
                    key, info, "pending", "dropped", {"reason": "no_fill_data"}
                )
                return
            self.log.info(
                f"▶ Deferred OCO trigger: entry {key} {status} at avg_price={avg} "
                f"qty={executed}. Placing OCO now."
            )
            await self._place_legs(key, info, executed, avg)
        elif status in CANCELLED_STATUSES:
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

    # -- the legs --------------------------------------------------------------------------------------------
    async def _legs_present(self, order: Any, symbol: str) -> tuple[bool, bool] | None:
        try:
            algo = await self.m.exchange.get_open_algo_orders(symbol)
        except Exception as exc:
            self.log.warning(
                "pending entries: leg lookup failed for %s: %s", symbol, exc
            )
            return None
        ids = {str(o.get("clientAlgoId") or o.get("clientOrderId") or "") for o in algo}
        cid = str(order.client_order_id)
        return leg_client_id(cid, "sl") in ids, leg_client_id(cid, "tp") in ids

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
                # data-manager is down. The legs are idempotent (stable client ids), so a late duplicate is refused
                # by the exchange; an unprotected position is the worse outcome, so place anyway.
                self.log.error(
                    "pending entry %s: claim failed (%s): placing anyway", cid, exc
                )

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
            legs = await self._legs_present(order, symbol)
            if legs is None:
                await self._release(cid, info)
                return

        # Both legs: placed. Otherwise the placement already handed the position to the naked-position
        # remediator (for example after a -2021), which owns it from here.
        outcome = "placed" if all(legs) else "handed_to_remediator"
        if not all(legs):
            self.log.error(
                f"pending entry {cid}: legs sl={legs[0]} tp={legs[1]} after placement; "
                "naked-position remediator owns it"
            )
        await self._finish(key, info, "placing", "done", {"legs": outcome})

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
        """Give the claim back (placing -> pending) so the next tick retries."""
        if not info.pop("claimed", None):
            return
        try:
            await pec.pending_entry_store.transition(
                cid,
                "placing",
                "pending",
                {"attempts": int(info.get("attempts") or 0), "claimed_by": ""},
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
                await pec.pending_entry_store.transition(cid, expected, status, fields)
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
