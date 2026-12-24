import asyncio
from unittest.mock import AsyncMock, MagicMock

import pytest

from tradeengine.position_health_guard import check_position_stops


def _pos(
    spid="pos-1",
    symbol="BTCUSDT",
    side="LONG",
    sl_order_id=None,
    tp_order_id=None,
    stop_loss_price=None,
    take_profit_price=None,
    entry_quantity=0.01,
    entry_price=50000.0,
    strategy_id="strat-1",
    status="open",
):
    return {
        "strategy_position_id": spid,
        "symbol": symbol,
        "side": side,
        "sl_order_id": sl_order_id,
        "tp_order_id": tp_order_id,
        "stop_loss_price": stop_loss_price,
        "take_profit_price": take_profit_price,
        "entry_quantity": entry_quantity,
        "entry_price": entry_price,
        "strategy_id": strategy_id,
        "status": status,
    }


def _mocks(
    memory=None,
    mysql=None,
    exchange_raises=False,
    binance_open_ids=None,
    binance_verification_fails=False,
):
    spm = MagicMock()
    spm.get_all_open_strategy_positions.return_value = memory or []
    spm.close_strategy_position = AsyncMock()
    # AC3 of #480: when remediation captures a real algo-id, it
    # propagates back via set_strategy_position_orders.  Tests mock it
    # so propagation is observable without touching real validation.
    spm.set_strategy_position_orders = AsyncMock()

    pc = MagicMock()
    pc.get_open_positions = AsyncMock(return_value=mysql or [])

    exc = MagicMock()
    if exchange_raises:
        exc.execute = AsyncMock(side_effect=Exception("exchange error"))
    else:
        # AC3 of #480: remediation now requires the exchange response to
        # carry a real Binance algo-order ID (13+ digits) before declaring
        # sl/tp placement successful.  The default mock returns a real-
        # shaped id so success-path tests keep their original semantics;
        # the dedicated null-response test below shows the atomicity
        # contract in action.
        exc.execute = AsyncMock(return_value={"order_id": "1398104567890999"})
    # AC3 of #424: stops-health now verifies stored sl/tp ids against
    # the on-Binance open-order set; tests must seed this explicitly so
    # the verified-healthy path can be exercised.
    if binance_verification_fails:
        # #601: get_all_open_orders now raises on a Binance failure
        # instead of returning an empty set — see the "unknown" status
        # tests below.
        exc.get_all_open_orders = AsyncMock(
            side_effect=Exception("Binance 5xx: transient outage")
        )
    else:
        exc.get_all_open_orders = AsyncMock(return_value=set(binance_open_ids or []))

    pub = MagicMock()
    pub.publish = AsyncMock(return_value=True)

    return spm, pc, exc, pub


@pytest.mark.asyncio
async def test_all_healthy():
    # AC3 of #424: real Binance algo-order IDs (>=13 digit integers) AND
    # both must be in the on-Binance open-orders set before stops-health
    # may declare a position healthy.
    real_sl = "1398104567890123"
    real_tp = "1398104567890124"
    pos = _pos(sl_order_id=real_sl, tp_order_id=real_tp)
    spm, pc, exc, pub = _mocks(memory=[pos], binance_open_ids={real_sl, real_tp})

    resp = await check_position_stops(spm, pc, exc, pub)

    assert resp.violation_count == 0
    assert resp.healthy_count == 1
    assert resp.total_checked == 1
    assert resp.alarms_emitted == 0
    assert resp.positions[0].status == "healthy"
    assert resp.divergences == []
    exc.execute.assert_not_called()


class _ExchangeTruth:
    def __init__(self, positions, orders):
        self.positions = positions
        self.orders = orders

    async def get_position_info(self):
        return self.positions

    async def get_open_orders(self, symbol=None):
        return [order for order in self.orders if order["symbol"] == symbol]

    async def get_open_algo_orders(self, symbol=None):
        return []


