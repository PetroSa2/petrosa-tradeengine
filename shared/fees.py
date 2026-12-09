"""Fee helpers shared by the P&L booking paths."""

import logging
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
