"""Refused signals are counted per configured symbol, with a fixed number of series."""

import time
from typing import Any
from unittest.mock import AsyncMock, MagicMock

import pytest
from petrosa_contracts import Signal
from prometheus_client import REGISTRY

import tradeengine.dispatcher as dispatcher_module
from shared.constants import SUPPORTED_SYMBOLS
from tradeengine.dispatcher import Dispatcher, record_signal_outcome

NAME = "tradeengine_signal_refusals_total"
OUTCOMES = "tradeengine_signal_outcomes_total"
Series = dict[tuple[str, str], float]


def _refusals() -> Series:
    return {
        (s.labels["outcome"], s.labels["symbol"]): s.value
        for family in REGISTRY.collect()
        for s in family.samples
        if s.name == NAME
    }


def _changed(before: Series) -> Series:
    return {k: v - before.get(k, 0) for k, v in _refusals().items() if v != before[k]}


def _signal(symbol: str = "ETHUSDT") -> Signal:
    return Signal(
        strategy_id="iceberg_detector",
        symbol=symbol,
        action="buy",
        confidence=0.8,
        price=3000.0,
        current_price=3000.0,
        quantity=0.01,
        timeframe="15m",
        source="petrosa-cio",
        strategy="iceberg_detector",
        decision_id="d-1",
    )


async def _record(result: dict[str, Any], symbol: str = "ETHUSDT") -> Series:
    async def dispatch(_self: Any, _signal: Signal) -> dict[str, Any]:
        return result

    before = _refusals()
    assert await record_signal_outcome(dispatch)(object(), _signal(symbol)) == result
    return _changed(before)


@pytest.mark.asyncio
async def test_a_real_refusal_is_counted_under_its_symbol(monkeypatch):
    dispatcher = Dispatcher()
    dispatcher.heartbeat_monitor = None
    monkeypatch.setattr(
        dispatcher_module.execution_event_publisher, "publish", AsyncMock()
    )
    dispatcher._get_existing_position_quantity = MagicMock(return_value=0.01)
    dispatcher.last_accumulation_time[("ETHUSDT", "LONG")] = time.time() - 60

    before = _refusals()
    result = await dispatcher.dispatch(_signal())

    assert result["reason"] == "accumulation_cooldown"
    assert _changed(before) == {("skip_accumulation_cooldown", "ETHUSDT"): 1}


@pytest.mark.asyncio
async def test_two_blocked_symbols_are_told_apart():
    refusal = {"status": "rejected", "reason": "opposite_position_open"}
    outcome = "skip_opposite_position_open"
    assert await _record(refusal, "BTCUSDT") == {(outcome, "BTCUSDT"): 1}
    assert await _record(refusal, "XRPUSDT") == {(outcome, "XRPUSDT"): 1}


@pytest.mark.asyncio
async def test_symbols_that_are_not_configured_share_one_label():
    size = len(_refusals())
    for i in range(50):
        changed = await _record({"status": "duplicate"}, f"NEW{i}USDT")
        assert changed == {("skip_duplicate", "other"): 1}
    assert len(_refusals()) == size


@pytest.mark.asyncio
async def test_an_unknown_reason_adds_no_series():
    size = len(_refusals())
    changed = await _record({"status": "rejected", "reason": "text of the day"})
    assert changed == {("skip_other", "ETHUSDT"): 1}
    assert len(_refusals()) == size


@pytest.mark.parametrize(
    "result",
    [
        {"status": "executed", "execution_result": {"status": "filled"}},
        {"status": "risk_rejected", "execution_result": {"status": "rejected"}},
        {"status": "error"},
    ],
)
@pytest.mark.asyncio
async def test_signals_that_became_orders_or_failed_are_not_refusals(result):
    assert await _record(result) == {}


def test_every_series_exists_from_the_start_and_stays_under_300():
    symbols = {symbol for _, symbol in _refusals()}
    assert symbols == {*SUPPORTED_SYMBOLS, "other"}
    assert len(_refusals()) == 22 * 11


def test_a_longer_symbol_list_stays_under_300_series():
    limit = getattr(dispatcher_module, "_refusal_symbols", frozenset)
    outcomes = {outcome for outcome, _ in _refusals()}
    chosen = limit([" S0USDT", "", *(f"S{i}USDT" for i in range(100))])
    assert "S0USDT" in chosen
    assert 0 < len(outcomes) * (len(chosen) + 1) < 300


@pytest.mark.asyncio
async def test_the_outcome_counter_keeps_its_labels():
    before = REGISTRY.get_sample_value(OUTCOMES, {"outcome": "skip_hold"}) or 0
    await _record({"status": "hold"})
    after = REGISTRY.get_sample_value(OUTCOMES, {"outcome": "skip_hold"})
    assert after == before + 1
