import logging
import re
from datetime import datetime
from typing import Any, Literal

from pydantic import BaseModel, field_validator

from contracts.order import TradeOrder
from shared.constants import UTC
from tradeengine.metrics import (
    stops_health_alarm_emitted_total,
    stops_health_alarm_suppressed_total,
)
from tradeengine.services.alert_publisher import alert_publisher

logger = logging.getLogger(__name__)


# AC3 of #424: a Binance futures algo-order ID is a 13+ digit integer.
# Anything else (price strings, sentinel placeholders, UUIDs) MUST be
# rejected at the storage boundary so stops-health verification works.
_BINANCE_ALGO_ID_RE = re.compile(r"^\d{13,}$")


def _is_real_algo_id(value: Any) -> bool:
    """True when value is a string that looks like a Binance algo order ID."""
    if value is None:
        return False
    return bool(_BINANCE_ALGO_ID_RE.match(str(value)))


class RiskOrderIds(BaseModel):
    """Storage-side model for the SL/TP Binance algo-order IDs.

    AC3 of #424: writers MUST go through this model so price-shaped
    values (e.g. "2022.6338") cannot leak into the sl_order_id /
    tp_order_id slots and pretend to be real algo orders.
    """

    sl_order_id: str | None = None
    tp_order_id: str | None = None

    @field_validator("sl_order_id", "tp_order_id")
    @classmethod
    def _must_be_binance_algo_id(cls, v: str | None) -> str | None:
        if v is None:
            return None
        s = str(v)
        if not _BINANCE_ALGO_ID_RE.match(s):
            raise ValueError(
                f"order_id must be a Binance algo-order ID (>=13 digits); got {s!r}"
            )
        return s


class PositionStopStatus(BaseModel):
    strategy_position_id: str
    symbol: str
    side: str
    has_sl_order: bool
    has_tp_order: bool
    sl_order_id: str | None
    tp_order_id: str | None
    status: Literal[
        "healthy",
        "missing_sl",
        "missing_tp",
        "missing_both",
        "unknown",
        "protected",
        "partial",
        "unprotected",
        "malformed",
    ]
    remediation_outcome: Literal[
        "none",
        "sl_placed",
        "tp_placed",
        "both_placed",
        "sl_failed",
        "tp_failed",
        "both_failed",
        "position_closed",
        "close_failed",
    ]
    source: Literal["memory", "data-manager", "store", "both", "exchange"]


class StopsDivergence(BaseModel):
    """A position whose stored order IDs are not present on Binance.

    Emitted for AC3 of #424 so the operator dashboard can list exactly
    which positions diverge from the exchange — instead of a single
    aggregate "violation_count" that hides the why.
    """

    strategy_position_id: str
    symbol: str
    side: str
    stored_sl_order_id: str | None
    stored_tp_order_id: str | None
    sl_present_on_binance: bool
    tp_present_on_binance: bool
    sl_id_is_real_algo_id: bool
    tp_id_is_real_algo_id: bool
    detail: str


class PositionStopsHealthResponse(BaseModel):
    timestamp: str
    total_checked: int
    healthy_count: int
    violation_count: int
    alarms_emitted: int
    positions: list[PositionStopStatus]
    divergences: list[StopsDivergence] = []
    # #601, #965: positions whose Binance verification failed (an exchange read
    # raised). Neither healthy nor a violation — no alarm, no remediation —
    # tracked separately so operators can see "unverifiable" distinctly from
    # both "protected" and "actually missing stops".
    unknown_count: int = 0


def _exchange_position_key(position: dict[str, Any]) -> tuple[str, str]:
    symbol = str(position.get("symbol", "unknown"))
    side = str(position.get("positionSide", "BOTH")).upper()
    amount = float(position.get("positionAmt", 0) or 0)
    if side == "BOTH":
        side = "LONG" if amount > 0 else "SHORT"
    return symbol, side