@pytest.mark.asyncio
async def test_exchange_truth_counts_protected_partial_and_unprotected():
    positions = [
        {"symbol": "BTCUSDT", "positionAmt": "1", "positionSide": "LONG"},
        {"symbol": "ETHUSDT", "positionAmt": "-1", "positionSide": "SHORT"},
        {"symbol": "LTCUSDT", "positionAmt": "2", "positionSide": "LONG"},
    ]
    orders = [
        {
            "symbol": "BTCUSDT",
            "type": "STOP_MARKET",
            "side": "SELL",
            "positionSide": "LONG",
            "orderId": 1,
        },
        {
            "symbol": "BTCUSDT",
            "type": "TAKE_PROFIT_MARKET",
            "side": "SELL",
            "positionSide": "LONG",
            "orderId": 2,
        },
        {
            "symbol": "ETHUSDT",
            "type": "STOP_MARKET",
            "side": "BUY",
            "positionSide": "SHORT",
            "orderId": 3,
        },
    ]
    response = await check_position_stops(
        MagicMock(), MagicMock(), _ExchangeTruth(positions, orders), MagicMock()
    )
    assert response.total_checked == 3
    assert response.violation_count == 2
    assert [item.status for item in response.positions] == [
        "protected",
        "partial",
        "unprotected",
    ]


@pytest.mark.asyncio
async def test_exchange_truth_marks_sign_mismatch_malformed():
    exchange = _ExchangeTruth(
        [{"symbol": "BTCUSDT", "positionAmt": "-1", "positionSide": "LONG"}], []
    )
    response = await check_position_stops(
        MagicMock(), MagicMock(), exchange, MagicMock()
    )
    assert response.total_checked == 1
    assert response.violation_count == 1
    assert response.positions[0].status == "malformed"


class _FailingExchangeTruth(_ExchangeTruth):
    """Order or position reads raise, as on a 5xx or an error reply (#965)."""

    def __init__(self, positions, orders, fail_on, fail_symbol="BTCUSDT"):
        super().__init__(positions, orders)
        self.fail_on = fail_on
        self.fail_symbol = fail_symbol

    async def get_position_info(self):
        if self.fail_on == "positions":
            raise RuntimeError("position read failed")
        return await super().get_position_info()

    async def get_open_orders(self, symbol=None):
        if self.fail_on == "standard" and symbol == self.fail_symbol:
            raise ValueError("openOrders: unexpected reply type dict")
        return await super().get_open_orders(symbol)

    async def get_open_algo_orders(self, symbol=None):
        if self.fail_on == "algo" and symbol == self.fail_symbol:
            raise ValueError("openAlgoOrders: unexpected reply type dict")
        return await super().get_open_algo_orders(symbol)


@pytest.mark.asyncio
@pytest.mark.parametrize("fail_on", ["standard", "algo"])
async def test_exchange_truth_order_read_error_is_unknown_for_that_symbol(fail_on):
    positions = [
        {"symbol": "BTCUSDT", "positionAmt": "1", "positionSide": "LONG"},
        {"symbol": "BTCUSDT", "positionAmt": "-1", "positionSide": "SHORT"},
        {"symbol": "ETHUSDT", "positionAmt": "1", "positionSide": "LONG"},
    ]
    exchange = _FailingExchangeTruth(positions, [], fail_on)
    response = await check_position_stops(
        MagicMock(), MagicMock(), exchange, MagicMock()
    )
    assert [p.status for p in response.positions] == [
        "unknown",
        "unknown",
        "unprotected",
    ]
    assert response.total_checked == 3
    assert response.unknown_count == 2
    assert response.healthy_count == 0
    assert response.violation_count == 1
    assert response.alarms_emitted == 1


@pytest.mark.asyncio
async def test_exchange_truth_sign_mismatch_stays_a_violation_on_read_error():
    exchange = _FailingExchangeTruth(
        [{"symbol": "BTCUSDT", "positionAmt": "-1", "positionSide": "LONG"}],
        [],
        "algo",
    )
    response = await check_position_stops(
        MagicMock(), MagicMock(), exchange, MagicMock()
    )
    assert response.positions[0].status == "malformed"
    assert response.violation_count == 1
    assert response.unknown_count == 0


@pytest.mark.asyncio
async def test_exchange_truth_position_read_error_is_unknown_not_empty():
    spm, pc, _, pub = _mocks(memory=[_pos()])
    exchange = _FailingExchangeTruth([], [], "positions")
    response = await check_position_stops(spm, pc, exchange, pub)
    assert [p.status for p in response.positions] == ["unknown"]
    assert response.unknown_count == 1
    assert response.violation_count == 0
    assert response.healthy_count == 0
    # No fallback to stored positions: that path can remediate.
    spm.get_all_open_strategy_positions.assert_not_called()
    spm.close_strategy_position.assert_not_called()


