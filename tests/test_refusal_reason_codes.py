"""Every refusal names a fixed reason code; the sentence for people is in ``message``."""

import ast
import re
import time
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from petrosa_contracts import Signal

import tradeengine.dispatcher as dispatcher_module
from contracts.order import OrderSide, OrderType, TradeOrder
from tradeengine.dispatcher import Dispatcher, _signal_outcome
from tradeengine.leverage_bound_guard import LeverageBoundGuard
from tradeengine.metrics import risk_rejections_total, signal_outcomes_total
from tradeengine.signal_aggregator import (
    DeterministicProcessor,
    LLMProcessor,
    MLProcessor,
)

CODE = re.compile(r"[a-z][a-z0-9_]{2,63}")
REFUSED = {
    "rejected",
    "aborted",
    "duplicate",
    "skipped_duplicate",
    "hold",
    "lock_unavailable",
}


def _signal(**changes: Any) -> Signal:
    fields: dict[str, Any] = {
        "strategy_id": "iceberg_detector",
        "symbol": "BTCUSDT",
        "action": "buy",
        "confidence": 0.8,
        "price": 50000.0,
        "current_price": 50000.0,
        "quantity": 0.01,
        "timeframe": "15m",
        "source": "petrosa-cio",
        "strategy": "iceberg_detector",
        "decision_id": "d-1",
        "timestamp": datetime.now(UTC),
    }
    return Signal(**{**fields, **changes})


@pytest.fixture
def dispatcher(monkeypatch: Any) -> Dispatcher:
    made = Dispatcher()
    made.heartbeat_monitor = None
    monkeypatch.setattr(
        dispatcher_module.execution_event_publisher, "publish", AsyncMock()
    )
    return made


def _published() -> Any:
    return dispatcher_module.execution_event_publisher.publish.await_args.kwargs


async def _dispatch(dispatcher: Dispatcher, signal: Signal) -> tuple[Any, str]:
    """The result and the outcome label that its dispatch counted."""

    def counts() -> dict[str, float]:
        return {
            s.labels["outcome"]: s.value
            for s in signal_outcomes_total.collect()[0].samples
            if s.name.endswith("_total")
        }

    before = counts()
    result = await dispatcher.dispatch(signal)
    changed = [k for k, v in counts().items() if v != before.get(k, 0)]
    assert len(changed) == 1
    return result, changed[0]


@pytest.mark.asyncio
async def test_the_cooldown_has_a_fixed_code_and_its_own_outcome(dispatcher):
    dispatcher._get_existing_position_quantity = MagicMock(return_value=0.01)
    dispatcher.last_accumulation_time[("BTCUSDT", "LONG")] = time.time() - 60
    dispatcher.process_signal = AsyncMock()

    result, outcome = await _dispatch(dispatcher, _signal())

    assert outcome == "skip_accumulation_cooldown"
    assert result["status"] == "rejected"
    assert result["reason"] == "accumulation_cooldown"
    assert re.fullmatch(
        r"Accumulation cooldown active \(\d+s/\d+s\)", result["message"]
    )
    dispatcher.process_signal.assert_not_awaited()


@pytest.mark.asyncio
async def test_an_unauthorized_source_has_a_fixed_code_and_its_own_outcome(dispatcher):
    dispatcher.settings.enforce_cio_audit = True
    result, outcome = await _dispatch(dispatcher, _signal(source="rogue"))
    assert outcome == "skip_cio_enforcement_unauthorized_source"
    assert result["reason"] == "cio_enforcement_unauthorized_source"
    assert "'rogue' is not authorized" in result["message"]


@pytest.mark.asyncio
async def test_a_processor_refusal_reaches_the_outcome_and_the_event(dispatcher):
    result, outcome = await _dispatch(dispatcher, _signal(confidence=0.4))
    assert outcome == "skip_confidence_below_threshold"
    assert result["reason"] == "confidence_below_threshold"
    event = _published()
    assert event["reason"] == "confidence_below_threshold"
    assert event["extra"]["rejection_message"] == "Confidence below threshold"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("processor", "changes", "active", "resolution", "code"),
    [
        (DeterministicProcessor, {"confidence": 0.4}, {}, None, "confidence_below_threshold"),
        (DeterministicProcessor, {}, {"action": "sell"}, None, "conflicting_signal_stronger"),
        (DeterministicProcessor, {}, {}, "strongest_wins", "same_direction_signal_stronger"),
        (DeterministicProcessor, {}, {}, "reject_duplicates", "same_direction_signal_exists"),
        (DeterministicProcessor, {}, {}, "accumulate", "max_accumulations_reached"),
        (MLProcessor, {"confidence": 0.4}, {}, None, "ml_confidence_too_low"),
        (MLProcessor, {}, {}, "strongest_wins", "same_direction_signal_stronger"),
        (LLMProcessor, {"source": "rogue"}, {}, None, "llm_reasoning_missing"),
        (LLMProcessor, {}, {}, "reject_duplicates", "same_direction_signal_exists"),
    ],
)  # fmt: skip
async def test_processor_refusals(processor, changes, active, resolution, code):
    made = processor()
    made.position_mode_aware_conflicts = False
    made.same_direction_resolution = resolution
    others = (
        {
            f"s{i}": _signal(strategy_id=f"s{i}", confidence=0.95, **active)
            for i in range(20)
        }
        if active or resolution
        else {}
    )
    result = await made.process(_signal(**changes), others)
    assert result["status"] == "rejected"
    assert result["reason"] == code
    assert result["message"] and result["message"] != code
    assert _signal_outcome(result) == f"skip_{code}"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("config", "code", "detail"),
    [
        (
            {"leverage": 50, "max_leverage_bound": 10, "portfolio_leverage_cap": 0},
            "leverage_bound_exceeded",
            "50x exceeds operator bound 10x",
        ),
        (
            {"leverage": 10, "max_leverage_bound": 20, "portfolio_leverage_cap": 5},
            "portfolio_leverage_cap_exceeded",
            "would exceed cap 5x",
        ),
        ({"leverage": 10}, "leverage_bound_guard_error", "missing/invalid"),
    ],
)
async def test_leverage_refusals(dispatcher, config, code, detail):
    order = TradeOrder(
        symbol="BTCUSDT",
        type=OrderType.MARKET.value,
        side=OrderSide.BUY.value,
        amount=0.01,
        exchange="binance",
        strategy_metadata={"strategy_id": "iceberg_detector", "decision_id": "d-1"},
    )
    for sizing in (
        "_apply_probe_sizing",
        "_apply_risk_sizing",
        "_apply_max_usd_cap",
        "_apply_margin_precheck",
        "_apply_stop_floor_check",
    ):
        setattr(dispatcher, sizing, AsyncMock(return_value=None))
    dispatcher.position_manager.check_position_limits = AsyncMock(return_value=True)
    dispatcher.position_manager.check_daily_loss_limits = AsyncMock(return_value=True)
    dispatcher.leverage_bound_guard = LeverageBoundGuard()
    dispatcher._live_config_manager = MagicMock(
        return_value=MagicMock(get_config=AsyncMock(return_value=config))
    )
    dispatcher.execute_order = AsyncMock()
    counter = risk_rejections_total.labels(
        reason=code, symbol="BTCUSDT", exchange="binance"
    )
    before = counter._value.get()

    with patch("tradeengine.dispatcher.is_manual_halt_active", return_value=False):
        result = await dispatcher._execute_order_with_consensus(order)

    assert result["status"] == "rejected"
    assert result["reason"] == code
    assert detail in result["message"]
    assert counter._value.get() == before + 1
    assert _published()["reason"] == code
    dispatcher.execute_order.assert_not_awaited()


