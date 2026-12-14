"""The backfill script repairs shared external closes with the te#938 allocator (#863)."""

import asyncio
import importlib.util
from decimal import Decimal
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock, patch

import pytest

_spec = importlib.util.spec_from_file_location(
    "backfill_863",
    Path(__file__).resolve().parent.parent
    / "scripts"
    / "backfill_external_close_pnl.py",
)
assert _spec and _spec.loader
backfill = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(backfill)

ENTRY_MS = 1_765_000_000_000  # 2025-12-06
CLOSE_MS = ENTRY_MS + 3_600_000
DAY = "2026-12-10"


def _rows(side: str, sizes: list[str], stamp: str = "111") -> list[dict[str, Any]]:
    return [
        {
            "position_id": f"p{stamp}-{i}",
            "symbol": "BTCUSDT",
            "position_side": side,
            "status": "closed",
            "pnl_unknown": True,
            "pnl": None,
            "exit_price": None,
            "quantity": 0,
            "entry_quantity": q,
            "entry_price": "100000",
            "entry_time": ENTRY_MS,
            "entry_order_id": f"e{stamp}-{i}",
            "exit_time": f"{DAY}T10:00:00+00:00",
            "exit_order_id": f"reconcile-BTCUSDT-{side}-x-{stamp}",
        }
        for i, q in enumerate(sizes)
    ]


def _fill(side: str, qty: str, price: str, pnl: str, order: int = 77) -> dict:
    return {
        "symbol": "BTCUSDT",
        "id": order,
        "orderId": order,
        "side": "BUY" if side == "SHORT" else "SELL",
        "positionSide": side,
        "price": price,
        "qty": qty,
        "realizedPnl": pnl,
        "commission": "1.5",
        "commissionAsset": "USDT",
        "time": CLOSE_MS,
    }


def _open_eth() -> dict[str, Any]:
    """An open row elsewhere: the export carries open rows, so the same-side guard can see them."""
    return {
        "position_id": "eth-open",
        "symbol": "ETHUSDT",
        "position_side": "LONG",
        "status": "open",
        "entry_time": ENTRY_MS,
    }


def _plan(rows: list[dict], trades: list[dict]) -> list[dict]:
    return backfill.plan_backfill([*rows, _open_eth()], trades, require_open_rows=True)


SHORT_39 = ["0.001"] * 38 + ["0.003"]  # 0.038 + 0.003 = 0.041


def _short_cluster() -> tuple[list[dict], list[dict]]:
    return _rows("SHORT", SHORT_39), [_fill("SHORT", "0.041", "97407.5", "106.29573")]


def test_39_row_cluster_allocates_exactly() -> None:
    rows, trades = _short_cluster()
    manifest = _plan(rows, trades)
    assert len(manifest) == 39 and all(m["status"] == "matched" for m in manifest)
    gross = sum(Decimal(str(m["patch"]["pnl"])) for m in manifest)
    assert abs(gross - Decimal("106.29573")) < Decimal("1e-9")
    assert {m["patch"]["backfill_source"] for m in manifest} == {"backfill_863"}
    (cluster,) = backfill.cluster_report(manifest, DAY)
    assert cluster["rows"] == 39
    assert cluster["exchange_order_ids"] == ["77"]
    assert cluster["exchange_realized_pnl"] == pytest.approx(106.29573)
    assert cluster["fee"] == pytest.approx(1.5)
    assert abs(cluster["residual"]) < 1e-9


def test_daily_total_is_net_of_fee_and_gap_closes() -> None:
    rows, trades = _short_cluster()
    manifest = _plan(rows, trades)
    days = backfill.plan_daily_deltas(manifest, DAY, "2026-12-13")
    assert float(days[DAY]["delta"]) == pytest.approx(106.29573 - 1.5)


@pytest.mark.parametrize(
    ("side", "sizes", "price", "pnl", "qty"),
    [
        ("LONG", ["0.001"] * 4, "100050", "0.2", "0.004"),
        ("LONG", ["0.002", "0.001", "0.001"], "99950", "-0.2", "0.004"),
    ],
)
def test_small_long_clusters(
    side: str, sizes: list[str], price: str, pnl: str, qty: str
) -> None:
    rows = _rows(side, sizes)
    manifest = _plan(rows, [_fill(side, qty, price, pnl)])
    assert [m["status"] for m in manifest] == ["matched"] * len(sizes)
    gross = sum(Decimal(str(m["patch"]["pnl"])) for m in manifest)
    assert abs(gross - Decimal(pnl)) < Decimal("1e-9")


