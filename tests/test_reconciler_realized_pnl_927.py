"""te#927: the reconciler books the exchange's own realized P&L and keeps why it could not."""

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from scripts.backfill_external_close_pnl import (
    MARKER,
    main,
    plan_backfill,
)
from tradeengine.external_close_fills import attribute_shared_closing_fills
from tradeengine.open_row_reconciler import OpenRowReconciler, _valid_exchange_closure
from tradeengine.position_manager import PositionManager

NOW = datetime(2026, 12, 9, 12, 30, tzinfo=UTC)
ENTRY = NOW - timedelta(hours=2)
CLOSE_MS = int((ENTRY + timedelta(minutes=30)).timestamp() * 1000)


def _row(pid: str, qty: float, entry_price: float = 100.0, **extra) -> dict:
    return {
        "position_id": pid,
        "symbol": "BTCUSDT",
        "position_side": "LONG",
        "quantity": qty,
        "entry_quantity": qty,
        "entry_price": entry_price,
        "status": "open",
        "entry_time": ENTRY,
        "entry_order_id": f"entry-{pid}",
        **extra,
    }


def _fill(qty: str, price: str, pnl: str, trade_id: int = 1, order_id: int = 9) -> dict:
    return {
        "symbol": "BTCUSDT",
        "id": trade_id,
        "orderId": order_id,
        "side": "SELL",
        "positionSide": "LONG",
        "price": price,
        "qty": qty,
        "realizedPnl": pnl,
        "commission": "0.01",
        "commissionAsset": "USDT",
        "time": CLOSE_MS,
    }


def _flat() -> dict:
    return {("BTCUSDT", "LONG"): {"positionAmt": "0.0", "markPrice": "99.0"}}


def _reconciler(
    rows: list[dict], fills: list[dict]
) -> tuple[OpenRowReconciler, MagicMock]:
    pm = MagicMock()
    pm.position_records = {r["position_id"]: r for r in rows}
    pm.record_position_close = AsyncMock(return_value={})
    pm.publish_unattributed_exchange_close = AsyncMock()
    rec = OpenRowReconciler(
        pm,
        mode="close",
        confirm_passes=1,
        clock=lambda: NOW.timestamp(),
        fills_fetcher=AsyncMock(return_value=fills),
    )
    return rec, pm


def test_closure_validation_rejects_untrusted_values() -> None:
    good = {
        "pnl_source": "exchange_fills",
        "exit_price": Decimal("10"),
        "exit_quantity": Decimal("1"),
        "realized_pnl": Decimal("-3.5"),
    }
    assert _valid_exchange_closure(good) == (Decimal("10"), Decimal("-3.5"))
    for patch_ in (
        {"pnl_source": "unattributed"},
        {"realized_pnl": Decimal("NaN")},
        {"realized_pnl": Decimal("Infinity")},
        {"realized_pnl": None},
        {"exit_price": Decimal("0")},
        {"exit_price": "abc"},
        {"exit_quantity": Decimal("0")},
    ):
        assert _valid_exchange_closure({**good, **patch_}) is None
    assert _valid_exchange_closure({"pnl_source": "exchange_fills"}) is None


@pytest.mark.asyncio
async def test_exchange_realized_pnl_is_forwarded_not_recomputed() -> None:
    # entry 100, exit 110, qty 1 would recompute +10; the exchange says 7.25
    rec, pm = _reconciler([_row("a", 1.0)], [_fill("1", "110", "7.25")])
    await rec.reconcile(_flat())
    close = pm.record_position_close.await_args.kwargs
    assert close["pnl_unknown"] is False
    assert close["realized_pnl"] == Decimal("7.25")
    assert close["exit_price"] == 110.0


@pytest.mark.asyncio
async def test_non_finite_exchange_pnl_keeps_unknown_and_mark_price() -> None:
    rec, pm = _reconciler([_row("a", 1.0)], [_fill("1", "110", "NaN")])
    await rec.reconcile(_flat())
    close = pm.record_position_close.await_args.kwargs
    assert close["pnl_unknown"] is True
    assert close["realized_pnl"] is None
    assert close["exit_price"] == 99.0


@pytest.mark.asyncio
async def test_refusal_reason_and_candidates_reach_the_events() -> None:
    # fills 2 vs row 1: quantity_mismatch, nothing attributed, reason + candidates kept
    rec, pm = _reconciler([_row("a", 1.0)], [_fill("2", "110", "5")])
    await rec.reconcile(_flat())
    close = pm.record_position_close.await_args.kwargs
    assert close["pnl_unknown"] is True
    assert close["closure_reason"] == "quantity_mismatch"
    assert close["candidate_fills"][0]["trade_id"] == 1
    event = pm.publish_unattributed_exchange_close.await_args.kwargs
    assert event["closure_reason"] == "quantity_mismatch"
    assert event["candidate_fills"][0]["order_id"] == 9


