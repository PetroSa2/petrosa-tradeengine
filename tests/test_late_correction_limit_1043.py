"""#1043: a data-manager that hangs does not hold up the check for positions without a stop."""

from __future__ import annotations

import asyncio
import json
import logging
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

import tradeengine.position_manager as position_module
from shared.trading_store_client import TradingStoreClient
from tests.test_e2e_orphan_lifecycle import ReconcileExchange, _position_info
from tests.test_unknown_stop_pnl_1032 import (  # noqa: F401  (fixture)
    _Engine,
    _fill,
    engine,
)
from tradeengine.position_reconciler import PositionReconciler
from tradeengine.services.data_manager_client import (
    BaseDataManagerClient,
    CircuitState,
)

LIMIT = 0.05


@pytest.fixture(autouse=True)
def _short_limit(monkeypatch: pytest.MonkeyPatch) -> None:
    assert getattr(position_module, "LATE_CORRECTION_LIMIT_S", 10.0) <= 10.0
    monkeypatch.setattr(
        position_module, "LATE_CORRECTION_LIMIT_S", LIMIT, raising=False
    )


async def _hang(*_: Any, **__: Any) -> None:
    await asyncio.Event().wait()


def _limit_lines(caplog: pytest.LogCaptureFixture) -> list[str]:
    return [
        r.getMessage()
        for r in caplog.records
        if r.levelno == logging.WARNING and "still wait" in r.getMessage()
    ]


@pytest.mark.asyncio
async def test_the_remediator_runs_in_the_same_pass_while_the_store_hangs(
    engine: _Engine,  # noqa: F811
    caplog: pytest.LogCaptureFixture,
) -> None:
    waiting = engine.pm._unsent_corrections
    waiting.update({f"P{n}": [{"pnl": n}, {}, 0] for n in (1, 2, 3)})
    write = engine.store.correct_closed_position
    write.side_effect = _hang
    exchange: Any = ReconcileExchange(
        positions=[_position_info("ETHUSDT", "LONG", 0.5, 3000.0)],
        orders_by_symbol={"ETHUSDT": []},
    )
    remediator = MagicMock(remediate=AsyncMock())
    reconciler = PositionReconciler(
        exchange=exchange,
        position_manager=engine.pm,
        remediator=remediator,
        row_reconciler=engine.reconciler,
    )
    with caplog.at_level(logging.WARNING):
        await asyncio.wait_for(reconciler.reconcile_once(), timeout=5)
    remediator.remediate.assert_awaited_once()
    assert [d["symbol"] for d in remediator.remediate.await_args.args[0]] == ["ETHUSDT"]
    assert write.await_count == 1  # one limit for all three, not one each
    # Only the one that was sent counts a try, and it goes to the back of the line.
    assert [(pid, entry[2]) for pid, entry in waiting.items()] == [
        ("P2", 0),
        ("P3", 0),
        ("P1", 1),
    ]
    lines = _limit_lines(caplog)
    assert len(lines) == 1 and "3 correction(s) still wait" in lines[0]