@pytest.mark.asyncio
async def test_exchange_truth_ignores_empty_store():
    exchange = _ExchangeTruth(
        [{"symbol": "BTCUSDT", "positionAmt": "1", "positionSide": "LONG"}], []
    )
    response = await check_position_stops(
        MagicMock(), MagicMock(), exchange, MagicMock()
    )
    assert response.total_checked == 1


@pytest.mark.asyncio
async def test_missing_sl_remediation_success():
    pos = _pos(sl_order_id=None, tp_order_id="tp-1", stop_loss_price=45000.0)
    spm, pc, exc, pub = _mocks(memory=[pos])

    resp = await check_position_stops(spm, pc, exc, pub)

    assert resp.violation_count == 1
    assert resp.positions[0].remediation_outcome == "sl_placed"
    spm.close_strategy_position.assert_not_called()
    pub.publish.assert_not_called()
    exc.execute.assert_called_once()


@pytest.mark.asyncio
async def test_missing_tp_remediation_success():
    pos = _pos(sl_order_id="sl-1", tp_order_id=None, take_profit_price=55000.0)
    spm, pc, exc, pub = _mocks(memory=[pos])

    resp = await check_position_stops(spm, pc, exc, pub)

    assert resp.violation_count == 1
    assert resp.positions[0].remediation_outcome == "tp_placed"
    spm.close_strategy_position.assert_not_called()
    exc.execute.assert_called_once()


@pytest.mark.asyncio
async def test_missing_both_both_succeed():
    pos = _pos(
        sl_order_id=None,
        tp_order_id=None,
        stop_loss_price=45000.0,
        take_profit_price=55000.0,
    )
    spm, pc, exc, pub = _mocks(memory=[pos])

    resp = await check_position_stops(spm, pc, exc, pub)

    assert resp.violation_count == 1
    assert resp.positions[0].remediation_outcome == "both_placed"
    assert exc.execute.call_count == 2
    spm.close_strategy_position.assert_not_called()


@pytest.mark.asyncio
async def test_remediation_fails_closes_position():
    pos = _pos(sl_order_id=None, tp_order_id="tp-1", stop_loss_price=45000.0)
    spm, pc, exc, pub = _mocks(memory=[pos], exchange_raises=True)

    resp = await check_position_stops(spm, pc, exc, pub)

    assert resp.positions[0].remediation_outcome == "position_closed"
    assert resp.alarms_emitted >= 1
    spm.close_strategy_position.assert_called_once_with(
        strategy_position_id="pos-1",
        exit_price=50000.0,
        close_reason="force_closed_missing_stops",
    )
    pub.publish.assert_called_once()
    assert (
        pub.publish.call_args.kwargs["event_type"] == "position_force_closed_no_stops"
    )


@pytest.mark.asyncio
async def test_missing_price_skips_to_close():
    pos = _pos(sl_order_id=None, tp_order_id="tp-1", stop_loss_price=None)
    spm, pc, exc, pub = _mocks(memory=[pos])

    resp = await check_position_stops(spm, pc, exc, pub)

    exc.execute.assert_not_called()
    assert resp.positions[0].remediation_outcome == "position_closed"
    assert resp.alarms_emitted >= 1
    spm.close_strategy_position.assert_called_once()


@pytest.mark.asyncio
async def test_data_manager_only_position_detected():
    data_manager_pos = _pos(
        spid="data-manager-pos-1",
        sl_order_id=None,
        tp_order_id="tp-1",
        stop_loss_price=45000.0,
    )
    spm, pc, exc, pub = _mocks(memory=[], mysql=[data_manager_pos])

    resp = await check_position_stops(spm, pc, exc, pub)

    assert resp.violation_count == 1
    assert resp.positions[0].source == "data-manager"
    assert resp.positions[0].strategy_position_id == "data-manager-pos-1"


@pytest.mark.asyncio
async def test_empty_no_open_positions():
    spm, pc, exc, pub = _mocks(memory=[], mysql=[])

    resp = await check_position_stops(spm, pc, exc, pub)

    assert resp.total_checked == 0
    assert resp.violation_count == 0
    assert resp.alarms_emitted == 0
    assert len(resp.positions) == 0