def _manager(side: str = "LONG") -> PositionManager:
    manager = PositionManager()
    manager.position_records = {
        "P": {
            "position_id": "P",
            "symbol": "BTCUSDT",
            "position_side": side,
            "entry_price": 100.0,
            "entry_quantity": 2.0,
            "quantity": 2.0,
            "entry_time": datetime(2026, 1, 1, tzinfo=UTC),
            "exchange": "binance",
            "strategy_id": "t",
            "client_order_id": "c",
            "entry_order_id": "e",
            "status": "open",
        }
    }
    manager._seed_ledger(datetime.now(UTC).date().isoformat(), 0)
    return manager


async def _close(manager: PositionManager, **kwargs):
    with (
        patch(
            "shared.mysql_client.position_client.update_position",
            new_callable=AsyncMock,
        ) as update,
        patch(
            "tradeengine.position_manager.trading_store.update_daily_pnl",
            new_callable=AsyncMock,
        ),
        patch(
            "tradeengine.position_manager.execution_event_publisher.publish",
            new_callable=AsyncMock,
        ) as publish,
    ):
        await manager.record_position_close(
            "P", 110.0, kwargs.pop("qty", 2.0), "x1", datetime.now(UTC), "r", **kwargs
        )
    return update.await_args.args[1], publish.await_args.kwargs["extra"]


@pytest.mark.asyncio
@pytest.mark.parametrize("side", ["LONG", "SHORT"])
async def test_exchange_gross_overrides_price_gross(side: str) -> None:
    body, extra = await _close(_manager(side), realized_pnl="-3.25", commission=0.5)
    assert body["pnl"] == pytest.approx(-3.25)
    assert body["pnl_after_fees"] == pytest.approx(-3.75)  # fee netted once
    assert body["pnl_unknown"] is False
    assert extra["pnl_from_exchange"] is True


@pytest.mark.asyncio
async def test_partial_exchange_gross_accumulates_with_previous() -> None:
    manager = _manager()
    manager.position_records["P"]["pnl"] = 4.0
    body, _ = await _close(manager, realized_pnl=Decimal("1.5"), qty=1.0)
    assert body["pnl"] == pytest.approx(5.5)


@pytest.mark.asyncio
async def test_bad_exchange_gross_falls_back_and_unknown_stays_null() -> None:
    body, extra = await _close(_manager(), realized_pnl="NaN")
    assert body["pnl"] == pytest.approx(20.0)  # price fallback
    assert extra["pnl_from_exchange"] is False
    body, _ = await _close(_manager(), realized_pnl="5", pnl_unknown=True)
    assert body["pnl"] is None


@pytest.mark.asyncio
async def test_closure_context_is_in_position_closed_payload() -> None:
    _, extra = await _close(
        _manager(),
        closure_reason="shared_pnl_mismatch",
        candidate_fills=[{"trade_id": 7}],
    )
    assert extra["closure_reason"] == "shared_pnl_mismatch"
    assert extra["candidate_fills"] == [{"trade_id": 7}]


def _member(pid: str, qty: str, entry_price: str) -> dict:
    return {
        "strategy_position_id": pid,
        "symbol": "BTCUSDT",
        "side": "SHORT",
        "entry_time": ENTRY,
        "entry_quantity": qty,
        "exit_quantity": 0,
        "entry_price": entry_price,
        "entry_order_id": f"o-{pid}",
    }


def _short_trades(entry_a_qty: str = "0.0011") -> list[dict]:
    entry = {
        "symbol": "BTCUSDT",
        "orderId": "o-a",
        "side": "SELL",
        "positionSide": "SHORT",
        "qty": entry_a_qty,
        "price": "100",
        "time": int(ENTRY.timestamp() * 1000) + 1,
    }
    close = {
        **_fill("0.0016", "90", "0.016"),
        "side": "BUY",
        "positionSide": "SHORT",
        "orderId": 5,
    }
    return [entry, close]


def test_shared_close_with_unbooked_partial_fill_is_proven_by_entry_fills() -> None:
    # row a recorded 0.0005 but its order filled 0.0011; b is 0.0005; closing fills 0.0016
    group = [_member("a", "0.0005", "100"), _member("b", "0.0005", "100")]
    # closing 0.0016 != 0.0010 recorded, but entry fills prove a = 0.0011 -> 0.0016
    closure = attribute_shared_closing_fills(group[0], _short_trades(), group, group)
    assert closure["pnl_source"] == "exchange_fills"
    assert closure["exit_quantity"] == Decimal("0.0011")
    other = attribute_shared_closing_fills(group[1], _short_trades(), group, group)
    total = closure["realized_pnl"] + other["realized_pnl"]
    assert total == pytest.approx(Decimal("0.016"))


