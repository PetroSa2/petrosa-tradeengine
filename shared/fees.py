"""Fee helpers shared by the P&L booking paths."""

import logging
import math
from decimal import Decimal
from typing import Any

logger = logging.getLogger(__name__)

# shortcut: only USDT-denominated fees are counted; BNB and other assets are
# skipped with a warning. Upgrade by converting with the fill's asset price.
_COST_ASSET = "USDT"


def fee_cost_usdt(amount: Any, asset: str | None, context: str = "") -> Decimal:
    """Return a fee as a non-negative USDT cost, or 0 for a non-USDT asset."""
    if amount is None:
        return Decimal("0")
    if asset and str(asset).upper() != _COST_ASSET:
        logger.warning(
            "Skipping non-%s fee in P&L (%s %s) %s", _COST_ASSET, amount, asset, context
        )
        return Decimal("0")
    return abs(Decimal(str(amount)))


def fills_fee_problem(fills: Any, quantity: Any) -> str | None:
    """Why the summed commission of ``fills`` is not the fee of ``quantity`` (#1022), or None when it is.

    More than ``quantity`` is a problem too: a fill landed between the order read and the trades read (#1015).
    Every number is checked before the sum, because no comparison with NaN is ever true.
    """
    try:
        wanted = float(quantity)
        sizes = [float(f["qty"]) for f in fills]
    except (KeyError, OverflowError, TypeError, ValueError):
        return "quantity unreadable"
    if not all(math.isfinite(n) and n > 0 for n in (wanted, *sizes)):
        return "quantity unreadable"
    tolerance = wanted * 1e-9 + 1e-12
    if sum(sizes) > wanted + tolerance:
        return "trades exceed the executed quantity"
    if sum(sizes) < wanted - tolerance:
        return "trades do not cover the executed quantity"
    try:
        fees = [float(f["commission"]) for f in fills]
        # finite fees can still add up to infinity
        readable = all(math.isfinite(n) for n in (*fees, sum(fees)))
    except (KeyError, OverflowError, TypeError, ValueError):
        readable = False
    if not readable:
        return "a trade has no readable commission"
    assets = {str(f.get("commissionAsset") or "") for f in fills}
    if len(assets) != 1 or "" in assets:
        return "trades have no single commission asset"
    return None