@pytest.mark.asyncio
async def test_the_detail_of_a_risk_refusal_reaches_the_caller(dispatcher):
    refusal = {
        "status": "rejected",
        "reason": "stop_floor_unplaceable",
        "message": "derived stop floor 6.1% exceeds the maximum",
        "rejection_source": "risk_check",
    }
    with patch("tradeengine.dispatcher.distributed_lock_manager") as lock:
        lock.execute_with_lock = AsyncMock(return_value=refusal)
        result = await dispatcher.dispatch(_signal())
    assert result["status"] == "risk_rejected"
    assert result["reason"] == "stop_floor_unplaceable"
    assert result.get("message") == "derived stop floor 6.1% exceeds the maximum"


@pytest.mark.asyncio
async def test_a_stale_signal_event_has_a_fixed_reason(monkeypatch):
    import json

    from tradeengine.consumer import SignalConsumer
    from tradeengine.services.execution_event_publisher import (
        execution_event_publisher,
    )

    publish = AsyncMock()
    monkeypatch.setattr(execution_event_publisher, "publish", publish)
    consumer = SignalConsumer()
    consumer.dispatcher = MagicMock(dispatch=AsyncMock())
    old = datetime.now(UTC) - timedelta(seconds=400)
    body = _signal().model_dump(mode="json") | {"timestamp": old.isoformat()}
    await consumer._message_handler(
        MagicMock(data=json.dumps(body).encode(), subject="signals.trading", reply="")
    )
    event = publish.await_args.kwargs
    assert event["reason"] == "stale_signal"
    assert event["extra"]["rejection_reason"] == "stale_signal"
    assert re.fullmatch(
        r"Signal age 40\d\.\ds exceeds 300s", event["extra"]["rejection_message"]
    )
    consumer.dispatcher.dispatch.assert_not_awaited()


def _refusals(module: str) -> list[tuple[int, ast.expr]]:
    """(line, reason expression) of every refusal dict in a module's source."""
    source = Path(dispatcher_module.__file__).with_name(module).read_text()
    found = []
    for node in ast.walk(ast.parse(source)):
        if not isinstance(node, ast.Dict):
            continue
        fields = {
            k.value: v
            for k, v in zip(node.keys, node.values, strict=True)
            if isinstance(k, ast.Constant)
        }
        status = fields.get("status")
        if (
            isinstance(status, ast.Constant)
            and status.value in REFUSED
            and "reason" in fields
        ):
            found.append((node.lineno, fields["reason"]))
    return found


@pytest.mark.parametrize("module", ["dispatcher.py", "signal_aggregator.py"])
def test_no_refusal_puts_a_sentence_in_its_reason(module):
    refusals = _refusals(module)
    assert len(refusals) > 5
    free_text = [
        (line, ast.unparse(reason))
        for line, reason in refusals
        if not isinstance(reason, ast.Name)
        and not (isinstance(reason, ast.Constant) and CODE.fullmatch(reason.value))
    ]
    assert free_text == []


def test_every_processor_code_has_its_own_outcome_label():
    codes = {
        r.value
        for _, r in _refusals("signal_aggregator.py")
        if isinstance(r, ast.Constant)
    }
    outcomes = {_signal_outcome({"status": "rejected", "reason": c}) for c in codes}
    assert outcomes == {f"skip_{c}" for c in codes}


def test_an_unknown_reason_cannot_add_a_label():
    for i in range(50):
        assert (
            _signal_outcome({"status": "rejected", "reason": f"new text {i}"})
            == "skip_other"
        )


def test_an_unknown_leverage_reason_cannot_add_a_label():
    code = getattr(dispatcher_module, "_leverage_reason_code", lambda reason: reason)
    assert {code(f"text {i}: detail") for i in range(50)} == {"leverage_bound_other"}
