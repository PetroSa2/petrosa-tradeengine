#!/usr/bin/env python3
"""One-shot backfill of exchange P&L for rows the reconciler closed without a price (#927).

Input is two JSON files exported beforehand from read-only GETs: the closed position rows
(``--rows``) and the symbols' Binance userTrades since the earliest entry (``--trades``). The global daily P&L is touched only when ``--daily-trades`` (every symbol's trades for the day) is given. The
script itself never calls the exchange or data-manager in a dry run.

Dry run (the default) prints a manifest and the before/after totals and writes nothing.
``--apply`` writes through the trading store, and only together with
``--owner-approved``. A row is patched only when its closing fills are proven by the same
guards the live reconciler uses; anything else is left untouched and listed with a reason.
Re-running is safe: a row that already carries a price and known P&L, or this tool's marker, is
skipped.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import re
import sys
from collections import defaultdict
from datetime import UTC, datetime
from decimal import Decimal
from pathlib import Path
from typing import Any

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from tradeengine.external_close_fills import (  # noqa: E402
    PNL_SOURCE_EXCHANGE_FILLS,
    _dec,
    _to_ms,
    attribute_closing_fills,
    closing_fill_candidates,
    net_realized_pnl,
)

MARKER = "backfill_927"


def _is_candidate(row: dict[str, Any]) -> bool:
    if row.get("backfill_source") == MARKER:
        return False
    no_price = row.get("exit_price") in (None, 0, "")
    return row.get("status") == "closed" and (
        bool(row.get("pnl_unknown")) or no_price or row.get("pnl") is None
    )


def _as_position(row: dict[str, Any]) -> dict[str, Any]:
    qty = row.get("entry_quantity", row.get("original_quantity"))
    return {
        "strategy_position_id": str(row.get("position_id")),
        "symbol": row.get("symbol"),
        "side": str(row.get("position_side", "")).upper(),
        "entry_time": row.get("entry_time"),
        "entry_quantity": qty,
        "exit_quantity": 0,
        "entry_price": row.get("entry_price", row.get("avg_price")),
        "entry_order_id": row.get("entry_order_id") or row.get("order_id"),
    }


_STAMP = re.compile(
    r"^reconcile-(?P<symbol>[A-Z0-9]+)-(?P<side>LONG|SHORT)-.+-(?P<stamp>\d+)$"
)


def _close_event(row: dict[str, Any]) -> tuple[Any, ...]:
    """The proven close event of a row: the reconcile pass whose stamp is in its exit order id.

    Rows closed by one pass share symbol, side and stamp. A row whose exit order id has no
    stamp is its own event, so it is never pooled with another row on timing alone (#927).
    """
    side = str(row.get("position_side", "")).upper()
    match = _STAMP.match(str(row.get("exit_order_id") or ""))
    if match and match["symbol"] == row.get("symbol") and match["side"] == side:
        return (row.get("symbol"), side, match["stamp"])
    return (row.get("symbol"), side, "row", str(row.get("position_id")))


def _clusters(rows: list[dict[str, Any]]) -> list[list[dict[str, Any]]]:
    by_event: dict[tuple[Any, ...], list[dict[str, Any]]] = defaultdict(list)
    for row in rows:
        by_event[_close_event(row)].append(row)
    return list(by_event.values())


def _concurrent_others(
    cluster: list[dict[str, Any]], all_rows: list[dict[str, Any]]
) -> list[dict[str, Any]]:
    """Rows on the same symbol and side that were still open when the cluster closed."""
    ids = {str(r.get("position_id")) for r in cluster}
    symbol = cluster[0].get("symbol")
    side = str(cluster[0].get("position_side", "")).upper()
    closed_at = min(_to_ms(r.get("exit_time")) or 0 for r in cluster)
    others = []
    for row in all_rows:
        if str(row.get("position_id")) in ids or row.get("symbol") != symbol:
            continue
        if str(row.get("position_side", "")).upper() != side:
            continue
        opened = _to_ms(row.get("entry_time"))
        ended = _to_ms(row.get("exit_time"))
        if opened is not None and opened >= closed_at:
            continue
        if ended is not None and ended < closed_at:
            continue
        others.append(row)
    return others


def _patch(closure: dict[str, Any], spid: str) -> dict[str, Any]:
    gross = _dec(closure["realized_pnl"]) or Decimal("0")
    commission = closure.get("commission_by_asset") or {}
    net = net_realized_pnl(closure)
    patch: dict[str, Any] = {
        "exit_price": float(closure["exit_price"]),
        "pnl": float(gross),
        "pnl_after_fees": None if net is None else float(net),
        "pnl_unknown": False,
        "fee_status": "known" if set(commission) == {"USDT"} else "unknown",
        "fee_asset": ",".join(sorted(commission)) or None,
        "trade_id": f"{MARKER}:{spid}:"
        + ",".join(map(str, closure.get("exit_order_ids") or [])),
        "backfill_source": MARKER,
    }
    if set(commission) == {"USDT"}:
        patch["final_commission"] = float(commission["USDT"])
    return patch


def _closing_orders(
    positions: list[dict[str, Any]], trades: list[dict[str, Any]]
) -> int:
    """Number of distinct exit orders among the group's closing fills since its first entry."""
    first = positions[0]
    earliest = {
        "symbol": first["symbol"],
        "side": first["side"],
        "entry_time": min(_to_ms(p.get("entry_time")) or 0 for p in positions),
    }
    entry_orders = {str(p.get("entry_order_id")) for p in positions}
    return len(
        {
            str(t.get("orderId"))
            for t in closing_fill_candidates(earliest, trades)
            if str(t.get("orderId")) not in entry_orders
        }
    )


def plan_backfill(
    rows: list[dict[str, Any]], trades: list[dict[str, Any]]
) -> list[dict[str, Any]]:
    """Manifest entries, one per candidate row: ``matched`` with a patch, or ``skipped`` with why."""
    manifest: list[dict[str, Any]] = []
    for row in rows:
        if not _is_candidate(row) and row.get("backfill_source") == MARKER:
            manifest.append(
                {
                    "position_id": row.get("position_id"),
                    "status": "skipped",
                    "reason": "already_backfilled",
                }
            )
    candidates = [r for r in rows if _is_candidate(r)]
    for cluster in _clusters(candidates):
        positions = [_as_position(r) for r in cluster]
        others = [_as_position(r) for r in _concurrent_others(cluster, rows)]
        if len(positions) > 1 and _closing_orders(positions, trades) > 1:
            # The fills since entry would mix earlier partial exits with the final shared
            # close, and spreading that lifetime P&L by quantity is wrong. Only a group closed
            # by one exit order is provably the final close (#927).
            manifest.extend(
                {
                    "position_id": str(r.get("position_id")),
                    "status": "skipped",
                    "reason": "multiple_closing_orders",
                }
                for r in cluster
            )
            continue
        for row, position in zip(cluster, positions, strict=True):
            # Another position open on the same symbol and side shares the fills unless it
            # closed in this same event, in which case the group is split under the guards.
            closure = attribute_closing_fills(
                position,
                trades,
                [*positions, *others],
                closing_group=positions if len(positions) > 1 and not others else None,
            )
            spid = str(row.get("position_id"))
            if closure.get("pnl_source") != PNL_SOURCE_EXCHANGE_FILLS:
                manifest.append(
                    {
                        "position_id": spid,
                        "status": "skipped",
                        "reason": closure.get("reason") or closure.get("pnl_source"),
                    }
                )
                continue
            manifest.append(
                {
                    "position_id": spid,
                    "symbol": row.get("symbol"),
                    "status": "matched",
                    "before": {
                        "exit_price": row.get("exit_price"),
                        "pnl": row.get("pnl"),
                    },
                    "patch": _patch(closure, spid),
                }
            )
    return manifest


def day_total(trades: list[dict[str, Any]], day: str) -> Decimal:
    """Σ realizedPnl minus USDT commission over the trades of one UTC day."""
    total = Decimal("0")
    for trade in trades:
        ms = _to_ms(trade.get("time"))
        if ms is None:
            continue
        if datetime.fromtimestamp(ms / 1000, tz=UTC).date().isoformat() != day:
            continue
        total += _dec(trade.get("realizedPnl")) or Decimal("0")
        if str(trade.get("commissionAsset") or "USDT") == "USDT":
            total -= _dec(trade.get("commission")) or Decimal("0")
    return total


def summarize(manifest: list[dict[str, Any]]) -> dict[str, Any]:
    matched = [m for m in manifest if m["status"] == "matched"]
    return {
        "rows": len(manifest),
        "matched": len(matched),
        "skipped": len(manifest) - len(matched),
        "pnl_before": sum(float(m["before"]["pnl"] or 0) for m in matched),
        "pnl_after": sum(m["patch"]["pnl"] for m in matched),
    }


async def apply_manifest(
    manifest: list[dict[str, Any]], day: str, daily_value: float | None
) -> None:
    from shared.trading_store_client import TradingStoreClient

    store = TradingStoreClient()
    await store.connect()
    try:
        for entry in manifest:
            if entry["status"] != "matched":
                continue
            result = await store.update_position(entry["position_id"], entry["patch"])
            if getattr(result, "ok", True) is False:
                raise RuntimeError(f"patch failed for {entry['position_id']}")
        if daily_value is not None:
            await store.update_daily_pnl(day, daily_value)
    finally:
        await store.disconnect()


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--date", required=True, help="UTC day, YYYY-MM-DD")
    parser.add_argument("--rows", required=True, help="JSON list of closed rows")
    parser.add_argument("--trades", required=True, help="JSON list of userTrades")
    parser.add_argument(
        "--daily-trades",
        help="JSON list of every symbol's userTrades for the day; without it the global "
        "daily P&L is neither computed nor written",
    )
    parser.add_argument("--apply", action="store_true", help="write (default: dry run)")
    parser.add_argument("--owner-approved", action="store_true")
    args = parser.parse_args(argv)
    if args.apply and not args.owner_approved:
        print("refusing --apply without --owner-approved", file=sys.stderr)
        return 2
    rows = json.loads(Path(args.rows).read_text())
    trades = json.loads(Path(args.trades).read_text())
    manifest = plan_backfill(rows, trades)
    total: Decimal | None = None
    if args.daily_trades:
        daily = json.loads(Path(args.daily_trades).read_text())
        missing = {str(r.get("symbol")) for r in rows} - {
            str(t.get("symbol")) for t in daily
        }
        if missing:
            print(f"daily trades lack symbols {sorted(missing)}", file=sys.stderr)
            return 2
        total = day_total(daily, args.date)
    print(
        json.dumps(
            {
                "mode": "apply" if args.apply else "dry-run",
                "date": args.date,
                "summary": summarize(manifest),
                "daily_pnl_after": None if total is None else float(total),
                "manifest": manifest,
            },
            indent=2,
            default=str,
        )
    )
    if args.apply:
        asyncio.run(
            apply_manifest(manifest, args.date, None if total is None else float(total))
        )
    return 0


if __name__ == "__main__":
    sys.exit(main())
