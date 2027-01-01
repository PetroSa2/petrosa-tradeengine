"""Attribute exchange closing fills to a strategy position that closed externally (#831).

When the strategy-position reconciler finds a strategy position with no
matching exchange position, the position was closed outside tradeengine's own
close path (a protective leg the stream missed, a residual close, a manual
close, a liquidation). This module turns the exchange's own trade history
(``GET /fapi/v1/userTrades``) into the closure record: exit price, realized P&L
and commission, but only when the closing fills can be attributed to that one
position without guessing.

The result always carries ``pnl_source``:

- ``exchange_fills``: the fills closing this position were identified exactly;
  exit price, realized P&L and commission are their quantity-weighted price and
  sums.
- ``unattributed``: fills exist but cannot be tied to this position alone
  (another strategy position shares the symbol and side, or the closing
  quantity does not equal the remaining quantity). No P&L is recorded; the
  candidate fills are kept for audit.
- ``missing``: the trade history could not be read. No P&L is recorded.

The attribution is pure (testable on recorded fills); :func:`fetch_closure` adds the
one trade-history read both reconcilers share (strategy ghosts and open position rows).
"""

from __future__ import annotations

import logging
from collections.abc import Awaitable, Callable
from datetime import datetime
from decimal import ROUND_HALF_UP, Decimal, InvalidOperation
from typing import Any

from shared.constants import UTC

logger = logging.getLogger(__name__)

PNL_SOURCE_EXCHANGE_FILLS = "exchange_fills"
PNL_SOURCE_UNATTRIBUTED = "unattributed"
PNL_SOURCE_MISSING = "missing"

_CLOSING_SIDE = {"LONG": "SELL", "SHORT": "BUY"}


# #1059: (symbol, exit order id) -> why the protective leg that filled as this order closed its rows.
# shortcut: in memory, the last 512 legs; a restart between the fill and the booking keeps the general reason.
_leg_exit_reasons: dict[tuple[str, str], str] = {}


def note_leg_exit(symbol: str, exit_order_id: Any, reason: str) -> None:
    """Remember that a protective leg (``stop_loss`` or ``take_profit``) filled as this order."""
    if not exit_order_id or reason not in ("stop_loss", "take_profit"):
        return
    _leg_exit_reasons[(symbol, str(exit_order_id))] = reason
    while len(_leg_exit_reasons) > 512:
        del _leg_exit_reasons[next(iter(_leg_exit_reasons))]


def leg_exit_reason(symbol: str, closure: dict[str, Any]) -> str | None:
    """The leg's reason when every closing order of ``closure`` is a leg with that reason, else None."""
    order_ids = closure.get("exit_order_ids") or [
        fill.get("order_id") for fill in closure.get("candidate_fills") or []
    ]
    reasons = {_leg_exit_reasons.get((symbol, str(oid))) for oid in order_ids}
    return reasons.pop() if len(reasons) == 1 else None


def _dec(value: Any) -> Decimal | None:
    if value is None or value == "":
        return None
    try:
        return Decimal(str(value))
    except (InvalidOperation, ValueError):
        return None


def _to_ms(value: Any) -> int | None:
    """Epoch milliseconds for a datetime, ISO string or epoch number."""
    if value is None:
        return None
    if isinstance(value, int | float):
        return int(value)
    if isinstance(value, str):
        try:
            value = datetime.fromisoformat(value)
        except ValueError:
            return None
    if isinstance(value, datetime):
        if value.tzinfo is None:
            value = value.replace(tzinfo=UTC)
        return int(value.timestamp() * 1000)
    return None


def position_open_ms(position: dict[str, Any]) -> int | None:
    """The position's entry time in epoch milliseconds, or None if unknown."""
    return _to_ms(position.get("entry_time"))


def remaining_quantity(position: dict[str, Any]) -> Decimal:
    entry = _dec(position.get("entry_quantity")) or Decimal("0")
    exited = _dec(position.get("exit_quantity")) or Decimal("0")
    return max(entry - exited, Decimal("0"))


def _fill_summary(trade: dict[str, Any]) -> dict[str, Any]:
    return {
        "trade_id": trade.get("id"),
        "order_id": trade.get("orderId"),
        "side": trade.get("side"),
        "position_side": trade.get("positionSide"),
        "price": trade.get("price"),
        "qty": trade.get("qty"),
        "realized_pnl": trade.get("realizedPnl"),
        "commission": trade.get("commission"),
        "commission_asset": trade.get("commissionAsset"),
        "time": trade.get("time"),
    }