# ---------------------------------------------------------------------------
# AC3 of #424 — Binance verification + divergences + Pydantic validator
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_h3_price_string_ids_are_not_healthy():
    """AC3 / H3 of #424: stored sl/tp IDs that are price strings (e.g.
    "2022.6338") must NOT be reported healthy regardless of memory
    state — they fail both the algo-ID shape check AND on-Binance
    presence. Mirrors test_h3_stops_health_must_verify_against_binance
    from the 2026-05-30 incident reproduction file."""
    pos = _pos(
        spid="repro-h3-1",
        symbol="ETHUSDT",
        side="LONG",
        sl_order_id="2022.6338",
        tp_order_id="2050.12",
        stop_loss_price=1980.0,
        take_profit_price=2060.0,
        entry_quantity=0.05,
        entry_price=2022.6338,
    )
    spm, pc, exc, pub = _mocks(memory=[pos], binance_open_ids=set())

    resp = await check_position_stops(spm, pc, exc, pub)

    assert resp.healthy_count == 0
    assert resp.violation_count == 1
    assert len(resp.divergences) == 1

    dv = resp.divergences[0]
    assert dv.strategy_position_id == "repro-h3-1"
    assert dv.symbol == "ETHUSDT"
    assert dv.sl_id_is_real_algo_id is False
    assert dv.tp_id_is_real_algo_id is False
    assert dv.sl_present_on_binance is False
    assert dv.tp_present_on_binance is False


@pytest.mark.asyncio
async def test_h3_real_ids_but_missing_on_binance_reports_divergence():
    """AC3: even with proper-shape IDs, a position is NOT healthy when
    Binance reports neither ID as open."""
    real_sl = "1398104567890123"
    real_tp = "1398104567890124"
    pos = _pos(
        sl_order_id=real_sl,
        tp_order_id=real_tp,
        stop_loss_price=45000.0,
        take_profit_price=55000.0,
    )
    # Binance returns an unrelated open order — neither stored ID present.
    spm, pc, exc, pub = _mocks(memory=[pos], binance_open_ids={"9999999999999"})

    resp = await check_position_stops(spm, pc, exc, pub)

    assert resp.healthy_count == 0
    assert resp.violation_count == 1
    assert len(resp.divergences) == 1
    dv = resp.divergences[0]
    assert dv.sl_id_is_real_algo_id is True
    assert dv.tp_id_is_real_algo_id is True
    assert dv.sl_present_on_binance is False
    assert dv.tp_present_on_binance is False


@pytest.mark.asyncio
async def test_h3_only_one_side_on_binance_reports_partial_divergence():
    """AC3: when only SL is on Binance and TP is missing, the position
    is unhealthy with sl_present=True / tp_present=False."""
    real_sl = "1398104567890123"
    real_tp = "1398104567890124"
    pos = _pos(
        sl_order_id=real_sl,
        tp_order_id=real_tp,
        stop_loss_price=45000.0,
        take_profit_price=55000.0,
    )
    # Only SL is on Binance.
    spm, pc, exc, pub = _mocks(memory=[pos], binance_open_ids={real_sl})

    resp = await check_position_stops(spm, pc, exc, pub)

    assert resp.healthy_count == 0
    assert len(resp.divergences) == 1
    dv = resp.divergences[0]
    assert dv.sl_present_on_binance is True
    assert dv.tp_present_on_binance is False


def test_risk_order_ids_validator_accepts_real_algo_ids():
    """AC3: Pydantic validator MUST accept 13+ digit integer-string IDs
    (Binance algo-order shape) and None."""
    from tradeengine.position_health_guard import RiskOrderIds

    ok = RiskOrderIds(sl_order_id="1398104567890123", tp_order_id=None)
    assert ok.sl_order_id == "1398104567890123"
    assert ok.tp_order_id is None


def test_risk_order_ids_validator_rejects_price_string():
    """AC3: Pydantic validator MUST reject price-shaped strings — the
    exact failure mode that produced 366 falsely-healthy positions on
    2026-05-30."""
    from pydantic import ValidationError

    from tradeengine.position_health_guard import RiskOrderIds

    with pytest.raises(ValidationError) as sl_exc:
        RiskOrderIds(sl_order_id="2022.6338", tp_order_id=None)
    assert "Binance algo-order ID" in str(sl_exc.value)

    with pytest.raises(ValidationError) as tp_exc:
        RiskOrderIds(sl_order_id=None, tp_order_id="2050.12")
    assert "Binance algo-order ID" in str(tp_exc.value)


