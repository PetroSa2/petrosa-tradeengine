"""Net exposure cap: a breach is rechecked on fresh exchange positions and risk inputs before it rejects (#883)."""

import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest

from tests.test_exposure_caps_731 import _gate, _inputs, _manager, _order
from tradeengine import position_manager as module
from tradeengine.metrics import net_exposure_cap_ratio, net_exposure_ratio

GHOST = {"BTCUSDT": {"gross": 800.0, "net": 800.0, "long": 800.0, "short": 0.0}}
BTC_ROW = {
    "symbol": "BTCUSDT",
    "positionSide": "LONG",
    "positionAmt": "0.01",
    "markPrice": "80000",
}


def _pm(monkeypatch, raw, ghost=GHOST):
    pm = _gate(monkeypatch, "enforce")
    pm.get_notional_by_symbol = lambda: ghost
    pm.exchange = SimpleNamespace(get_position_info=AsyncMock(return_value=raw))
    # the refresh must not reach data-manager
    module.risk_inputs_cache.refresh = AsyncMock()
    return pm


def _gate_once(pm, order):
    """One order through the cap, then the verify step, as check_position_limits does."""
    if pm._check_exposure_caps(order, 250.0, 1000.0):
        return True
    return pm._cap_rejection == "net_exposure_cap" and asyncio.run(
        pm._verify_net_cap_breach(order, 250.0, 1000.0)
    )


def test_stale_exposure_after_a_close_clears_without_a_restart(monkeypatch):
    pm = _pm(
        monkeypatch, raw=[]
    )  # the cached book still holds 80% net, the exchange is flat
    order = _order("BTCUSDT", amount=0.001, price=250000.0)
    assert pm._check_exposure_caps(order, 250.0, 1000.0) is False
    assert pm._cap_rejection == "net_exposure_cap"
    assert _gate_once(pm, order) is True
    pm.exchange.get_position_info.assert_awaited_once()


def test_a_real_breach_is_confirmed_and_rejected(monkeypatch):
    pm = _pm(monkeypatch, raw=[BTC_ROW])  # 0.01 x 80000 = 800 on the exchange too
    order = _order("BTCUSDT", amount=0.001, price=250000.0)
    assert _gate_once(pm, order) is False
    assert pm._cap_rejection == "net_exposure_cap"


def test_a_failed_fetch_keeps_the_rejection(monkeypatch):
    pm = _pm(monkeypatch, raw=[])
    pm.exchange.get_position_info.side_effect = RuntimeError("binance down")
    assert _gate_once(pm, _order("BTCUSDT", amount=0.001, price=250000.0)) is False


def test_the_verify_runs_once_per_window_not_once_per_order(monkeypatch):
    clock = [1000.0]
    monkeypatch.setattr(module, "time", SimpleNamespace(monotonic=lambda: clock[0]))
    pm = _pm(monkeypatch, raw=[BTC_ROW])
    order = _order("BTCUSDT", amount=0.001, price=250000.0)
    results = [_gate_once(pm, order) for _ in range(10)]
    assert results == [False] * 10
    assert pm.exchange.get_position_info.await_count == 1
    clock[0] += module.NET_CAP_VERIFY_SECONDS + 1
    pm.exchange.get_position_info.return_value = []  # closed on the exchange since
    assert _gate_once(pm, order) is True
    assert pm.exchange.get_position_info.await_count == 2


def test_the_cap_check_publishes_the_exposure_and_the_cap(monkeypatch):
    pm = _pm(monkeypatch, raw=[])
    pm._check_exposure_caps(
        _order("BTCUSDT", amount=0.001, price=250000.0), 250.0, 1000.0
    )
    assert net_exposure_ratio._value.get() == pytest.approx(0.8)
    assert net_exposure_cap_ratio.labels(source="derived")._value.get() > 0


def test_exchange_rows_become_signed_notional():
    rows = [
        BTC_ROW,
        {
            "symbol": "ETHUSDT",
            "positionSide": "SHORT",
            "positionAmt": "-2",
            "markPrice": "100",
        },
        {
            "symbol": "BNBUSDT",
            "positionSide": "LONG",
            "positionAmt": "0",
            "markPrice": "5",
        },
    ]
    out = module._notional_from_exchange(rows)
    assert out["BTCUSDT"]["net"] == pytest.approx(800.0)
    assert out["ETHUSDT"]["net"] == pytest.approx(-200.0)
    assert "BNBUSDT" not in out


# --- through the real check_position_limits -------------------------------------------------------


def _limits(monkeypatch, raw, ghost=GHOST, increasing=True):
    pm = _pm(monkeypatch, raw, ghost)
    monkeypatch.setattr(module, "RISK_MANAGEMENT_ENABLED", True)
    monkeypatch.setattr(module, "TE_EXCHANGE_TRUTH_STORE_ENABLED", "off")
    pm._get_allowed_symbols = AsyncMock(return_value=[])
    pm._refresh_portfolio_value = AsyncMock(return_value=True)
    pm._refresh_positions_from_data_manager = AsyncMock(return_value=True)
    pm.check_algo_order_limits = AsyncMock(return_value=True)
    pm._calculate_portfolio_exposure = MagicMock(return_value=0.0)
    pm._portfolio_exposure_refresh_failed = False
    pm.total_portfolio_value = 1000.0
    pm.max_position_size_pct = 1.0
    pm.exchange_truth_store = None
    pm.positions = {}
    pm._order_increases_exposure = lambda o: increasing
    order = _order("BTCUSDT", amount=0.001, price=250000.0)
    order.reduce_only = not increasing
    order.position_size_pct = None
    order.type = "limit"
    return pm, order


