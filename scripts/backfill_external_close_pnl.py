#!/usr/bin/env python3
"""One-shot backfill of exchange P&L for rows the reconciler closed without a price (#927).

Input is two JSON files exported beforehand from read-only GETs: the closed position rows
(``--rows``) and the symbols' Binance userTrades since the earliest entry (``--trades``). The script never calls the exchange. The daily P&L is moved only by the
delta of the rows it corrects (new net minus the contribution the row already recorded), compare-and-set.

Dry run (the default) prints a manifest and the before/after totals, preflights every call with
``dry_run=true`` and writes nothing.
``--apply`` writes through data-manager's audited routes (dm#1050), and only together with
``--owner-approved``: first every closed-row P&L correction, then one past-day daily_pnl
adjustment per UTC day. Both phases are preflighted with ``dry_run=true`` before any write. A row is patched only when its closing fills are proven by the same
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
        booked = [r for r in cluster if _dec(r.get("pnl")) not in (None, Decimal("0"))]
        if booked or _closing_orders(positions, trades) > 1:
            # The fills since entry would mix earlier partial exits with the final close, and
            # replacing or spreading that lifetime P&L is wrong. Only rows with no booked P&L
            # that were closed by one exit order are provably the final close (#927).
            manifest.extend(
                {
                    "position_id": str(r.get("position_id")),
                    "status": "skipped",
                    "reason": "prior_pnl_booked"
                    if booked
                    else "multiple_closing_orders",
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
                    "exit_time": row.get("exit_time"),
                    "before": {
                        "exit_price": row.get("exit_price"),
                        "pnl": row.get("pnl"),
                        "pnl_after_fees": row.get("pnl_after_fees"),
                        "pnl_unknown": bool(row.get("pnl_unknown")),
                    },
                    "patch": _patch(closure, spid),
                }
            )
    return manifest


def summarize(manifest: list[dict[str, Any]]) -> dict[str, Any]:
    matched = [m for m in manifest if m["status"] == "matched"]
    return {
        "rows": len(manifest),
        "matched": len(matched),
        "skipped": len(manifest) - len(matched),
        "pnl_before": sum(float(m["before"]["pnl"] or 0) for m in matched),
        "pnl_after": sum(m["patch"]["pnl"] for m in matched),
    }


def _correction_call(entry: dict[str, Any]) -> tuple[str, dict[str, Any]]:
    patch = entry["patch"]
    keys = (
        "exit_price",
        "pnl",
        "pnl_after_fees",
        "final_commission",
        "fee_status",
        "fee_asset",
    )
    body = {k: patch[k] for k in keys if patch.get(k) is not None}
    body["correction_source"] = MARKER
    body["evidence"] = {
        "trade_id": patch["trade_id"],
        "backfill_source": patch["backfill_source"],
    }
    return f"/api/v1/trading/positions/{entry['position_id']}/pnl-correction", body


def _utc_day(entry: dict[str, Any], fallback: str) -> str:
    ms = _to_ms(entry.get("exit_time"))
    if ms is None:
        return fallback
    return datetime.fromtimestamp(ms / 1000, UTC).date().isoformat()


def plan_daily_deltas(
    manifest: list[dict[str, Any]], fallback_day: str, today: str
) -> dict[str, dict[str, Any]]:
    """Per UTC day: delta = new net minus the contribution already recorded (0 if P&L unknown).

    Aborts when a new net is unknown or a day is not strictly before the current UTC day.
    """
    days: dict[str, dict[str, Any]] = {}
    for entry in manifest:
        if entry["status"] != "matched":
            continue
        net = entry["patch"].get("pnl_after_fees")
        if net is None:
            raise ValueError(f"new net P&L unknown for {entry['position_id']}")
        day = _utc_day(entry, fallback_day)
        if day >= today:
            raise ValueError(f"{day} is not before the current UTC day {today}")
        before = entry["before"]
        if before.get("pnl_unknown"):
            old = Decimal("0")
        else:
            old = _dec(before.get("pnl_after_fees", before.get("pnl"))) or Decimal("0")
        item = days.setdefault(day, {"delta": Decimal("0"), "rows": []})
        item["delta"] += Decimal(str(net)) - old
        item["rows"].append(str(entry["position_id"]))
    return days


async def _call(client: Any, method: str, path: str, **kw: Any) -> Any:
    """One data-manager call that raises on any non-2xx, whichever client style is passed.

    The shipped wrapper already raises ``APIError``; a raw httpx-style response is checked
    here too, so a rejected correction can never be followed by a daily adjustment.
    """
    result = await client.request(method, path, **kw)
    status = getattr(result, "status_code", None)
    if isinstance(status, int) and not 200 <= status < 300:
        raise RuntimeError(f"data-manager {method} {path} returned {status}")
    json_method = getattr(result, "json", None)
    return json_method() if callable(json_method) else result


async def run_corrections(
    manifest: list[dict[str, Any]],
    client: Any,
    *,
    apply: bool,
    fallback_day: str,
    today: str | None = None,
) -> dict[str, Any]:
    """Preflight every call with dry_run=true; with ``apply`` then write corrections, then adjustments.

    ``client.request(method, path, json=..., params=...)`` is the data-manager client. Any error,
    including a 409, propagates and stops the run. shortcut: a re-run after a partly applied
    adjustment fails 409 on a changed expected_current; resolve it by hand, then re-run.
    """
    today = today or datetime.now(UTC).date().isoformat()
    days = plan_daily_deltas(manifest, fallback_day, today)
    matched = [e for e in manifest if e["status"] == "matched"]
    calls = [_correction_call(e) for e in matched]
    for path, body in calls:
        await _call(client, "POST", path, json=body, params={"dry_run": "true"})
    adjustments = []
    for day in sorted(days):
        row = await _call(client, "GET", f"/api/v1/trading/daily-pnl/{day}")
        current = float(row["daily_pnl"])
        adjustments.append(
            (
                f"/api/v1/trading/daily-pnl/{day}/adjustment",
                {
                    "adjustment_id": f"{MARKER}:{day}",
                    "delta": float(days[day]["delta"]),
                    "expected_current": current,
                    "reason": f"{MARKER}: exchange P&L for rows closed without a price (#927)",
                    "evidence": {
                        "backfill_source": MARKER,
                        "position_ids": sorted(days[day]["rows"]),
                    },
                },
            )
        )
    for path, body in adjustments:
        await _call(client, "POST", path, json=body, params={"dry_run": "true"})
    if apply:
        for path, body in calls:
            await _call(client, "POST", path, json=body)
        for path, body in adjustments:
            await _call(client, "POST", path, json=body)
    return {
        "corrections": len(calls),
        "adjustments": [{"path": p, "delta": b["delta"]} for p, b in adjustments],
    }


async def run_against_data_manager(
    manifest: list[dict[str, Any]], *, apply: bool, fallback_day: str
) -> dict[str, Any]:
    from shared.trading_store_client import TradingStoreClient

    store = TradingStoreClient()
    await store.connect()
    try:
        return await run_corrections(
            manifest,
            store.data_manager_client._client,
            apply=apply,
            fallback_day=fallback_day,
        )
    finally:
        await store.disconnect()


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--date", required=True, help="UTC day, YYYY-MM-DD")
    parser.add_argument("--rows", required=True, help="JSON list of closed rows")
    parser.add_argument("--trades", required=True, help="JSON list of userTrades")
    parser.add_argument("--apply", action="store_true", help="write (default: dry run)")
    parser.add_argument("--owner-approved", action="store_true")
    args = parser.parse_args(argv)
    if args.apply and not args.owner_approved:
        print("refusing --apply without --owner-approved", file=sys.stderr)
        return 2
    rows = json.loads(Path(args.rows).read_text())
    trades = json.loads(Path(args.trades).read_text())
    manifest = plan_backfill(rows, trades)
    print(
        json.dumps(
            {
                "mode": "apply" if args.apply else "dry-run",
                "date": args.date,
                "summary": summarize(manifest),
                "manifest": manifest,
            },
            indent=2,
            default=str,
        )
    )
    try:
        result = asyncio.run(
            run_against_data_manager(manifest, apply=args.apply, fallback_day=args.date)
        )
    except Exception as exc:  # a 409 or any error stops the run
        print(f"stopped: {exc}", file=sys.stderr)
        return 1
    print(json.dumps({"calls": result}, indent=2))
    return 0


if __name__ == "__main__":
    sys.exit(main())