def test_risk_order_ids_validator_rejects_short_integers():
    """AC3: a 5-digit number is shorter than any Binance algo-order ID
    — reject as well so debug placeholders cannot leak through."""
    from pydantic import ValidationError

    from tradeengine.position_health_guard import RiskOrderIds

    with pytest.raises(ValidationError) as exc:
        RiskOrderIds(sl_order_id="12345", tp_order_id=None)
    assert "Binance algo-order ID" in str(exc.value)


@pytest.mark.asyncio
async def test_set_strategy_position_orders_validates_via_pydantic():
    """AC3: the StrategyPositionManager setter rejects non-algo IDs at
    the boundary so future callers cannot reintroduce the bug."""
    from pydantic import ValidationError

    from tradeengine.strategy_position_manager import StrategyPositionManager

    spm = StrategyPositionManager()
    spm.strategy_positions = {
        "spid-1": {
            "strategy_position_id": "spid-1",
            "symbol": "BTCUSDT",
            "side": "LONG",
            "sl_order_id": None,
            "tp_order_id": None,
        }
    }

    # Real-shape IDs accepted + persisted in memory
    await spm.set_strategy_position_orders(
        strategy_position_id="spid-1",
        sl_order_id="1398104567890123",
        tp_order_id="1398104567890124",
    )
    assert spm.strategy_positions["spid-1"]["sl_order_id"] == "1398104567890123"
    assert spm.strategy_positions["spid-1"]["tp_order_id"] == "1398104567890124"

    # Price-shaped value rejected at the boundary
    with pytest.raises(ValidationError) as exc:
        await spm.set_strategy_position_orders(
            strategy_position_id="spid-1",
            sl_order_id="2022.6338",
        )
    assert "Binance algo-order ID" in str(exc.value)


# ---------------------------------------------------------------------------
# #601 — get_all_open_orders failure must never mass-flatten the book
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_601_binance_verification_failure_reports_unknown_not_divergence():
    """#601: a transient Binance failure (get_all_open_orders raises) must
    NOT be treated as "stops are missing" for every position — that mass
    stale_order_id divergence is what could trigger arm_or_flatten to
    flatten the whole book. Positions land in the explicit "unknown"
    status instead: no divergence, no violation, no remediation, no
    alarm."""
    real_sl = "1398104567890123"
    real_tp = "1398104567890124"
    positions = [
        _pos(
            spid=f"pos-{i}",
            sl_order_id=real_sl,
            tp_order_id=real_tp,
        )
        for i in range(5)
    ]
    spm, pc, exc, pub = _mocks(memory=positions, binance_verification_fails=True)
    alert = _alert()

    resp = await check_position_stops(spm, pc, exc, pub, alert_pub=alert)

    assert resp.total_checked == 5
    assert resp.violation_count == 0
    assert resp.healthy_count == 0
    assert resp.unknown_count == 5
    assert resp.divergences == []
    assert resp.alarms_emitted == 0
    assert all(p.status == "unknown" for p in resp.positions)
    assert all(p.remediation_outcome == "none" for p in resp.positions)
    spm.close_strategy_position.assert_not_called()
    exc.execute.assert_not_called()
    alert.publish.assert_not_called()


@pytest.mark.asyncio
async def test_601_unverifiable_price_string_ids_stay_unknown_not_healthy():
    """#601 related defect: when Binance verification is unavailable, a
    position must NOT be declared healthy purely because the locally
    stored IDs happen to look algo-id-shaped (the old "unverified_healthy"
    fail-open path) — that hid the #424 price-string bug. It must also not
    be force-closed. It lands in "unknown" regardless of local ID shape."""
    pos = _pos(
        sl_order_id="2022.6338",  # price-shaped, NOT a real algo id
        tp_order_id="2050.12",
        stop_loss_price=1980.0,
        take_profit_price=2060.0,
    )
    spm, pc, exc, pub = _mocks(memory=[pos], binance_verification_fails=True)

    resp = await check_position_stops(spm, pc, exc, pub)

    assert resp.unknown_count == 1
    assert resp.healthy_count == 0
    assert resp.violation_count == 0
    assert resp.positions[0].status == "unknown"
    spm.close_strategy_position.assert_not_called()
    exc.execute.assert_not_called()