def closing_fill_candidates(
    position: dict[str, Any], trades: list[dict[str, Any]]
) -> list[dict[str, Any]]:
    """Fills after the position's entry that reduce a position on its side.

    A LONG is reduced by SELL fills and a SHORT by BUY fills. In hedge mode the
    fill's ``positionSide`` must equal the position's side; one-way fills carry
    ``BOTH``. The position's own entry order is excluded.
    """
    side = str(position.get("side", "")).upper()
    closing_side = _CLOSING_SIDE.get(side)
    if closing_side is None:
        return []
    symbol = position.get("symbol")
    open_ms = position_open_ms(position)
    entry_order_id = str(position.get("entry_order_id") or "")
    candidates = []
    for trade in trades:
        if not isinstance(trade, dict):
            continue
        if symbol and trade.get("symbol") not in (None, symbol):
            continue
        if str(trade.get("side", "")).upper() != closing_side:
            continue
        position_side = str(trade.get("positionSide") or "BOTH").upper()
        if position_side not in ("BOTH", side):
            continue
        trade_ms = _to_ms(trade.get("time"))
        if open_ms is not None and (trade_ms is None or trade_ms < open_ms):
            continue
        if entry_order_id and str(trade.get("orderId")) == entry_order_id:
            continue
        if _dec(trade.get("qty")) is None or _dec(trade.get("price")) is None:
            continue
        candidates.append(trade)
    candidates.sort(key=lambda t: (_to_ms(t.get("time")) or 0, t.get("id") or 0))
    return candidates


def missing_closure(reason: str) -> dict[str, Any]:
    """Closure record for a position whose trade history could not be read."""
    return {"pnl_source": PNL_SOURCE_MISSING, "reason": reason}