def test_extra_open_row_refuses_whole_cluster() -> None:
    rows, trades = _short_cluster()
    rows.append(
        {
            **_rows("SHORT", ["0.002"], "999")[0],
            "status": "open",
            "exit_time": None,
            "exit_order_id": None,
        }
    )
    manifest = _plan(rows, trades)
    assert {m["status"] for m in manifest} == {"skipped"}
    assert {m["reason"] for m in manifest} == {"other_open_rows"}


def test_over_tolerance_refuses_whole_cluster() -> None:
    rows, _ = _short_cluster()
    manifest = _plan(rows, [_fill("SHORT", "0.041", "97407.5", "150")])
    assert {m["status"] for m in manifest} == {"skipped"}
    assert {m["reason"] for m in manifest} == {"shared_pnl_mismatch"}


def test_quantity_mismatch_refuses_whole_cluster() -> None:
    rows, _ = _short_cluster()
    manifest = _plan(rows, [_fill("SHORT", "0.040", "97407.5", "100")])
    assert {m["reason"] for m in manifest} == {"shared_quantity_mismatch"}


def test_dry_run_writes_nothing() -> None:
    rows, trades = _short_cluster()
    manifest = _plan(rows, trades)
    dm = AsyncMock()
    dm.request.return_value = {"daily_pnl": 0.0, "verdict": "would_apply"}
    result = asyncio.run(
        backfill.run_corrections(
            manifest, dm, apply=False, fallback_day=DAY, today="2026-12-13"
        )
    )
    posts = [c for c in dm.request.call_args_list if c.args[0] == "POST"]
    assert posts and all(c.kwargs.get("params") == {"dry_run": "true"} for c in posts)
    assert result["adjustments"][0]["path"].endswith(f"/{DAY}/adjustment")
    body = [c for c in posts if c.args[1].endswith("adjustment")][0].kwargs["json"]
    assert body["adjustment_id"] == f"backfill_863:{DAY}"


def test_apply_writes_only_corrections_and_one_adjustment() -> None:
    rows, trades = _short_cluster()
    manifest = _plan(rows, trades)
    dm = AsyncMock()
    dm.request.return_value = {"daily_pnl": 0.0}
    asyncio.run(
        backfill.run_corrections(
            manifest, dm, apply=True, fallback_day=DAY, today="2026-12-13"
        )
    )
    real = [
        c.args[1]
        for c in dm.request.call_args_list
        if c.args[0] == "POST" and not c.kwargs.get("params")
    ]
    assert len(real) == 40
    assert sum(p.endswith("/pnl-correction") for p in real) == 39
    assert real[-1].endswith("/adjustment")


def test_apply_without_owner_approved_refuses(capsys: pytest.CaptureFixture) -> None:
    with patch.object(backfill, "plan_backfill") as plan:
        code = backfill.main(["--date", DAY, "--rows", "r", "--trades", "t", "--apply"])
    assert code == 2
    plan.assert_not_called()
    assert "owner-approved" in capsys.readouterr().err


def test_already_backfilled_rows_are_not_candidates() -> None:
    row = {**_rows("SHORT", ["0.001"])[0], "backfill_source": "backfill_927"}
    assert backfill._is_candidate(row) is False


def _live_shape_rows(sizes: list[str]) -> tuple[list[dict], list[dict]]:
    """The live 12-10 shape: quantity 0, no entry_quantity or original_quantity."""
    rows = _rows("SHORT", sizes)
    entries = []
    for row, size in zip(rows, sizes, strict=True):
        del row["entry_quantity"]
        entries.append(
            {
                **_fill("SHORT", size, "100000", "0", order=0),
                "orderId": row["entry_order_id"],
                "side": "SELL",
                "time": ENTRY_MS + 1,
            }
        )
    close = _fill("SHORT", "0.041", "97407.5", "106.29573")
    return rows, [*entries, close]


def test_live_shape_rows_take_quantity_from_entry_fills() -> None:
    rows, trades = _live_shape_rows(SHORT_39)
    assert len(rows) == 39 and "entry_quantity" not in rows[0]
    manifest = _plan(rows, trades)
    assert [m["status"] for m in manifest] == ["matched"] * 39
    gross = sum(Decimal(str(m["patch"]["pnl"])) for m in manifest)
    assert abs(gross - Decimal("106.29573")) < Decimal("1e-9")