# ---------------------------------------------------------------------------
# AC3 of #480 — Atomic boolean+order_id contract in remediation
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_ac3_480_remediation_with_null_order_id_does_not_lie():
    """AC3 of #480: if exchange.execute() succeeds but returns no real
    algo-id (the 2026-06-18 testnet symptom), the response must NOT
    claim has_sl_order=true while sl_order_id stays null.  Atomic
    contract: boolean and id are set together or not at all."""
    pos = _pos(
        sl_order_id=None,
        tp_order_id=None,
        stop_loss_price=45000.0,
        take_profit_price=55000.0,
    )
    spm, pc, exc, pub = _mocks(memory=[pos])
    # Override execute to return success-status but null order_id, which
    # is the exact failure mode the production logs surfaced.
    exc.execute = AsyncMock(return_value={"order_id": None, "status": "NEW"})

    resp = await check_position_stops(spm, pc, exc, pub)

    p = resp.positions[0]
    # The position must NOT be reported as protected — both sides
    # remained null, so the booleans must be false and remediation must
    # have escalated to force-close.
    assert p.has_sl_order is False
    assert p.has_tp_order is False
    assert p.sl_order_id is None
    assert p.tp_order_id is None
    assert p.remediation_outcome == "position_closed"
    spm.close_strategy_position.assert_called_once()
    # The strategy-position setter must NOT have been called with null
    # ids — the atomic contract is "set together or not at all".
    spm.set_strategy_position_orders.assert_not_called()


@pytest.mark.asyncio
async def test_ac3_480_remediation_with_real_id_propagates_atomically():
    """AC3 of #480: when remediation captures a real algo-id, the
    response must reflect (has_sl_order=True AND sl_order_id=<that id>)
    AND the id must be propagated back to the StrategyPositionManager
    so the next cycle is idempotent."""
    pos = _pos(
        sl_order_id=None, tp_order_id="1398104567890999", stop_loss_price=45000.0
    )
    spm, pc, exc, pub = _mocks(memory=[pos], binance_open_ids={"1398104567890999"})
    exc.execute = AsyncMock(return_value={"order_id": "1398111122223333"})

    resp = await check_position_stops(spm, pc, exc, pub)

    p = resp.positions[0]
    # AC3 atomic contract — both must be set in lockstep
    assert p.has_sl_order is True
    assert p.sl_order_id == "1398111122223333"
    assert p.remediation_outcome == "sl_placed"
    # Setter must have been called to propagate the captured id.
    spm.set_strategy_position_orders.assert_awaited_once()
    kwargs = spm.set_strategy_position_orders.call_args.kwargs
    assert kwargs["strategy_position_id"] == "pos-1"
    assert kwargs["sl_order_id"] == "1398111122223333"


@pytest.mark.asyncio
async def test_ac3_480_atomicity_preserved_even_if_setter_raises():
    """AC3 of #480: a manager-side failure mid-remediation must NOT
    create a (has_sl_order=True, sl_order_id=null) inconsistency.  The
    response variables are mirrored from the captured id BEFORE the
    setter is invoked so a setter exception is observability-only."""
    pos = _pos(
        sl_order_id=None,
        tp_order_id=None,
        stop_loss_price=45000.0,
        take_profit_price=55000.0,
    )
    spm, pc, exc, pub = _mocks(memory=[pos])
    # Return distinct real-shaped ids so we can verify which one ended
    # up in the response.
    sl_id = "1398111122220001"
    tp_id = "1398111122220002"
    exc.execute = AsyncMock(
        side_effect=[
            {"order_id": sl_id},
            {"order_id": tp_id},
        ]
    )
    spm.set_strategy_position_orders = AsyncMock(
        side_effect=RuntimeError("manager exploded")
    )

    resp = await check_position_stops(spm, pc, exc, pub)

    p = resp.positions[0]
    assert p.has_sl_order is True
    assert p.has_tp_order is True
    # Even though the setter raised, the response carries the captured
    # ids — atomicity holds end-to-end.
    assert p.sl_order_id == sl_id
    assert p.tp_order_id == tp_id
    assert p.remediation_outcome == "both_placed"