def test_shared_close_quantity_mismatch_without_proof_fails_closed() -> None:
    group = [_member("a", "0.0005", "100"), _member("b", "0.0005", "100")]
    # entry fills do not explain the gap (a really filled 0.0005): refuse
    closure = attribute_shared_closing_fills(
        group[0], _short_trades("0.0005"), group, group
    )
    assert closure["pnl_source"] == "unattributed"
    assert closure["reason"] == "shared_quantity_mismatch"
    # no entry fills at all: refuse
    closure = attribute_shared_closing_fills(
        group[0], _short_trades()[1:], group, group
    )
    assert closure["reason"] == "shared_quantity_mismatch"


# --- backfill ---------------------------------------------------------------


def _closed_row(pid: str, qty: float, **extra) -> dict:
    return {
        **_row(pid, qty),
        "status": "closed",
        "quantity": 0,
        "exit_price": None,
        "pnl": None,
        "pnl_unknown": True,
        "exit_time": NOW,
        **extra,
    }


def test_backfill_dry_run_matches_and_is_idempotent(tmp_path, capsys) -> None:
    rows = [
        _closed_row("a", 1.0),
        _closed_row(
            "z",
            1.0,
            exit_price=5,
            pnl_unknown=False,
            pnl=1.0,
            exit_time=ENTRY + timedelta(minutes=10),
        ),
    ]
    trades = [_fill("1", "110", "7.25")]
    manifest = plan_backfill(rows, trades)
    assert [m["position_id"] for m in manifest] == ["a"]
    assert manifest[0]["status"] == "matched"
    assert manifest[0]["patch"]["pnl"] == pytest.approx(7.25)
    assert manifest[0]["patch"]["pnl_unknown"] is False
    # second run over the patched row writes nothing new
    patched = {**rows[0], **manifest[0]["patch"]}
    again = plan_backfill([patched], trades)
    assert again[0]["status"] == "skipped"
    assert again[0]["reason"] == "already_backfilled"
    assert patched["backfill_source"] == MARKER


def test_backfill_leaves_ambiguous_rows_untouched() -> None:
    manifest = plan_backfill([_closed_row("a", 1.0)], [_fill("3", "110", "7")])
    assert manifest[0]["status"] == "skipped"
    assert manifest[0]["reason"] == "quantity_mismatch"


def test_backfill_cli_dry_run_writes_nothing_and_apply_needs_approval(
    tmp_path, capsys
) -> None:
    rows = tmp_path / "rows.json"
    trades = tmp_path / "trades.json"
    rows.write_text(json.dumps([_closed_row("a", 1.0)], default=str))
    trades.write_text(json.dumps([_fill("1", "110", "7.25")]))
    base = ["--date", "2026-12-09", "--rows", str(rows), "--trades", str(trades)]
    with patch("scripts.backfill_external_close_pnl.asyncio.run") as run:
        assert main(base) == 0
        assert main([*base, "--apply"]) == 2
        run.assert_not_called()
    out = capsys.readouterr().out
    assert '"mode": "dry-run"' in out


def test_partially_closed_member_is_never_inflated_to_its_entry_fill() -> None:
    """A member that already had part closed keeps its remainder, so the gap stays a refusal."""
    group = [
        {
            **_member("a", "0.0011", "100"),
            "exit_quantity": "0.0006",
        },  # remainder 0.0005
        _member("b", "0.0005", "100"),
    ]
    closure = attribute_shared_closing_fills(group[0], _short_trades(), group, group)
    assert closure["pnl_source"] == "unattributed"
    assert closure["reason"] == "shared_quantity_mismatch"
    # unknown exit quantity (original quantity not known) is refused as well
    group[0] = {**_member("a", "0.0005", "100"), "exit_quantity": None}
    closure = attribute_shared_closing_fills(group[0], _short_trades(), group, group)
    assert closure["reason"] == "shared_quantity_mismatch"