def attribute_closing_fills(
    position: dict[str, Any],
    trades: list[dict[str, Any]],
    other_positions: list[dict[str, Any]],
    closing_group: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """Build the closure record for ``position`` from the symbol's trade history.

    ``other_positions`` are the other strategy positions the manager holds
    (open, or evicted in the same reconcile pass). Any of them on the same
    symbol and side shares the closing fills, so attribution is refused, unless
    every one of them is in ``closing_group`` (closed in the same pass): then the
    whole exchange position on that side closed, and the fills are split pro rata
    (:func:`attribute_shared_closing_fills`, #831).
    """
    candidates = closing_fill_candidates(position, trades)
    summaries = [_fill_summary(t) for t in candidates]
    spid = position.get("strategy_position_id")
    symbol = position.get("symbol")
    side = str(position.get("side", "")).upper()

    sharing = sorted(
        str(other.get("strategy_position_id"))
        for other in other_positions
        if other.get("strategy_position_id") != spid
        and other.get("symbol") == symbol
        and str(other.get("side", "")).upper() == side
    )
    if sharing:
        closing_ids = {
            str(member.get("strategy_position_id")) for member in closing_group or []
        }
        if (
            closing_group
            and spid is not None
            and set(sharing) | {str(spid)} <= closing_ids
        ):
            group = [
                member
                for member in closing_group
                if member.get("symbol") == symbol
                and str(member.get("side", "")).upper() == side
            ]
            return attribute_shared_closing_fills(
                position, trades, group, other_positions
            )
        return {
            "pnl_source": PNL_SOURCE_UNATTRIBUTED,
            "reason": "symbol_side_shared",
            "sharing_positions": sharing,
            "candidate_fills": summaries,
        }
    if not candidates:
        return {
            "pnl_source": PNL_SOURCE_UNATTRIBUTED,
            "reason": "no_closing_fills",
            "candidate_fills": [],
        }

    remaining = remaining_quantity(position)
    total_qty = sum((_dec(t["qty"]) or Decimal("0")) for t in candidates)
    if total_qty != remaining:
        return {
            "pnl_source": PNL_SOURCE_UNATTRIBUTED,
            "reason": "quantity_mismatch",
            "remaining_quantity": str(remaining),
            "closing_quantity": str(total_qty),
            "candidate_fills": summaries,
        }

    notional = sum(
        (_dec(t["price"]) or Decimal("0")) * (_dec(t["qty"]) or Decimal("0"))
        for t in candidates
    )
    realized = sum((_dec(t.get("realizedPnl")) or Decimal("0")) for t in candidates)
    commission_by_asset: dict[str, Decimal] = {}
    for trade in candidates:
        amount = _dec(trade.get("commission"))
        if amount is None:
            continue
        asset = str(trade.get("commissionAsset") or "UNKNOWN")
        commission_by_asset[asset] = (
            commission_by_asset.get(asset, Decimal("0")) + amount
        )
    exit_ms = max(_to_ms(t.get("time")) or 0 for t in candidates)
    order_ids: list[str] = []
    for trade in candidates:
        order_id = str(trade.get("orderId"))
        if order_id not in order_ids:
            order_ids.append(order_id)

    return {
        "pnl_source": PNL_SOURCE_EXCHANGE_FILLS,
        "exit_price": notional / total_qty,
        "exit_quantity": total_qty,
        "realized_pnl": realized,
        "commission_by_asset": commission_by_asset,
        "exit_time": datetime.fromtimestamp(exit_ms / 1000, tz=UTC),
        "exit_order_ids": order_ids,
        "fills": summaries,
    }


def _quantize_quantity(value: Decimal, member: dict[str, Any]) -> Decimal:
    """Round a quantity to the member's ``step_size``, else to 8 decimal places (#863)."""
    step = _dec(member.get("step_size"))
    unit = step if step is not None and step > 0 else Decimal("1E-8")
    rounded = (value / unit).quantize(Decimal("1"), rounding=ROUND_HALF_UP) * unit
    return value if rounded == value else rounded  # keep the recorded scale when exact


def _entry_fill_quantity(
    member: dict[str, Any], trades: list[dict[str, Any]]
) -> Decimal | None:
    """Quantity the exchange filled for the member's own entry order, or None if not provable.

    Only the opening-side fills of that exact order id count. No order id, or no fill found, gives
    None, so the caller keeps the recorded quantity (#927).
    """
    order_id = str(member.get("entry_order_id") or "")
    side = str(member.get("side", "")).upper()
    opening_side = "BUY" if side == "LONG" else "SELL"
    if not order_id or side not in _CLOSING_SIDE:
        return None
    total = Decimal("0")
    found = False
    for trade in trades:
        if not isinstance(trade, dict) or str(trade.get("orderId")) != order_id:
            continue
        if str(trade.get("side", "")).upper() != opening_side:
            continue
        if str(trade.get("positionSide") or "BOTH").upper() not in ("BOTH", side):
            continue
        qty = _dec(trade.get("qty"))
        if qty is None or qty <= 0:
            return None
        total += qty
        found = True
    return total if found else None


# Σ own-entry gross of a shared close may differ from the exchange's realizedPnl by rounding only.
SHARED_PNL_TOLERANCE_ABS = Decimal("0.0001")
SHARED_PNL_TOLERANCE_REL = Decimal("0.001")
# Entry prices are the order's reported fill, which differs from the exchange's own average entry by
# market-order slippage (20-31 bps measured on 4 live groups, #831). The split may differ from the
# exchange's realizedPnl by this share of the group's entry notional; the residual is spread by quantity
# so the booked rows still sum to the exchange. shortcut: fixed bound, replace with the entry fills' own average.
SHARED_PNL_TOLERANCE_NOTIONAL = Decimal("0.005")


def attribute_shared_closing_fills(
    position: dict[str, Any],
    trades: list[dict[str, Any]],
    group: list[dict[str, Any]],
    known_positions: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """Split the fills that closed a shared exchange position pro rata by remaining quantity (#831).

    ``group`` is every strategy position on the symbol and side, all closed in the same
    pass, so the exchange position on that side is gone. Something is booked only when all of
    this holds; anything else stays unattributed with the reason:

    - no member was booked already when the fills come from several orders (``shared_several_orders``);
    - every member was open before the first closing fill (``shared_not_concurrent``): a
      position that closed before another opened would otherwise get a blended exit;
    - the closing-side fills since then, minus every known position's entry orders on the
      symbol, add up exactly to the group's remaining quantity (``shared_quantity_mismatch``);
    - each member's gross from its own entry price at the fills' volume-weighted exit sums to
      the fills' own ``realizedPnl`` within rounding (``shared_pnl_mismatch``), so the split
      never disagrees with the exchange.

    Each position then gets the VWAP exit, gross P&L from its own entry price and its quantity
    share of the commission. Its record lists the order ids, not the group's fill amounts, so
    summing records never counts a fill twice.
    """
    spid = str(position.get("strategy_position_id"))
    side = str(position.get("side", "")).upper()
    symbol = position.get("symbol")
    members = sorted(str(m.get("strategy_position_id")) for m in group)
    refused: dict[str, Any] = {
        "pnl_source": PNL_SOURCE_UNATTRIBUTED,
        "sharing_positions": members,
    }
    opens = [position_open_ms(m) for m in group]
    if any(o is None for o in opens):
        return {**refused, "reason": "shared_entry_time_unknown"}
    open_times = [o for o in opens if o is not None]
    entry_orders = {
        str(m.get("entry_order_id"))
        for m in [*group, *(known_positions or [])]
        if m.get("entry_order_id") and m.get("symbol") in (None, symbol)
    }
    earliest = {"symbol": symbol, "side": side, "entry_time": min(open_times)}
    candidates = [
        t
        for t in closing_fill_candidates(earliest, trades)
        if str(t.get("orderId")) not in entry_orders
    ]
    if candidates:
        # An older, already booked closing fill inside the look-back window is not part of this
        # flattening: only the order of the last closing fill may start before the last member
        # opened (the same rule _join_closed_members uses). A split flattening still fails the
        # quantity check below.
        flattening_order = str(candidates[-1].get("orderId"))
        last_open = max(open_times)
        opening_side = "BUY" if side == "LONG" else "SELL"
        members_known = all(m.get("entry_order_id") for m in group)

        used_openers: set[int] = set()

        def _foreign_cycle(old: dict[str, Any]) -> bool:
            # The old fill is another position's own close only if an opening fill of the same
            # size, from an order that is no known entry, precedes it, and each such opener
            # justifies one old fill only. Without that proof it may be a member's early close,
            # and the concurrency check below must see it.
            old_ms = _to_ms(old.get("time")) or 0
            # A single member open before the old fill makes its early close the natural reading
            # (fills alone cannot tell it from a foreign cycle). shortcut: with two or more
            # earlier members the foreign cycle is accepted, as in the live BTC SHORT group.
            if not members_known or sum(1 for o in open_times if o < old_ms) < 2:
                return False
            for t in trades:
                if (
                    isinstance(t, dict)
                    and id(t) not in used_openers
                    and str(t.get("side", "")).upper() == opening_side
                    and str(t.get("orderId")) not in entry_orders
                    and str(t.get("orderId")) != str(old.get("orderId"))
                    and min(open_times) <= (_to_ms(t.get("time")) or 0) < old_ms
                    and _dec(t.get("qty")) == _dec(old.get("qty"))
                ):
                    used_openers.add(id(t))
                    return True
            return False

        candidates = [
            t
            for t in candidates
            if str(t.get("orderId")) == flattening_order
            or (_to_ms(t.get("time")) or 0) >= last_open
            or not _foreign_cycle(t)
        ]
    summaries = [_fill_summary(t) for t in candidates]
    if not candidates:
        return {**refused, "reason": "shared_quantity_mismatch", "candidate_fills": []}
    # #1028: a booked member has its own order's price, so the average of several orders is wrong for the rest.
    # shortcut: refused, not split; leave the booked order's fills out once its row is proven to own them all.
    if (
        any(m.get("already_booked") for m in group)
        and len({str(t.get("orderId")) for t in candidates}) > 1
    ):
        return {
            **refused,
            "reason": "shared_several_orders",
            "candidate_fills": summaries,
        }
    first_fill = min(_to_ms(t.get("time")) or 0 for t in candidates)
    if first_fill < max(open_times):
        return {
            **refused,
            "reason": "shared_not_concurrent",
            "candidate_fills": summaries,
        }

    # #863: float residue (3e-17) must not break the exact group compare. Quantities are put on the
    # symbol step (a member's ``step_size``, else 8 places); a row that rounds to 0 is dust and
    # leaves the sum.
    raw_remaining = {
        str(m.get("strategy_position_id")): remaining_quantity(m) for m in group
    }
    remaining_by_member = {
        str(m.get("strategy_position_id")): _quantize_quantity(
            raw_remaining[str(m.get("strategy_position_id"))], m
        )
        for m in group
    }
    dust = {
        mid
        for mid, raw in raw_remaining.items()
        if raw > 0 and remaining_by_member[mid] == 0
    }
    group_remaining = sum(remaining_by_member.values(), Decimal("0"))
    total_qty = sum((_dec(t["qty"]) or Decimal("0")) for t in candidates)
    if total_qty != group_remaining and group_remaining > 0:
        # The stream can book one partial fill's quantity for an order that filled in several
        # trades (#927). A never-reduced member's own entry order, read back from the exchange's
        # fills, proves its real quantity; the group is then re-checked against the closing fills.
        for m in group:
            mid = str(m.get("strategy_position_id"))
            filled = _entry_fill_quantity(m, trades)
            if (
                filled is not None
                # Explicit zero only: an unknown or non-zero exit quantity may be a partial close,
                # whose remainder the entry fills would wrongly inflate (#927).
                and _dec(m.get("exit_quantity")) == 0
                and filled > remaining_by_member[mid]
            ):
                remaining_by_member[mid] = filled
        group_remaining = sum(remaining_by_member.values(), Decimal("0"))
    if total_qty != group_remaining or group_remaining <= 0:
        return {
            **refused,
            "reason": "shared_quantity_mismatch",
            "remaining_quantity": str(group_remaining),
            "closing_quantity": str(total_qty),
            "candidate_fills": summaries,
        }
    entries = [
        _dec(m.get("entry_price"))
        for m in group
        if str(m.get("strategy_position_id")) not in dust
    ]
    own_remaining = remaining_by_member.get(spid, remaining_quantity(position))
    if any(e is None or e <= 0 for e in entries) or (
        own_remaining <= 0 and spid not in dust
    ):
        return {
            **refused,
            "reason": "shared_entry_unknown",
            "candidate_fills": summaries,
        }

    exit_price = (
        sum(
            (
                (_dec(t["price"]) or Decimal("0")) * (_dec(t["qty"]) or Decimal("0"))
                for t in candidates
            ),
            Decimal("0"),
        )
        / total_qty
    )
    direction = Decimal("1") if side == "LONG" else Decimal("-1")
    group_gross = sum(
        (
            (exit_price - (_dec(m.get("entry_price")) or Decimal("0")))
            * remaining_by_member[str(m.get("strategy_position_id"))]
            * direction
            for m in group
        ),
        Decimal("0"),
    )
    exchange_values = [_dec(t.get("realizedPnl")) for t in candidates]
    if any(v is None for v in exchange_values):
        return {
            **refused,
            "reason": "shared_pnl_mismatch",
            "candidate_fills": summaries,
        }
    exchange_gross = sum((v for v in exchange_values if v is not None), Decimal("0"))
    group_notional = sum(
        (
            (_dec(m.get("entry_price")) or Decimal("0"))
            * remaining_by_member[str(m.get("strategy_position_id"))]
            for m in group
        ),
        Decimal("0"),
    )
    tolerance = max(
        SHARED_PNL_TOLERANCE_ABS,
        abs(exchange_gross) * SHARED_PNL_TOLERANCE_REL,
        group_notional * SHARED_PNL_TOLERANCE_NOTIONAL,
    )
    if abs(group_gross - exchange_gross) > tolerance:
        logger.warning(
            "SHARED_EXCHANGE_CLOSE_REFUSED %s/%s group=%s own_entry_gross=%s exchange_gross=%s",
            symbol,
            side,
            members,
            group_gross,
            exchange_gross,
        )
        return {
            **refused,
            "reason": "shared_pnl_mismatch",
            "group_gross": str(group_gross),
            "exchange_gross": str(exchange_gross),
            "candidate_fills": summaries,
        }

    residual = exchange_gross - group_gross
    if spid in dust:
        # No quantity left to attribute: no P&L, and no price made up (the fills' own exit price).
        logger.info(
            "SHARED_EXCHANGE_CLOSE_DUST %s/%s spid=%s dust_quantity=%s group=%s",
            symbol,
            side,
            spid,
            raw_remaining[spid],
            members,
        )
        return {
            "pnl_source": PNL_SOURCE_EXCHANGE_FILLS,
            "reason": "dust_residual",
            "sharing_positions": [m for m in members if m != spid],
            "exit_price": exit_price,
            "exit_quantity": raw_remaining[spid],
            "realized_pnl": Decimal("0"),
            "commission_by_asset": {},
            "exit_time": datetime.fromtimestamp(
                max(_to_ms(t.get("time")) or 0 for t in candidates) / 1000, tz=UTC
            ),
            "exit_order_ids": list(
                dict.fromkeys(str(t.get("orderId")) for t in candidates)
            ),
            "fills": [],
        }
    share = own_remaining / total_qty
    own_entry = _dec(position.get("entry_price")) or Decimal("0")
    commission_by_asset: dict[str, Decimal] = {}
    for trade in candidates:
        amount = _dec(trade.get("commission"))
        if amount is None:
            continue
        asset = str(trade.get("commissionAsset") or "UNKNOWN")
        commission_by_asset[asset] = (
            commission_by_asset.get(asset, Decimal("0")) + amount * share
        )
    exit_ms = max(_to_ms(t.get("time")) or 0 for t in candidates)
    order_ids: list[str] = []
    for trade in candidates:
        order_id = str(trade.get("orderId"))
        if order_id not in order_ids:
            order_ids.append(order_id)
    logger.info(
        "SHARED_EXCHANGE_CLOSE_ALLOCATED %s/%s spid=%s share=%s exit_price=%s "
        "own_entry_gross=%s exchange_gross=%s residual=%s group=%s",
        symbol,
        side,
        spid,
        share,
        exit_price,
        group_gross,
        exchange_gross,
        residual,
        members,
    )
    return {
        "pnl_source": PNL_SOURCE_EXCHANGE_FILLS,
        # The stored external-close record keeps ``reason`` and ``sharing_positions``.
        "reason": "pro_rata_shared",
        "sharing_positions": [m for m in members if m != spid],
        "exit_price": exit_price,
        "exit_quantity": own_remaining,
        # Own-entry gross, less this row's quantity share of the entry-price residual, so the rows sum
        # to the exchange's realizedPnl.
        "realized_pnl": (exit_price - own_entry) * own_remaining * direction
        - (group_gross - exchange_gross) * share,
        "commission_by_asset": commission_by_asset,
        "exit_time": datetime.fromtimestamp(exit_ms / 1000, tz=UTC),
        "exit_order_ids": order_ids,
        # Not the group's fill amounts: one row per member must not repeat them (review of #862).
        "fills": [],
    }


# (symbol, start_ms) -> the symbol's userTrades rows since start_ms.
FillsFetcher = Callable[[str, int], Awaitable[list[dict[str, Any]]]]


async def fetch_closure(
    fetcher: FillsFetcher | None,
    position: dict[str, Any],
    other_positions: list[dict[str, Any]],
    cache: dict[str, tuple[int, list[dict[str, Any]] | str]] | None = None,
    closing_group: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """Read the symbol's trades and attribute them: the one helper both reconcilers use.

    ``position`` needs ``symbol``, ``side``, ``entry_time`` and the quantities
    (``entry_quantity``/``exit_quantity``); ``strategy_position_id`` is its id for the
    shared-position check. ``cache`` keeps one read per symbol within a pass: a read
    from an earlier start covers every later position on that symbol.
    """
    open_ms = position_open_ms(position)
    if open_ms is None:
        return missing_closure("entry_time_unknown")
    symbol = str(position.get("symbol") or "")
    if not symbol:
        return missing_closure("symbol_unknown")
    if fetcher is None:
        return missing_closure("fetcher_unavailable")

    cached = cache.get(symbol) if cache is not None else None
    if cached is not None and cached[0] <= open_ms:
        trades: list[dict[str, Any]] | str = cached[1]
    else:
        try:
            fetched = await fetcher(symbol, open_ms)
            trades = fetched if isinstance(fetched, list) else "fetch_failed"
        except Exception as exc:
            logger.warning(
                "external close: userTrades read failed for %s since %s: %s",
                symbol,
                open_ms,
                exc,
            )
            trades = "fetch_failed"
        if cache is not None:
            cache[symbol] = (open_ms, trades)
    if isinstance(trades, str):
        return missing_closure(trades)
    return attribute_closing_fills(position, trades, other_positions, closing_group)


def net_realized_pnl(
    closure: dict[str, Any], entry_fee_share: Decimal = Decimal("0")
) -> Decimal | None:
    """Realized P&L net of fees, the meaning every other close uses (gross minus commission).

    ``None`` when the closure has no exchange P&L, or when a commission is charged in
    an asset other than USDT (it can't be netted without inventing a conversion).
    """
    if closure.get("pnl_source") != PNL_SOURCE_EXCHANGE_FILLS:
        return None
    commission = closure.get("commission_by_asset") or {}
    if set(commission) - {"USDT"}:
        return None
    usdt = _dec(commission.get("USDT")) or Decimal("0")
    gross = _dec(closure.get("realized_pnl")) or Decimal("0")
    return gross - usdt - entry_fee_share