def _verified(outcome):
    from tradeengine.metrics import net_exposure_verify_total

    return net_exposure_verify_total.labels(outcome=outcome)._value.get()


@pytest.mark.asyncio
async def test_gate_allows_a_stale_book_when_the_exchange_is_flat(monkeypatch):
    pm, order = _limits(monkeypatch, raw=[])
    before = _verified("cleared")
    assert await pm.check_position_limits(order) is True
    assert _verified("cleared") == before + 1


@pytest.mark.asyncio
async def test_gate_rejects_a_real_breach(monkeypatch):
    pm, order = _limits(monkeypatch, raw=[BTC_ROW])
    before = _verified("confirmed")
    assert await pm.check_position_limits(order) is False
    assert pm.rejection_reason == "net_exposure_cap"
    assert _verified("confirmed") == before + 1


@pytest.mark.asyncio
async def test_gate_rejects_when_the_recheck_errors(monkeypatch):
    pm, order = _limits(monkeypatch, raw=[])
    pm.exchange.get_position_info.side_effect = RuntimeError("binance down")
    before = _verified("failed")
    assert await pm.check_position_limits(order) is False
    assert pm.rejection_reason == "net_exposure_cap"
    assert _verified("failed") == before + 1


@pytest.mark.asyncio
async def test_gate_rejects_when_the_recheck_times_out(monkeypatch):
    monkeypatch.setattr(module, "NET_CAP_VERIFY_TIMEOUT_SECONDS", 0.05)
    pm, order = _limits(monkeypatch, raw=[])

    async def slow():
        await asyncio.sleep(0.5)
        return []  # without the timeout this would clear the breach

    pm.exchange.get_position_info = slow
    assert await pm.check_position_limits(order) is False
    assert pm.rejection_reason == "net_exposure_cap"


@pytest.mark.asyncio
async def test_a_collapsed_cap_recovers_after_the_risk_inputs_refresh(monkeypatch):
    pm, order = _limits(
        monkeypatch,
        raw=[{**BTC_ROW, "positionAmt": "0.002"}],  # 160 on the exchange: 16% net
        ghost={"BTCUSDT": {"gross": 160.0, "net": 160.0, "long": 160.0, "short": 0.0}},
    )
    cache = module.risk_inputs_cache
    cache.inputs = _inputs({"BTCUSDT": 0.5, "ETHUSDT": 0.025, "BCHUSDT": 0.062})

    async def refresh():
        cache.inputs = _inputs()

    cache.refresh = refresh
    assert await pm.check_position_limits(order) is True


@pytest.mark.asyncio
async def test_another_cap_still_rejects_after_the_net_breach_clears(monkeypatch):
    pm, order = _limits(monkeypatch, raw=[])
    pm.stop_risk_usd = lambda: 100.0  # over 3% of 1000
    assert await pm.check_position_limits(order) is False
    assert pm.rejection_reason == "stop_risk_budget"


@pytest.mark.asyncio
async def test_a_non_net_cap_is_not_rechecked(monkeypatch):
    longs_and_shorts = {
        "BTCUSDT": {"gross": 800.0, "net": 800.0, "long": 800.0, "short": 0.0},
        "ETHUSDT": {"gross": 800.0, "net": -800.0, "long": 0.0, "short": 800.0},
    }
    pm, order = _limits(monkeypatch, raw=[], ghost=longs_and_shorts)
    assert await pm.check_position_limits(order) is False
    assert pm.rejection_reason == "symbol_exposure_cap"
    pm.exchange.get_position_info.assert_not_awaited()


@pytest.mark.asyncio
async def test_a_reducing_order_is_untouched(monkeypatch):
    pm, order = _limits(monkeypatch, raw=[], increasing=False)
    assert await pm.check_position_limits(order) is True
    pm.exchange.get_position_info.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("bad", [{"markPrice": "0"}, {"markPrice": ""}, {}])
async def test_a_row_without_a_mark_price_is_rejected(monkeypatch, bad):
    row = {k: v for k, v in BTC_ROW.items() if k != "markPrice"} | bad
    pm, order = _limits(monkeypatch, raw=[row])
    before = _verified("failed")
    assert await pm.check_position_limits(order) is False
    assert _verified("failed") == before + 1


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "bad",
    [
        {"markPrice": "nan"},
        {"markPrice": "inf"},
        {"markPrice": "0", "notional": "nan"},
        {"markPrice": "0", "notional": "-inf"},
        {"markPrice": "0", "notional": "0", "entryPrice": "nan"},
        {"markPrice": "0", "notional": "0", "entryPrice": "inf"},
        {"positionAmt": "nan"},
        {"positionAmt": "inf"},
        # a non-finite mark next to a tiny notional would otherwise clear the breach
        {"markPrice": "nan", "notional": "1"},
        # finite inputs whose product overflows to inf
        {"positionAmt": "1e300", "markPrice": "1e300"},
    ],
)
async def test_a_non_finite_exchange_value_is_rejected(monkeypatch, bad):
    pm, order = _limits(monkeypatch, raw=[{**BTC_ROW, **bad}])
    before = _verified("failed")
    assert await pm.check_position_limits(order) is False
    assert _verified("failed") == before + 1


def test_a_row_without_a_mark_price_uses_notional_then_entry_price():
    base = {"symbol": "BTCUSDT", "positionSide": "LONG", "positionAmt": "0.01"}
    by_notional = module._notional_from_exchange([{**base, "notional": "800"}])
    by_entry = module._notional_from_exchange([{**base, "entryPrice": "80000"}])
    assert by_notional["BTCUSDT"]["net"] == pytest.approx(800.0)
    assert by_entry["BTCUSDT"]["net"] == pytest.approx(800.0)
    with pytest.raises(ValueError):
        module._notional_from_exchange([base])