@pytest.mark.asyncio
async def test_slow_answers_share_one_limit(
    engine: _Engine,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(position_module, "LATE_CORRECTION_LIMIT_S", 0.5)
    waiting = engine.pm._unsent_corrections
    waiting.update({f"P{n}": [{}, {}, 0] for n in (1, 2, 3)})

    async def slow(*_: Any) -> SimpleNamespace:
        await asyncio.sleep(0.3)
        return SimpleNamespace(ok=True)

    engine.store.correct_closed_position.side_effect = slow
    await engine.reconcile()
    assert [(pid, entry[2]) for pid, entry in waiting.items()] == [("P3", 0), ("P2", 1)]


@pytest.mark.asyncio
async def test_a_cut_off_correction_is_sent_again_and_booked_once(
    engine: _Engine,  # noqa: F811
) -> None:
    row = await engine.stop()
    engine.fills = [_fill(801)]
    write = engine.store.correct_closed_position
    write.side_effect = _hang
    await asyncio.wait_for(engine.reconcile(), timeout=5)
    assert engine.pm._unsent_corrections["P1"][2] == 1
    assert row["pnl"] == 7.0 and engine.today() == pytest.approx(6.9)

    write.side_effect = [SimpleNamespace(ok=True)]
    await engine.reconcile(3)
    assert write.await_count == 2
    assert len({json.dumps(c.args, sort_keys=True) for c in write.await_args_list}) == 1
    assert engine.pm._unsent_corrections == {}
    assert row["pnl"] == 7.0 and engine.today() == pytest.approx(6.9)


@pytest.mark.asyncio
async def test_a_store_that_always_hangs_is_given_up_with_one_error(
    engine: _Engine,  # noqa: F811
    caplog: pytest.LogCaptureFixture,
) -> None:
    engine.pm._unsent_corrections["P1"] = [{}, {}, 58]
    write = engine.store.correct_closed_position
    write.side_effect = _hang
    with caplog.at_level(logging.WARNING):
        await asyncio.wait_for(engine.reconcile(4), timeout=5)
    assert write.await_count == 2
    errors = [r for r in caplog.records if r.levelno == logging.ERROR]
    assert len(errors) == 1 and "try 60 of 60" in errors[0].getMessage()


@pytest.mark.asyncio
@pytest.mark.parametrize("lost_answer", ["POST", "PUT"])
async def test_a_correction_cut_off_after_the_store_took_it_ends_the_same(
    engine: _Engine,  # noqa: F811
    lost_answer: str,
) -> None:
    """The store answers a repeated correction with ``noop``, as data-manager's pnl-correction route does."""
    stored: dict[str, Any] = {}
    audits: list[dict[str, Any]] = []
    lost = [lost_answer]

    async def request(method: str, _path: str, json: dict[str, Any]) -> dict[str, Any]:
        if method == "POST":
            if json not in audits:
                assert not audits, "the same correction must be sent again"
                audits.append(json)
                stored.update(pnl=json["pnl"], exit_price=json["exit_price"])
        else:
            stored.update(json)
        if method in lost:
            lost.remove(method)
            await _hang()
        return {}

    client = TradingStoreClient()
    engine.store.correct_closed_position = client.correct_closed_position
    await engine.stop()
    engine.fills = [_fill(801)]
    with patch.object(client.data_manager_client._client, "request", request):
        await asyncio.wait_for(engine.reconcile(), timeout=5)
        assert engine.pm._unsent_corrections
        await engine.reconcile(2)
    assert engine.pm._unsent_corrections == {} and len(audits) == 1
    assert stored == {
        "pnl": 7.0,
        "exit_price": 107.0,
        "exit_order_id": "801",
        "pnl_pct": pytest.approx(7.0),
        "pnl_after_fees": pytest.approx(6.9),
    }
    assert engine.today() == pytest.approx(6.9)


@pytest.mark.asyncio
async def test_a_cut_off_recovery_probe_does_not_block_every_later_call() -> None:
    """A limit that cuts off the circuit's one recovery probe must free its slot for the next call."""
    client = BaseDataManagerClient("http://dm.invalid", max_retries=1)
    client._circuit.state = CircuitState.OPEN
    client._circuit.opened_at = -1e9
    client._client = MagicMock(request=_hang)
    with pytest.raises(asyncio.TimeoutError):
        await asyncio.wait_for(client.request("POST", "/x", json={}), timeout=LIMIT)
    assert client._circuit.state is CircuitState.HALF_OPEN
    answer = MagicMock(status_code=200, json=lambda: {"ok": True})
    client._client = MagicMock(request=AsyncMock(return_value=answer))
    assert await client.request("POST", "/x", json={}) == {"ok": True}
    assert client._circuit.state is CircuitState.CLOSED