def _protective_order_flags(
    order: dict[str, Any], position_side: str
) -> tuple[bool, bool]:
    order_type = str(order.get("type") or order.get("orderType") or "").upper()
    is_sl = order_type in {"STOP", "STOP_MARKET"}
    is_tp = order_type in {"TAKE_PROFIT", "TAKE_PROFIT_MARKET"}
    expected_side = "SELL" if position_side == "LONG" else "BUY"
    valid = str(order.get("side", "")).upper() == expected_side and str(
        order.get("positionSide", position_side)
    ).upper() in {position_side, "BOTH"}
    return is_sl and valid, is_tp and valid


def _unknown_exchange_status(symbol: str, side: str) -> PositionStopStatus:
    """Row for a position whose stops could not be read (#965).

    The order flags are False because no order was seen; ``status`` says that
    this is not evidence of a missing stop.
    """
    return PositionStopStatus(
        strategy_position_id=(
            "exchange:unknown" if symbol == "unknown" else f"exchange:{symbol}:{side}"
        ),
        symbol=symbol,
        side=side,
        has_sl_order=False,
        has_tp_order=False,
        sl_order_id=None,
        tp_order_id=None,
        status="unknown",
        remediation_outcome="none",
        source="exchange",
    )


async def _check_exchange_positions(
    exchange: Any,
) -> PositionStopsHealthResponse | None:
    """Judge stops from the exchange itself; a failed read is "unknown" (#965).

    A failed order read marks only that symbol. A failed position read returns
    one placeholder row, so it cannot be mistaken for an account with no open
    positions, and it does not fall back to the stored positions.
    """
    if exchange is None or not hasattr(type(exchange), "get_position_info"):
        return None
    try:
        raw_positions = await exchange.get_position_info()
        positions = [
            p for p in raw_positions if float(p.get("positionAmt", 0) or 0) != 0
        ]
    except Exception as exc:
        logger.warning(
            "stops-health: position read failed: %s — verification unavailable", exc
        )
        return PositionStopsHealthResponse(
            timestamp=datetime.now(UTC).isoformat(),
            total_checked=1,
            healthy_count=0,
            violation_count=0,
            alarms_emitted=0,
            positions=[_unknown_exchange_status("unknown", "unknown")],
            unknown_count=1,
        )
    # None = the order read failed for this symbol.
    orders_by_symbol: dict[str, list[dict[str, Any]] | None] = {}
    for position in positions:
        symbol, _ = _exchange_position_key(position)
        if symbol in orders_by_symbol:
            continue
        try:
            standard = (
                await exchange.get_open_orders(symbol=symbol)
                if hasattr(exchange, "get_open_orders")
                else []
            )
            algo = (
                await exchange.get_open_algo_orders(symbol=symbol)
                if hasattr(exchange, "get_open_algo_orders")
                else []
            )
            orders_by_symbol[symbol] = [*standard, *algo]
        except Exception as exc:
            logger.warning(
                "stops-health: open-orders read for %s failed: %s — "
                "verification unavailable",
                symbol,
                exc,
            )
            orders_by_symbol[symbol] = None

    result: list[PositionStopStatus] = []
    healthy = 0
    violations = 0
    unknown = 0
    for position in positions:
        symbol, side = _exchange_position_key(position)
        amount = float(position.get("positionAmt", 0) or 0)
        malformed = (side == "LONG" and amount < 0) or (side == "SHORT" and amount > 0)
        symbol_orders = orders_by_symbol[symbol]
        if symbol_orders is None and not malformed:
            # A sign mismatch is known from the position row alone, so it stays
            # a violation; everything else needs the orders.
            result.append(_unknown_exchange_status(symbol, side))
            unknown += 1
            continue
        matching = [
            o
            for o in symbol_orders or []
            if str(o.get("positionSide", side)).upper() in {side, "BOTH"}
        ]
        sl = next((o for o in matching if _protective_order_flags(o, side)[0]), None)
        tp = next((o for o in matching if _protective_order_flags(o, side)[1]), None)
        has_sl, has_tp = sl is not None, tp is not None
        status = (
            "malformed"
            if malformed
            else "protected"
            if has_sl and has_tp
            else "partial"
            if has_sl or has_tp
            else "unprotected"
        )
        healthy += status == "protected"
        violations += status != "protected"
        result.append(
            PositionStopStatus(
                strategy_position_id=f"exchange:{symbol}:{side}",
                symbol=symbol,
                side=side,
                has_sl_order=has_sl,
                has_tp_order=has_tp,
                sl_order_id=str((sl or {}).get("algoId") or (sl or {}).get("orderId"))
                if sl
                else None,
                tp_order_id=str((tp or {}).get("algoId") or (tp or {}).get("orderId"))
                if tp
                else None,
                status=status,
                remediation_outcome="none",
                source="exchange",
            )
        )
    return PositionStopsHealthResponse(
        timestamp=datetime.now(UTC).isoformat(),
        total_checked=len(positions),
        healthy_count=healthy,
        violation_count=violations,
        alarms_emitted=violations,
        positions=result,
        unknown_count=unknown,
    )