def test_live_shape_without_entry_fills_is_refused_clearly() -> None:
    rows, trades = _live_shape_rows(SHORT_39)
    manifest = _plan(rows, trades[-1:])
    assert {m["reason"] for m in manifest} == {"entry_quantity_unproven"}


def test_no_open_rows_in_export_refuses_shared_cluster() -> None:
    rows, trades = _short_cluster()
    manifest = backfill.plan_backfill(rows, trades, require_open_rows=True)
    assert {m["reason"] for m in manifest} == {"no_open_rows_in_export"}


def test_bad_gap_before_exits_cleanly(
    tmp_path: Path, capsys: pytest.CaptureFixture
) -> None:
    rows, trades = _short_cluster()
    (tmp_path / "r.json").write_text(__import__("json").dumps(rows))
    (tmp_path / "t.json").write_text(__import__("json").dumps(trades))
    code = backfill.main(
        [
            "--date",
            DAY,
            "--rows",
            str(tmp_path / "r.json"),
            "--trades",
            str(tmp_path / "t.json"),
            "--gap-before",
            "x=abc",
        ]
    )
    assert code == 1
    assert "--gap-before" in capsys.readouterr().err


def test_cli_refuses_shared_cluster_without_open_rows(
    tmp_path: Path, capsys: pytest.CaptureFixture
) -> None:
    import json

    rows, trades = _short_cluster()
    (tmp_path / "r.json").write_text(json.dumps(rows))
    (tmp_path / "t.json").write_text(json.dumps(trades))
    runner = AsyncMock(return_value={"corrections": 0, "adjustments": []})
    with patch.object(backfill, "run_against_data_manager", runner):
        code = backfill.main(
            [
                "--date",
                DAY,
                "--rows",
                str(tmp_path / "r.json"),
                "--trades",
                str(tmp_path / "t.json"),
            ]
        )
    assert code == 0
    assert "no_open_rows_in_export" in capsys.readouterr().out
    call = runner.await_args
    assert call is not None and call.args[0][0]["status"] == "skipped"


# --- a later closing order of another cluster must not skip an earlier cluster (#863) ---

LATER_MS = 1_797_033_600_000  # 2026-12-12, after the group exit_time (2026-12-10)


def _later_fill(side: str, qty: str, order: int) -> dict:
    return {**_fill(side, qty, "100100", "0.33", order=order), "time": LATER_MS}


def test_later_closing_order_of_another_cluster_does_not_skip_the_group() -> None:
    """The real 12-11 shape: 4 LONG rows of 0.0011, one closing order, and a later order."""
    rows = _rows("LONG", ["0.0011"] * 4, stamp="222")
    close = _fill("LONG", "0.0044", "99000", "-4.4", order=28725230048)
    later = _later_fill("LONG", "0.0033", order=28726756618)
    manifest = _plan(rows, [close, later])
    assert [m["status"] for m in manifest] == ["matched"] * 4
    (cluster,) = backfill.cluster_report(manifest, DAY)
    assert cluster["exchange_order_ids"] == ["28725230048"]
    assert cluster["allocated_sum"] == pytest.approx(-4.4)
    assert abs(cluster["residual"]) < 1e-9


def test_two_closing_orders_before_the_exit_time_are_still_refused() -> None:
    rows = _rows("LONG", ["0.0011"] * 4, stamp="333")
    first = _fill("LONG", "0.0022", "99000", "-2.2", order=1)
    second = _fill("LONG", "0.0022", "99000", "-2.2", order=2)
    manifest = _plan(rows, [first, second])
    assert {m["reason"] for m in manifest} == {"multiple_closing_orders"}


def test_two_clusters_each_take_only_their_own_closing_order() -> None:
    day11 = _rows("LONG", ["0.0011"] * 4, stamp="222")
    day12 = [
        {
            **r,
            "exit_time": "2026-12-20T10:00:00+00:00",
            "entry_time": 1_796_947_200_000,
        }  # 2026-12-11
        for r in _rows("LONG", ["0.0011"] * 3, stamp="444")
    ]
    close11 = _fill("LONG", "0.0044", "99000", "-4.4", order=11)
    close12 = {**_fill("LONG", "0.0033", "100100", "0.33", order=12), "time": LATER_MS}
    manifest = _plan([*day11, *day12], [close11, close12])
    assert [m["status"] for m in manifest] == ["matched"] * 7
    ids = {
        c["cluster"]: c["exchange_order_ids"]
        for c in backfill.cluster_report(manifest, DAY)
    }
    assert sorted(map(tuple, ids.values())) == [("11",), ("12",)]