# ---------------------------------------------------------------------------
# #484 — stops-health alarm path must fire on EVERY violation, regardless of
# what remediation later claims. The 2026-06-18 testnet diagnosis surfaced
# violation_count=12 with alarms_emitted=0 because alarms only fired on the
# force-close branch. Alarms now route through the alerts.tradeengine.> NATS
# path (AlertsConsumer -> Telegram, petrosa_k8s#810).
# ---------------------------------------------------------------------------


def _alert(delivered: bool = True):
    """A stand-in alert publisher matching AlertPublisher.publish's kwargs."""
    a = MagicMock()
    a.publish = AsyncMock(return_value=delivered)
    return a


@pytest.mark.asyncio
async def test_ac5_484_single_null_sl_emits_exactly_one_alarm():
    """AC5: seed 1 position with a null SL order_id, hit stops-health, and
    assert exactly one alarm is emitted on the alerts.> path."""
    pos = _pos(
        sl_order_id=None, tp_order_id="1398104567890124", stop_loss_price=45000.0
    )
    spm, pc, exc, pub = _mocks(memory=[pos])
    alert = _alert()

    resp = await check_position_stops(spm, pc, exc, pub, alert_pub=alert)

    assert resp.violation_count == 1
    assert resp.alarms_emitted == 1
    alert.publish.assert_awaited_once()
    kwargs = alert.publish.call_args.kwargs
    # AC2: alert_name maps to the alerts.tradeengine.stops_health_violation subject
    assert kwargs["alert_name"] == "stops_health_violation"
    assert kwargs["severity"] == "critical"
    assert kwargs["payload"]["reason"] == "missing_sl"
    assert kwargs["payload"]["strategy_position_id"] == "pos-1"


@pytest.mark.asyncio
async def test_ac1_484_alarm_fires_even_when_remediation_reports_both_placed():
    """AC1: the exact production shape — positions missing BOTH stops while
    remediation "succeeds" (both_placed). Before #484 alarms_emitted stayed 0;
    now every violation raises an alarm regardless of remediation_outcome."""
    positions = [
        _pos(
            spid=f"pos-{i}",
            sl_order_id=None,
            tp_order_id=None,
            stop_loss_price=45000.0,
            take_profit_price=55000.0,
        )
        for i in range(3)
    ]
    spm, pc, exc, pub = _mocks(memory=positions)
    alert = _alert()

    resp = await check_position_stops(spm, pc, exc, pub, alert_pub=alert)

    assert resp.violation_count == 3
    assert resp.alarms_emitted == 3
    assert all(p.remediation_outcome == "both_placed" for p in resp.positions)
    assert alert.publish.await_count == 3
    assert all(
        c.kwargs["payload"]["reason"] == "both" for c in alert.publish.call_args_list
    )


@pytest.mark.asyncio
async def test_ac1_484_force_close_path_emits_single_alarm():
    """AC1: the force-close path (missing SL, no stop_loss_price) must raise
    exactly one alarm — not double-counted — and still publish the legacy
    force-close execution event for backward compatibility."""
    pos = _pos(sl_order_id=None, tp_order_id="1398104567890124", stop_loss_price=None)
    spm, pc, exc, pub = _mocks(memory=[pos])
    alert = _alert()

    resp = await check_position_stops(spm, pc, exc, pub, alert_pub=alert)

    assert resp.positions[0].remediation_outcome == "position_closed"
    assert resp.alarms_emitted == 1
    alert.publish.assert_awaited_once()
    # Backward compat: the force-close execution event is still published.
    pub.publish.assert_called_once()
    assert (
        pub.publish.call_args.kwargs["event_type"] == "position_force_closed_no_stops"
    )


@pytest.mark.asyncio
async def test_ac1_484_stale_order_id_divergence_alarms_with_reason():
    """AC1: a stored-id divergence (real-shape IDs not live on Binance) must
    alarm with reason=stale_order_id."""
    real_sl = "1398104567890123"
    real_tp = "1398104567890124"
    pos = _pos(
        sl_order_id=real_sl,
        tp_order_id=real_tp,
        stop_loss_price=45000.0,
        take_profit_price=55000.0,
    )
    spm, pc, exc, pub = _mocks(memory=[pos], binance_open_ids={"9999999999999"})
    alert = _alert()

    resp = await check_position_stops(spm, pc, exc, pub, alert_pub=alert)

    assert resp.alarms_emitted == 1
    assert len(resp.divergences) == 1
    alert.publish.assert_awaited_once()
    assert alert.publish.call_args.kwargs["payload"]["reason"] == "stale_order_id"