async def check_position_stops(
    strategy_pos_manager: Any,
    position_client: Any,
    exchange: Any,
    event_publisher: Any,
    alert_pub: Any | None = None,
    remediate: bool = True,
) -> PositionStopsHealthResponse:
    exchange_truth = await _check_exchange_positions(exchange)
    if exchange_truth is not None:
        return exchange_truth
    # #484: alarms route through the alerts.tradeengine.> NATS path
    # (AlertsConsumer -> Telegram, petrosa_k8s#810). Default to the module
    # singleton; injectable so tests can assert emission without NATS.
    publisher = alert_pub if alert_pub is not None else alert_publisher
    try:
        memory_positions: list[dict[str, Any]] = (
            strategy_pos_manager.get_all_open_strategy_positions()
        )
    except Exception as exc:
        logger.error("Failed to get in-memory positions: %s", exc)
        memory_positions = []

    try:
        store_positions: list[
            dict[str, Any]
        ] = await position_client.get_open_positions()
    except Exception as exc:
        logger.error("Failed to get trading-store positions: %s", exc)
        store_positions = []

    merged: dict[str, dict[str, Any]] = {}
    source_map: dict[str, str] = {}
    store_source = (
        "store"
        if position_client.__class__.__module__ == "shared.trading_store_client"
        else "data-manager"
    )

    for pos in memory_positions:
        pid = pos.get("strategy_position_id")
        if not pid:
            continue
        merged[pid] = dict(pos)
        source_map[pid] = "memory"

    for pos in store_positions:
        pid = pos.get("strategy_position_id")
        if not pid:
            continue
        if pid in merged:
            for k, v in pos.items():
                if merged[pid].get(k) is None and v is not None:
                    merged[pid][k] = v
            source_map[pid] = "both"
        else:
            merged[pid] = dict(pos)
            source_map[pid] = store_source

    result_positions: list[PositionStopStatus] = []
    divergences: list[StopsDivergence] = []
    healthy_count = 0
    violation_count = 0
    alarms_emitted = 0
    unknown_count = 0

    # AC3 of #424: per-symbol cache of Binance open algo-order IDs. None
    # signals "verification unavailable" (exchange call failed) — we then
    # only fall back to a fail-open healthy verdict when the local IDs
    # at least pass the shape check.
    binance_open_by_symbol: dict[str, set[str] | None] = {}

    async def _binance_ids_for(symbol: str) -> set[str] | None:
        if symbol in binance_open_by_symbol:
            return binance_open_by_symbol[symbol]
        if exchange is None or not hasattr(exchange, "get_all_open_orders"):
            binance_open_by_symbol[symbol] = None
            return None
        try:
            raw = await exchange.get_all_open_orders(symbol=symbol)
        except Exception as exc:
            logger.warning(
                "stops-health: get_all_open_orders(%s) failed: %s — verification unavailable",
                symbol,
                exc,
            )
            binance_open_by_symbol[symbol] = None
            return None
        if raw is None:
            normalized: set[str] | None = set()
        else:
            normalized = {str(x) for x in raw}
        binance_open_by_symbol[symbol] = normalized
        return normalized

    for spid, pos in merged.items():
        sl_order_id = pos.get("sl_order_id")
        tp_order_id = pos.get("tp_order_id")
        has_sl = sl_order_id is not None
        has_tp = tp_order_id is not None
        src = source_map.get(spid, "memory")
        symbol_for_pos = pos.get("symbol", "unknown")
        # #484: track whether this violation is a stored-id divergence
        # (stored order id not live on Binance / not a real algo id) so the
        # alarm reason is "stale_order_id" rather than a plain missing_*.
        is_divergence = False

        if has_sl and has_tp:
            # AC3 of #424: verify on Binance before declaring healthy.
            # A position is healthy only when BOTH stored IDs look like
            # Binance algo IDs AND are actually open on the exchange.
            binance_ids = await _binance_ids_for(symbol_for_pos)

            if binance_ids is None:
                # #601: verification unavailable (get_all_open_orders
                # raised — Binance 5xx, network error, etc.). This must
                # NEVER be treated as "stops are missing" (mass
                # stale_order_id divergence -> arm_or_flatten flattens the
                # book) and must NOT be asserted "healthy" purely because
                # the locally stored IDs happen to look algo-id-shaped
                # (that hid the #424 price-string bug). Record an explicit
                # "unknown" status: no alarm, no remediation attempt, until
                # a future cycle successfully re-verifies against Binance.
                result_positions.append(
                    PositionStopStatus(
                        strategy_position_id=spid,
                        symbol=symbol_for_pos,
                        side=pos.get("side", "unknown"),
                        has_sl_order=True,
                        has_tp_order=True,
                        sl_order_id=str(sl_order_id),
                        tp_order_id=str(tp_order_id),
                        status="unknown",
                        remediation_outcome="none",
                        source=src,
                    )
                )
                unknown_count += 1
                continue

            sl_real = _is_real_algo_id(sl_order_id)
            tp_real = _is_real_algo_id(tp_order_id)
            sl_present = sl_real and str(sl_order_id) in binance_ids
            tp_present = tp_real and str(tp_order_id) in binance_ids
            verified_healthy = sl_present and tp_present

            if verified_healthy:
                result_positions.append(
                    PositionStopStatus(
                        strategy_position_id=spid,
                        symbol=symbol_for_pos,
                        side=pos.get("side", "unknown"),
                        has_sl_order=True,
                        has_tp_order=True,
                        sl_order_id=str(sl_order_id),
                        tp_order_id=str(tp_order_id),
                        status="healthy",
                        remediation_outcome="none",
                        source=src,
                    )
                )
                healthy_count += 1
                continue

            # Verification ran AND the stored IDs are not both present on
            # Binance — record a divergence and fall through to remediation.
            is_divergence = True
            divergences.append(
                StopsDivergence(
                    strategy_position_id=spid,
                    symbol=symbol_for_pos,
                    side=pos.get("side", "unknown"),
                    stored_sl_order_id=(
                        str(sl_order_id) if sl_order_id is not None else None
                    ),
                    stored_tp_order_id=(
                        str(tp_order_id) if tp_order_id is not None else None
                    ),
                    sl_present_on_binance=bool(sl_present),
                    tp_present_on_binance=bool(tp_present),
                    sl_id_is_real_algo_id=sl_real,
                    tp_id_is_real_algo_id=tp_real,
                    detail=(
                        f"sl_present={sl_present} tp_present={tp_present} "
                        f"sl_real={sl_real} tp_real={tp_real}"
                    ),
                )
            )
            # Rewrite local flags so the existing missing-* remediation
            # block downstream treats the unverified side as missing.
            has_sl = bool(sl_present)
            has_tp = bool(tp_present)
            if has_sl and has_tp:
                # Defensive: should be unreachable given verified_healthy
                # would have caught this; included for clarity.
                continue

        violation_count += 1
        if not has_sl and not has_tp:
            pstatus = "missing_both"
        elif not has_sl:
            pstatus = "missing_sl"
        else:
            pstatus = "missing_tp"

        # AC1/AC2/AC3 of #484: every violation raises exactly one operator
        # alarm on the alerts.tradeengine.> NATS path, BEFORE (and independent
        # of) remediation. The 2026-06-18 testnet diagnosis (violation_count=12,
        # alarms_emitted=0) happened because alarms only fired on the
        # force-close branch, so a "successful"/lying remediation silenced the
        # alert. The alarm fires off the ground-truth missing/stale state.
        if is_divergence:
            alarm_reason = "stale_order_id"
        elif pstatus == "missing_both":
            alarm_reason = "both"
        elif pstatus == "missing_sl":
            alarm_reason = "missing_sl"
        else:
            alarm_reason = "missing_tp"

        try:
            alarm_delivered = await publisher.publish(
                alert_name="stops_health_violation",
                severity="critical",
                payload={
                    "strategy_position_id": spid,
                    "symbol": symbol_for_pos,
                    "side": pos.get("side", "unknown"),
                    "reason": alarm_reason,
                    "status": pstatus,
                    "sl_order_id": (
                        str(sl_order_id) if sl_order_id is not None else None
                    ),
                    "tp_order_id": (
                        str(tp_order_id) if tp_order_id is not None else None
                    ),
                },
            )
        except Exception as exc:
            # The alarm path is best-effort and must never break the endpoint.
            logger.error("stops-health alarm publish raised for %s: %s", spid, exc)
            alarm_delivered = False

        # AC1: an alarm is RAISED for every violation regardless of delivery,
        # so alarms_emitted > 0 whenever violation_count > 0. The emitted vs
        # suppressed counters (AC3) split raised alarms by NATS delivery.
        alarms_emitted += 1
        if alarm_delivered:
            stops_health_alarm_emitted_total.labels(reason=alarm_reason).inc()
        else:
            stops_health_alarm_suppressed_total.labels(reason=alarm_reason).inc()

        symbol = pos.get("symbol", "unknown")
        position_side = pos.get("side", "LONG")
        order_side = "sell" if position_side == "LONG" else "buy"
        entry_quantity = float(pos.get("entry_quantity") or 0.0)
        stop_loss_price = pos.get("stop_loss_price")
        take_profit_price = pos.get("take_profit_price")
        strategy_id = pos.get("strategy_id", "unknown")
        avg_price = float(pos.get("avg_price") or pos.get("entry_price") or 0.0)

        originally_missing_sl = not has_sl
        originally_missing_tp = not has_tp
        close_needed = False
        sl_placed_now = False
        tp_placed_now = False
        new_sl_order_id: str | None = None
        new_tp_order_id: str | None = None

        # AC3 of #480: remediation must be atomic.  `sl_placed_now=True` may
        # only be set when the exchange response actually carries a real
        # Binance algo-order ID — otherwise the stops-health endpoint will
        # claim `has_sl_order=true` while `sl_order_id` stays null, which is
        # what the 2026-06-18 testnet diagnosis surfaced.  Same for TP.
        if remediate and not has_sl:
            if stop_loss_price is not None:
                try:
                    sl_result = await exchange.execute(
                        TradeOrder(
                            type="stop",
                            symbol=symbol,
                            side=order_side,
                            amount=entry_quantity,
                            stop_loss=float(stop_loss_price),
                            position_side=position_side,
                        )
                    )
                    candidate_sl_id = (
                        (sl_result or {}).get("order_id")
                        if isinstance(sl_result, dict)
                        else None
                    )
                    if _is_real_algo_id(candidate_sl_id):
                        sl_placed_now = True
                        new_sl_order_id = str(candidate_sl_id)
                    else:
                        logger.error(
                            "SL placement for %s returned no real algo-id; "
                            "result_status=%s order_id=%r — treating as failure",
                            spid,
                            (
                                (sl_result or {}).get("status")
                                if isinstance(sl_result, dict)
                                else None
                            ),
                            candidate_sl_id,
                        )
                        close_needed = True
                except Exception as exc:
                    logger.error("SL placement failed for %s: %s", spid, exc)
                    close_needed = True
            else:
                close_needed = True

        if remediate and not close_needed and not has_tp:
            if take_profit_price is not None:
                try:
                    tp_result = await exchange.execute(
                        TradeOrder(
                            type="take_profit",
                            symbol=symbol,
                            side=order_side,
                            amount=entry_quantity,
                            take_profit=float(take_profit_price),
                            position_side=position_side,
                        )
                    )
                    candidate_tp_id = (
                        (tp_result or {}).get("order_id")
                        if isinstance(tp_result, dict)
                        else None
                    )
                    if _is_real_algo_id(candidate_tp_id):
                        tp_placed_now = True
                        new_tp_order_id = str(candidate_tp_id)
                    else:
                        logger.error(
                            "TP placement for %s returned no real algo-id; "
                            "result_status=%s order_id=%r — treating as failure",
                            spid,
                            (
                                (tp_result or {}).get("status")
                                if isinstance(tp_result, dict)
                                else None
                            ),
                            candidate_tp_id,
                        )
                        close_needed = True
                except Exception as exc:
                    logger.error("TP placement failed for %s: %s", spid, exc)
                    close_needed = True
            else:
                close_needed = True

        # AC3 of #480: atomic boolean+id contract.  Once a real algo-id is
        # captured locally, mirror it into the response variables BEFORE
        # touching the manager — that way a manager exception cannot leave
        # the response with has_sl_order=True and sl_order_id=null.  The
        # manager call below is best-effort; even if it fails, the local
        # variables already hold a consistent (boolean, id) pair.
        if new_sl_order_id:
            sl_order_id = new_sl_order_id
        if new_tp_order_id:
            tp_order_id = new_tp_order_id

        if (new_sl_order_id or new_tp_order_id) and hasattr(
            strategy_pos_manager, "set_strategy_position_orders"
        ):
            try:
                await strategy_pos_manager.set_strategy_position_orders(
                    strategy_position_id=spid,
                    sl_order_id=new_sl_order_id,
                    tp_order_id=new_tp_order_id,
                )
            except Exception as exc:
                logger.error(
                    "Failed to propagate remediation order IDs back to "
                    "strategy_position %s: %s",
                    spid,
                    exc,
                )

        if remediate and close_needed:
            outcome = "position_closed"
            try:
                await strategy_pos_manager.close_strategy_position(
                    strategy_position_id=spid,
                    exit_price=avg_price,
                    close_reason="force_closed_missing_stops",
                )
                await event_publisher.publish(
                    event_type="position_force_closed_no_stops",
                    strategy_id=strategy_id,
                    order_id="",
                    reason=f"Missing stops for {spid}",
                )
                logger.error(
                    "Position %s force-closed: missing stops (strategy_id=%s)",
                    spid,
                    strategy_id,
                )
                # #484: alarms_emitted is now incremented once per violation
                # (above, at detection) regardless of remediation outcome, so
                # the force-close branch no longer counts a second alarm. The
                # force-close execution event below remains for backward compat.
            except Exception as exc:
                logger.error("Failed to close position %s: %s", spid, exc)
                outcome = "close_failed"
        else:
            if originally_missing_sl and originally_missing_tp:
                outcome = "both_placed"
            elif originally_missing_sl:
                outcome = "sl_placed"
            elif originally_missing_tp:
                outcome = "tp_placed"
            else:
                outcome = "none"

        result_positions.append(
            PositionStopStatus(
                strategy_position_id=spid,
                symbol=symbol,
                side=position_side,
                has_sl_order=has_sl or sl_placed_now,
                has_tp_order=has_tp or tp_placed_now,
                sl_order_id=str(sl_order_id) if sl_order_id is not None else None,
                tp_order_id=str(tp_order_id) if tp_order_id is not None else None,
                status=pstatus,
                remediation_outcome=outcome,
                source=src,
            )
        )

    return PositionStopsHealthResponse(
        timestamp=datetime.now(UTC).isoformat(),
        total_checked=len(merged),
        healthy_count=healthy_count,
        violation_count=violation_count,
        alarms_emitted=alarms_emitted,
        positions=result_positions,
        divergences=divergences,
        unknown_count=unknown_count,
    )
