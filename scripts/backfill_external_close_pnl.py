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

#863: a cluster of more than one row with no other open row on the symbol and side is split by
the shared-close allocator (``attribute_shared_closing_fills``) with its own guards, all or
nothing: one refused member skips the whole cluster. The dry run prints, per cluster, the row
count, exchange order ids, the exchange realizedPnl, the fee, the allocated sum and the residual,
and per day the total adjustment (and, with ``--gap-before DAY=USD``, the expected tie-out gap).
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
    _entry_fill_quantity,
    _to_ms,
    attribute_closing_fills,
    attribute_shared_closing_fills,
    closing_fill_candidates,
    net_realized_pnl,
)

MARKER = "backfill_863"
# Markers of every run of this tool: rows they corrected are never candidates again.
DONE_MARKERS = {"backfill_927", MARKER}


def _is_candidate(row: dict[str, Any]) -> bool:
    if row.get("backfill_source") in DONE_MARKERS:
        return False
    no_price = row.get("exit_price") in (None, 0, "")
    return row.get("status") == "closed" and (
        bool(row.get("pnl_unknown")) or no_price or row.get("pnl") is None
    )


def _as_position(
    row: dict[str, Any], trades: list[dict[str, Any]] | None = None
) -> dict[str, Any]:
    """Position view of a row. With ``trades``, a row that records no entry quantity (the live
    rows closed by a reconcile pass have ``quantity`` 0 only) takes it from the exchange fills of
    its own entry order; ``None`` when those fills are not in the export (#863)."""
    qty = row.get("entry_quantity", row.get("original_quantity"))
    if (_dec(qty) or Decimal("0")) <= 0 and trades is not None:
        qty = _entry_fill_quantity(
            {
                "entry_order_id": row.get("entry_order_id") or row.get("order_id"),
                "side": str(row.get("position_side", "")).upper(),
            },
            trades,
        )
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


def _fills_until_exit(
    cluster: list[dict[str, Any]], trades: list[dict[str, Any]]
) -> list[dict[str, Any]]:
    """Fills at or before the group's latest exit_time (the reconcile stamp) (#863).

    shortcut: a row without a parsable exit_time leaves the fills unbounded, as before.
    """
    exits = [_to_ms(r.get("exit_time")) for r in cluster]
    if not exits or any(e is None for e in exits):
        return trades
    limit = max(e for e in exits if e is not None)
    return [t for t in trades if (_to_ms(t.get("time")) or 0) <= limit]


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


def _exchange_realized(
    trades: list[dict[str, Any]], order_ids: list[str], side: str
) -> Decimal:
    """Sum of realizedPnl over the closing-side fills of the given exit orders."""
    closing = "BUY" if side == "SHORT" else "SELL"
    return sum(
        (
            _dec(t.get("realizedPnl")) or Decimal("0")
            for t in trades
            if str(t.get("orderId")) in order_ids
            and str(t.get("side", "")).upper() == closing
        ),
        Decimal("0"),
    )