@pytest.mark.asyncio
async def test_ac3_484_emitted_counter_increments_on_delivery():
    """AC3: stops_health_alarm_emitted_total{reason} increments when the
    alarm is delivered to NATS."""
    from prometheus_client import REGISTRY

    name = "petrosa_tradeengine_stops_health_alarm_emitted_total"
    before = REGISTRY.get_sample_value(name, {"reason": "missing_sl"}) or 0.0

    pos = _pos(
        sl_order_id=None, tp_order_id="1398104567890124", stop_loss_price=45000.0
    )
    spm, pc, exc, pub = _mocks(memory=[pos])
    await check_position_stops(spm, pc, exc, pub, alert_pub=_alert(delivered=True))

    after = REGISTRY.get_sample_value(name, {"reason": "missing_sl"}) or 0.0
    assert after - before == 1.0


@pytest.mark.asyncio
async def test_ac3_484_suppressed_counter_increments_when_not_delivered():
    """AC3: stops_health_alarm_suppressed_total{reason} increments when the
    alarm is raised but NOT delivered (NATS disabled/unavailable) — the
    silencing is operator-visible. The alarm is still counted as raised so the
    AC1 invariant (violations>0 => alarms_emitted>0) holds."""
    from prometheus_client import REGISTRY

    name = "petrosa_tradeengine_stops_health_alarm_suppressed_total"
    before = REGISTRY.get_sample_value(name, {"reason": "both"}) or 0.0

    pos = _pos(
        sl_order_id=None,
        tp_order_id=None,
        stop_loss_price=45000.0,
        take_profit_price=55000.0,
    )
    spm, pc, exc, pub = _mocks(memory=[pos])
    resp = await check_position_stops(
        spm, pc, exc, pub, alert_pub=_alert(delivered=False)
    )

    after = REGISTRY.get_sample_value(name, {"reason": "both"}) or 0.0
    assert after - before == 1.0
    assert resp.alarms_emitted == 1


@pytest.mark.asyncio
async def test_484_no_alarm_emitted_when_all_healthy():
    """No violation => no alarm published and alarms_emitted stays 0."""
    real_sl = "1398104567890123"
    real_tp = "1398104567890124"
    pos = _pos(sl_order_id=real_sl, tp_order_id=real_tp)
    spm, pc, exc, pub = _mocks(memory=[pos], binance_open_ids={real_sl, real_tp})
    alert = _alert()

    resp = await check_position_stops(spm, pc, exc, pub, alert_pub=alert)

    assert resp.violation_count == 0
    assert resp.alarms_emitted == 0
    alert.publish.assert_not_called()


@pytest.mark.asyncio
async def test_484_alarm_publish_exception_never_breaks_endpoint():
    """The alarm path is best-effort: a publisher that raises must not break
    the endpoint, and the violation is counted as suppressed."""
    pos = _pos(
        sl_order_id=None, tp_order_id="1398104567890124", stop_loss_price=45000.0
    )
    spm, pc, exc, pub = _mocks(memory=[pos])
    alert = MagicMock()
    alert.publish = AsyncMock(side_effect=RuntimeError("nats exploded"))

    resp = await check_position_stops(spm, pc, exc, pub, alert_pub=alert)

    assert resp.violation_count == 1
    assert resp.alarms_emitted == 1


@pytest.mark.asyncio
async def test_get_mode_never_places_or_closes_orders():
    """The GET handler's read-only mode reports gaps without remediation."""
    pos = _pos(
        sl_order_id=None,
        tp_order_id=None,
        stop_loss_price=45000.0,
        take_profit_price=55000.0,
    )
    spm, pc, exc, pub = _mocks(memory=[pos])

    resp = await check_position_stops(spm, pc, exc, pub, remediate=False)

    assert resp.violation_count == 1
    exc.execute.assert_not_called()
    spm.close_strategy_position.assert_not_called()