@pytest.mark.asyncio
async def test_reconciler_passes_prior_partial_close_to_the_shared_split() -> None:
    # record: original 0.0011, 0.0005 left; entry fill 0.0011; closing fills 0.0016 vs rows 0.0010
    rows = [
        {
            **_row("a", 0.0005, 100.0, entry_order_id="o-a"),
            "entry_quantity": 0.0011,
            "position_side": "SHORT",
        },
        {**_row("b", 0.0005, 100.0, entry_order_id="o-b"), "position_side": "SHORT"},
    ]
    entry = {
        "symbol": "BTCUSDT",
        "orderId": "o-a",
        "side": "SELL",
        "positionSide": "SHORT",
        "qty": "0.0011",
        "price": "100",
        "time": int(ENTRY.timestamp() * 1000) + 1,
    }
    close = {**_fill("0.0016", "90", "0.016"), "side": "BUY", "positionSide": "SHORT"}
    rec, pm = _reconciler(rows, [entry, close])
    flat = {("BTCUSDT", "SHORT"): {"positionAmt": "0.0", "markPrice": "99.0"}}
    await rec.reconcile(flat)
    closes = [c.kwargs for c in pm.record_position_close.await_args_list]
    assert closes and all(c["pnl_unknown"] is True for c in closes)
    assert all(c["realized_pnl"] is None for c in closes)


def _stamped(pid: str, stamp: int, qty: float = 0.05) -> dict:
    return _closed_row(pid, qty, exit_order_id=f"reconcile-BTCUSDT-LONG-{pid}-{stamp}")


def test_backfill_pools_only_rows_of_one_proven_close_event() -> None:
    trades = [_fill("0.10", "100.5", "0.05")]
    same = plan_backfill([_stamped("a", 111), _stamped("b", 111)], trades)
    assert [m["status"] for m in same] == ["matched", "matched"]
    assert sum(m["patch"]["pnl"] for m in same) == pytest.approx(0.05)
    # two independent closes inside one minute: never pooled on timing alone
    apart = plan_backfill([_stamped("a", 111), _stamped("b", 112)], trades)
    assert [m["status"] for m in apart] == ["skipped", "skipped"]
    assert {m["reason"] for m in apart} == {"symbol_side_shared"}


def test_backfill_unstamped_rows_are_never_pooled() -> None:
    manifest = plan_backfill(
        [_closed_row("a", 0.05), _closed_row("b", 0.05)],
        [_fill("0.10", "100.5", "0.05")],
    )
    assert all(m["status"] == "skipped" for m in manifest)


def test_backfill_never_writes_the_global_daily_pnl(tmp_path, capsys) -> None:
    rows = tmp_path / "rows.json"
    trades = tmp_path / "trades.json"
    rows.write_text(json.dumps([_closed_row("a", 1.0)], default=str))
    trades.write_text(json.dumps([_fill("1", "110", "7.25")]))
    base = ["--date", "2026-12-09", "--rows", str(rows), "--trades", str(trades)]
    fake_store = MagicMock()
    fake_store.connect = AsyncMock()
    fake_store.disconnect = AsyncMock()
    fake_store.update_position = AsyncMock(return_value=MagicMock(ok=True))
    fake_store.update_daily_pnl = AsyncMock()
    with patch(
        "shared.trading_store_client.TradingStoreClient", return_value=fake_store
    ):
        assert main([*base, "--apply", "--owner-approved"]) == 0
    fake_store.update_position.assert_awaited_once()
    fake_store.update_daily_pnl.assert_not_awaited()
    assert "daily_pnl" in capsys.readouterr().out
    with pytest.raises(SystemExit):
        main([*base, "--daily-trades", "x.json"])


def test_backfill_refuses_a_group_with_earlier_partial_exits() -> None:
    """A +10 and B -10 exited earlier (orders 5, 6), then both closed flat together: the
    quantities add up and lifetime P&L is 0, but it is not the final close's P&L."""
    trades = [
        _fill("1", "110", "10", trade_id=1, order_id=5),
        _fill("1", "90", "-10", trade_id=2, order_id=6),
    ]
    manifest = plan_backfill([_stamped("a", 111, 1.0), _stamped("b", 111, 1.0)], trades)
    assert [m["status"] for m in manifest] == ["skipped", "skipped"]
    assert {m["reason"] for m in manifest} == {"multiple_closing_orders"}


def test_backfill_refuses_a_single_row_with_an_earlier_partial_exit() -> None:
    # one row of 1.0: 0.4 exited earlier (order 5), 0.6 closed externally (order 6);
    # the fills add up to the entry quantity but are not the final close alone
    trades = [
        _fill("0.4", "110", "4", trade_id=1, order_id=5),
        _fill("0.6", "90", "-6", trade_id=2, order_id=6),
    ]
    manifest = plan_backfill([_closed_row("a", 1.0)], trades)
    assert manifest[0]["status"] == "skipped"
    assert manifest[0]["reason"] == "multiple_closing_orders"
    # a row that already carries booked partial P&L is never overwritten
    booked = plan_backfill([_closed_row("a", 1.0, pnl=4.0)], [_fill("1", "90", "-6")])
    assert booked[0]["status"] == "skipped"
    assert booked[0]["reason"] == "prior_pnl_booked"
