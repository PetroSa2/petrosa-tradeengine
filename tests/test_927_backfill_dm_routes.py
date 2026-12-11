"""Backfill script drives the dm#1050 correction and daily-adjustment routes (#927)."""

import asyncio
import importlib.util
from pathlib import Path
from typing import Any

import pytest

_spec = importlib.util.spec_from_file_location(
    "backfill_927",
    Path(__file__).resolve().parent.parent
    / "scripts"
    / "backfill_external_close_pnl.py",
)
assert _spec and _spec.loader
backfill = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(backfill)

TODAY = "2026-12-11"


class FakeResponse:
    """httpx-style response: a 409 or 5xx is returned, never raised."""

    def __init__(self, status_code: int, payload: dict[str, Any]) -> None:
        self.status_code = status_code
        self._payload = payload

    def json(self) -> dict[str, Any]:
        return self._payload


class FakeDM:
    def __init__(
        self,
        daily: dict[str, float],
        fail_on: str | None = None,
        status: int = 409,
        dry_status: int | None = None,
    ) -> None:
        self.daily = daily
        self.fail_on = fail_on
        self.status = status
        self.dry_status = dry_status
        self.calls: list[tuple[str, str, bool]] = []
        self.bodies: dict[str, dict[str, Any]] = {}

    async def request(self, method: str, path: str, **kw: Any) -> dict[str, Any]:
        dry = bool(kw.get("params"))
        self.calls.append((method, path, dry))
        self.bodies[path] = kw.get("json") or {}
        if self.fail_on and self.fail_on in path:
            if not dry:
                return FakeResponse(self.status, {"detail": "rejected"})
            if self.dry_status:
                return FakeResponse(self.dry_status, {"detail": "rejected"})
        if method == "GET":
            return FakeResponse(200, {"daily_pnl": self.daily[path.rsplit("/", 1)[1]]})
        return FakeResponse(200, {"verdict": "would_apply" if dry else "applied"})


def entry(
    pid: str, net: float, before: dict[str, Any], day: str = "2026-12-09"
) -> dict[str, Any]:
    return {
        "position_id": pid,
        "status": "matched",
        "exit_time": f"{day}T10:00:00+00:00",
        "before": before,
        "patch": {
            "exit_price": 10.0,
            "pnl": net + 0.5,
            "pnl_after_fees": net,
            "final_commission": 0.5,
            "fee_status": "known",
            "fee_asset": "USDT",
            "pnl_unknown": False,
            "trade_id": f"backfill_927:{pid}:1",
            "backfill_source": "backfill_927",
        },
    }


UNKNOWN = {"pnl": None, "pnl_after_fees": None, "pnl_unknown": True}


def run(manifest: list[dict[str, Any]], dm: FakeDM, apply: bool) -> dict[str, Any]:
    return asyncio.run(
        backfill.run_corrections(
            manifest, dm, apply=apply, fallback_day="2026-12-09", today=TODAY
        )
    )


def test_dry_run_makes_no_writes() -> None:
    dm = FakeDM({"2026-12-09": 5.0})
    run([entry("p1", -2.0, UNKNOWN)], dm, apply=False)
    posts = [c for c in dm.calls if c[0] == "POST"]
    assert posts and all(c[2] for c in posts)


def test_apply_sends_corrections_before_adjustments() -> None:
    dm = FakeDM({"2026-12-09": 5.0})
    run([entry("p1", -2.0, UNKNOWN), entry("p2", 1.0, UNKNOWN)], dm, apply=True)
    real = [c[1] for c in dm.calls if c[0] == "POST" and not c[2]]
    assert [p.rsplit("/", 1)[1] for p in real] == [
        "pnl-correction",
        "pnl-correction",
        "adjustment",
    ]
    body = dm.bodies["/api/v1/trading/daily-pnl/2026-12-09/adjustment"]
    assert body["adjustment_id"] == "backfill_927:2026-12-09"
    assert body["expected_current"] == 5.0


@pytest.mark.parametrize("status", [409, 500, 503])
def test_rejected_correction_stops_before_adjustments(status: int) -> None:
    dm = FakeDM({"2026-12-09": 5.0}, fail_on="p1/pnl-correction", status=status)
    with pytest.raises(RuntimeError) as exc:
        run([entry("p1", -2.0, UNKNOWN), entry("p2", 1.0, UNKNOWN)], dm, apply=True)
    assert str(status) in str(exc.value)
    real = [c[1] for c in dm.calls if c[0] == "POST" and not c[2]]
    assert real == ["/api/v1/trading/positions/p1/pnl-correction"]
    assert not any("adjustment" in c[1] and not c[2] for c in dm.calls)


def test_rejected_preflight_sends_nothing_real() -> None:
    dm = FakeDM({"2026-12-09": 5.0}, fail_on="p1/pnl-correction", dry_status=409)
    with pytest.raises(RuntimeError) as exc:
        run([entry("p1", -2.0, UNKNOWN)], dm, apply=True)
    assert "409" in str(exc.value)
    assert [c for c in dm.calls if c[0] == "POST" and not c[2]] == []


def test_rejected_adjustment_is_an_error() -> None:
    dm = FakeDM({"2026-12-09": 5.0}, fail_on="/adjustment")
    with pytest.raises(RuntimeError) as exc:
        run([entry("p1", -2.0, UNKNOWN)], dm, apply=True)
    assert "409" in str(exc.value)


def test_delta_is_new_net_minus_old_contribution() -> None:
    known = {"pnl": 1.0, "pnl_after_fees": 0.75, "pnl_unknown": False}
    days = backfill.plan_daily_deltas(
        [entry("p1", -2.0, UNKNOWN), entry("p2", 1.0, known)], "x", TODAY
    )
    assert float(days["2026-12-09"]["delta"]) == pytest.approx(-2.0 + 0.25)


def test_current_utc_day_refused_and_no_calls() -> None:
    dm = FakeDM({TODAY: 0.0})
    with pytest.raises(ValueError):
        run([entry("p1", -2.0, UNKNOWN, day=TODAY)], dm, apply=True)
    assert dm.calls == []


def test_unknown_new_net_aborts() -> None:
    e = entry("p1", -2.0, UNKNOWN)
    e["patch"]["pnl_after_fees"] = None
    with pytest.raises(ValueError) as exc:
        backfill.plan_daily_deltas([e], "2026-12-09", TODAY)
    assert "unknown" in str(exc.value)