def _plan_shared(
    cluster: list[dict[str, Any]],
    positions: list[dict[str, Any]],
    others: list[dict[str, Any]],
    trades: list[dict[str, Any]],
    has_open_rows: bool,
) -> list[dict[str, Any]]:
    """One shared exit split over a cluster by the te#938 allocator, all rows or none (#863)."""

    def skip(reason: Any) -> list[dict[str, Any]]:
        return [
            {
                "position_id": str(r.get("position_id")),
                "status": "skipped",
                "reason": reason,
            }
            for r in cluster
        ]

    if not has_open_rows:
        # The same-side guard can only see rows in the export; none open means it proves nothing.
        return skip("no_open_rows_in_export")
    if any(_dec(p.get("entry_quantity")) in (None, Decimal("0")) for p in positions):
        return skip("entry_quantity_unproven")
    if others:
        # A same-side row still open shares the fills; nothing here proves its part.
        return skip("other_open_rows")
    closures = [
        attribute_shared_closing_fills(p, trades, positions, positions)
        for p in positions
    ]
    for closure in closures:
        if closure.get("pnl_source") != PNL_SOURCE_EXCHANGE_FILLS:
            return skip(closure.get("reason") or closure.get("pnl_source"))
    order_ids = [str(i) for i in closures[0].get("exit_order_ids") or []]
    side = positions[0]["side"]
    realized = _exchange_realized(trades, order_ids, side)
    key = "|".join(map(str, _close_event(cluster[0])))
    entries = []
    for row, closure in zip(cluster, closures, strict=True):
        spid = str(row.get("position_id"))
        entries.append(
            {
                "position_id": spid,
                "symbol": row.get("symbol"),
                "status": "matched",
                "cluster": key,
                "exchange_order_ids": order_ids,
                "exchange_realized_pnl": float(realized),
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
    return entries


def plan_backfill(
    rows: list[dict[str, Any]],
    trades: list[dict[str, Any]],
    *,
    require_open_rows: bool = False,
) -> list[dict[str, Any]]:
    """Manifest entries, one per candidate row: ``matched`` with a patch, or ``skipped`` with why.

    ``require_open_rows`` (always on from the command line) refuses a shared cluster when
    ``rows`` holds no open row, since the same-side guard can only see exported rows (#863).
    """
    manifest: list[dict[str, Any]] = []
    all_trades = trades
    for row in rows:
        if not _is_candidate(row) and row.get("backfill_source") in DONE_MARKERS:
            manifest.append(
                {
                    "position_id": row.get("position_id"),
                    "status": "skipped",
                    "reason": "already_backfilled",
                }
            )
    candidates = [r for r in rows if _is_candidate(r)]
    has_open_rows = not require_open_rows or any(
        r.get("status") == "open" for r in rows
    )
    for cluster in _clusters(candidates):
        # #863: a fill after the group closed cannot be its close (a later cluster's order).
        trades = _fills_until_exit(cluster, all_trades)
        positions = [
            _as_position(r, trades if len(cluster) > 1 else None) for r in cluster
        ]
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
        if len(cluster) > 1:
            manifest.extend(
                _plan_shared(cluster, positions, others, trades, has_open_rows)
            )
            continue
        for row, position in zip(cluster, positions, strict=True):
            # Another position open on the same symbol and side shares the fills unless it
            # closed in this same event, in which case the group is split under the guards.
            closure = attribute_closing_fills(
                position,
                trades,
                [*positions, *others],
                closing_group=None,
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


def cluster_report(
    manifest: list[dict[str, Any]], fallback_day: str
) -> list[dict[str, Any]]:
    """Per shared cluster: rows, exchange order ids, realizedPnl, fee, allocated sum, residual."""
    out: dict[str, dict[str, Any]] = {}
    for e in manifest:
        if e["status"] != "matched" or "cluster" not in e:
            continue
        c = out.setdefault(
            e["cluster"],
            {
                "cluster": e["cluster"],
                "day": _utc_day(e, fallback_day),
                "rows": 0,
                "exchange_order_ids": e["exchange_order_ids"],
                "exchange_realized_pnl": e["exchange_realized_pnl"],
                "fee": 0.0,
                "allocated_sum": 0.0,
            },
        )
        c["rows"] += 1
        c["fee"] += e["patch"].get("final_commission", 0.0)
        c["allocated_sum"] += e["patch"]["pnl"]
    for c in out.values():
        c["residual"] = round(c["exchange_realized_pnl"] - c["allocated_sum"], 8)
    return list(out.values())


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
    body["correction_source"] = patch.get("backfill_source", MARKER)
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
    # The audit id carries the marker the manifest was planned with (a te#927 manifest keeps its own).
    marker = matched[0]["patch"].get("backfill_source", MARKER) if matched else MARKER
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
                    "adjustment_id": f"{marker}:{day}",
                    "delta": float(days[day]["delta"]),
                    "expected_current": current,
                    "reason": f"{marker}: exchange P&L for rows closed without a price",
                    "evidence": {
                        "backfill_source": marker,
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
    parser.add_argument(
        "--rows",
        required=True,
        help=(
            "JSON list of position rows: the closed rows to repair AND the open rows on the "
            "same symbols (the same-side guard sees only these; a shared cluster is refused "
            "when the export holds no open row)"
        ),
    )
    parser.add_argument("--trades", required=True, help="JSON list of userTrades")
    parser.add_argument("--apply", action="store_true", help="write (default: dry run)")
    parser.add_argument("--owner-approved", action="store_true")
    parser.add_argument(
        "--gap-before",
        action="append",
        default=[],
        metavar="DAY=USD",
        help="ledger minus exchange tie-out gap of a UTC day; prints the expected gap after apply",
    )
    args = parser.parse_args(argv)
    if args.apply and not args.owner_approved:
        print("refusing --apply without --owner-approved", file=sys.stderr)
        return 2
    rows = json.loads(Path(args.rows).read_text())
    trades = json.loads(Path(args.trades).read_text())
    manifest = plan_backfill(rows, trades, require_open_rows=True)
    today = datetime.now(UTC).date().isoformat()
    try:
        gaps = {
            day: Decimal(value)
            for day, value in (g.split("=", 1) for g in args.gap_before)
        }
    except (ValueError, ArithmeticError):
        print(
            "stopped: --gap-before needs DAY=USD, e.g. 2026-12-10=-105.50",
            file=sys.stderr,
        )
        return 1
    try:
        days = plan_daily_deltas(manifest, args.date, today)
    except ValueError as exc:
        print(f"stopped: {exc}", file=sys.stderr)
        return 1
    per_day = {
        day: {
            "adjustment": float(item["delta"]),
            **(
                {"expected_gap_after_apply": float(gaps[day] + item["delta"])}
                if day in gaps
                else {}
            ),
        }
        for day, item in sorted(days.items())
    }
    print(
        json.dumps(
            {"clusters": cluster_report(manifest, args.date), "days": per_day},
            indent=2,
            default=str,
        )
    )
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
