"""Exit fill events carry the exchange realized profit ``rp`` (petrosa-tradeengine#891)."""

from __future__ import annotations

from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from tests.test_oco_algo_cancel_650 import (  # noqa: F401  (fixtures)
    SYMBOL,
    _explicit_mode,
    _no_backoff,
    clean_strategy_positions,
    client,
    oco,
)
from tests.test_oco_exit_order_id_838 import _strategy_row
from tradeengine.dispatcher import Dispatcher, OCOManager
from tradeengine.strategy_position_manager import strategy_position_manager


@pytest.fixture
def dispatcher():
    d = Dispatcher.__new__(Dispatcher)
    d.logger = MagicMock()
    d.oco_manager = OCOManager.__new__(OCOManager)
    d.oco_manager.logger = MagicMock()
    d.oco_manager.active_oco_pairs = {}
    d.position_manager = MagicMock()
    d.position_manager.record_position_close = AsyncMock()
    return d


def _market_exit(**over):
    order = {
        "s": "BTCUSDT",
        "i": 1234,
        "t": 5678,
        "X": "FILLED",
        "S": "SELL",
        "o": "MARKET",
        "R": True,
        "ps": "LONG",
        "L": "49000",
        "l": "0.01",
        "n": "0.02",
        "N": "USDT",
        "rp": "-3.2",
        "T": 1716163200123,
    }
    order.update(over)
    return order


async def _publish_exit(dispatcher, order):
    fake_spm = MagicMock()
    fake_spm.get_all_open_strategy_positions.return_value = [
        {"symbol": "BTCUSDT", "side": "LONG", "strategy_id": "s1", "decision_id": "d"}
    ]
    with (
        patch("tradeengine.dispatcher.execution_event_publisher") as pub,
        patch(
            "tradeengine.strategy_position_manager.strategy_position_manager", fake_spm
        ),
    ):
        pub.publish = AsyncMock(return_value=True)
        await dispatcher._on_user_data_fill(order)
    return pub


@pytest.mark.asyncio
async def test_protective_fill_publishes_pnl_from_rp(dispatcher):
    pub = await _publish_exit(dispatcher, _market_exit())
    kw = pub.publish.await_args.kwargs
    assert kw["extra"]["pnl"] == -3.2
    assert kw["extra"]["trade_id"] == "5678"
    assert kw["extra"]["trade_ids"] == ["5678"]
    assert isinstance(kw["extra"]["pnl"], float)


@pytest.mark.asyncio
async def test_protective_fill_without_rp_has_no_pnl(dispatcher):
    order = _market_exit()
    del order["rp"]
    pub = await _publish_exit(dispatcher, order)
    assert pub.publish.await_args.kwargs["extra"]["pnl"] is None


@pytest.mark.asyncio
async def test_protective_fill_with_zero_rp_keeps_the_zero(dispatcher):
    pub = await _publish_exit(dispatcher, _market_exit(rp="0"))
    assert pub.publish.await_args.kwargs["extra"]["pnl"] == 0.0


@pytest.mark.asyncio
async def test_oco_event_and_protective_event_for_one_order_publish_once(dispatcher):
    from tradeengine.services.execution_event_publisher import (
        ExecutionEventPublisher,
    )

    publisher = ExecutionEventPublisher.__new__(ExecutionEventPublisher)
    publisher._published_idempotency_keys = set()
    publisher._ensure_connected = AsyncMock(return_value=AsyncMock())
    publisher._build_subject = lambda sid: f"execution.events.{sid}"
    sent = []
    publisher._ensure_connected.return_value.publish = AsyncMock(
        side_effect=lambda subject, data: sent.append(data)
    )
    closure = {"decision_id": "d", "side": "LONG"}
    with (
        patch("tradeengine.dispatcher.execution_event_publisher", publisher),
        patch(
            "tradeengine.strategy_position_manager.strategy_position_manager",
            MagicMock(
                get_all_open_strategy_positions=lambda: [
                    {"symbol": "BTCUSDT", "side": "LONG", "strategy_id": "s1"}
                ]
            ),
        ),
    ):
        await dispatcher._on_user_data_fill(_market_exit())
        await dispatcher.oco_manager._emit_oco_exit_filled_event(
            closure=closure,
            strategy_id="s1",
            symbol="BTCUSDT",
            exit_price=49000.0,
            filled_quantity=0.01,
            pnl=-3.2,
            filled_order_id="1234",
            close_reason="stop_loss",
        )
    assert len(sent) == 1


def _row_and_fill_leg(client, sl_first: bool = True):
    sl_id = client.add_algo_order(
        symbol=SYMBOL, orderType="STOP_MARKET", quantity="82.8", triggerPrice="3.6"
    )
    tp_id = client.add_algo_order(
        symbol=SYMBOL,
        orderType="TAKE_PROFIT_MARKET",
        quantity="82.8",
        triggerPrice="4.4",
    )
    return sl_id, tp_id


@pytest.mark.asyncio
async def test_unresolved_oco_exit_uses_the_stream_rp(
    oco: OCOManager, client, clean_strategy_positions
):
    sl_id, tp_id = _row_and_fill_leg(client)
    assert await oco.reconcile_from_exchange() == 1
    clean_strategy_positions["spid-dot"] = _strategy_row(tp_id, sl_id)
    oco.note_exit_rp("99", "-7.5", f"{SYMBOL}_LONG", 4242)  # stream: actual order id
    close_mock = AsyncMock(return_value={"decision_id": "d1", "side": "LONG"})
    with (
        patch.object(strategy_position_manager, "close_strategy_position", close_mock),
        patch("tradeengine.dispatcher.execution_event_publisher") as pub,
    ):
        pub.publish = AsyncMock(return_value=True)
        client.fill_leg(sl_id, 0.0)  # the fake cannot resolve the algo order
        await oco._monitor_iteration()
    extra = pub.publish.await_args.kwargs["extra"]
    assert extra["pnl"] == -7.5
    assert extra["trade_id"] == "4242"
    assert extra["trade_ids"] == ["4242"]
    # same key as the protective event of stream order 99, so one exit publishes once
    assert pub.publish.await_args.kwargs["idempotency_key"] == "exit_fill:99"
    assert close_mock.await_args.kwargs["pnl_unknown"] is True


@pytest.mark.asyncio
async def test_unresolved_oco_exit_without_rp_stays_null(
    oco: OCOManager, client, clean_strategy_positions
):
    sl_id, tp_id = _row_and_fill_leg(client)
    assert await oco.reconcile_from_exchange() == 1
    clean_strategy_positions["spid-dot"] = _strategy_row(tp_id, sl_id)
    close_mock = AsyncMock(return_value={"decision_id": "d1", "side": "LONG"})
    with (
        patch.object(strategy_position_manager, "close_strategy_position", close_mock),
        patch("tradeengine.dispatcher.execution_event_publisher") as pub,
    ):
        pub.publish = AsyncMock(return_value=True)
        client.fill_leg(sl_id, 0.0)
        await oco._monitor_iteration()
    assert pub.publish.await_args.kwargs["extra"]["pnl"] is None


def test_stale_side_rp_is_not_used():
    m = OCOManager.__new__(OCOManager)
    m.note_exit_rp("1", "5", "X_LONG")
    with patch("tradeengine.dispatcher.time.monotonic", return_value=1e9):
        assert m.exit_rp("2", side_key="X_LONG") is None
    assert m.exit_rp("1") == (5.0, "1", None, [])


def _trade(order_id, trade_id, rp, status="PARTIALLY_FILLED"):
    return _market_exit(i=order_id, t=trade_id, rp=rp, X=status)


@pytest.mark.asyncio
async def test_three_trade_exit_publishes_summed_pnl_and_every_trade_id_once(
    dispatcher,
):
    for t, rp in ((11, "-1.5"), (12, "-2.0"), (13, "-0.5")):
        dispatcher._on_user_data_trade(_trade(777, t, rp))
    # the FILLED update repeats the last trade: it must not count twice
    pub = await _publish_exit(dispatcher, _trade(777, 13, "-0.5", "FILLED"))
    assert pub.publish.await_count == 1
    kw = pub.publish.await_args.kwargs
    assert kw["extra"]["pnl"] == pytest.approx(-4.0)
    assert kw["extra"]["trade_ids"] == ["11", "12", "13"]
    assert kw["extra"]["trade_id"] == "13"
    assert kw["idempotency_key"] == "exit_fill:777"


@pytest.mark.asyncio
async def test_single_trade_exit_is_unchanged(dispatcher):
    pub = await _publish_exit(dispatcher, _market_exit())
    extra = pub.publish.await_args.kwargs["extra"]
    assert extra["pnl"] == -3.2
    assert extra["trade_ids"] == ["5678"]


def test_side_fallback_with_two_exits_in_window_is_refused():
    m = OCOManager.__new__(OCOManager)
    m.note_exit_rp("1", "5", "X_LONG", 1)
    m.note_exit_rp("2", "-9", "X_LONG", 2)
    assert m.exit_rp("99", side_key="X_LONG") is None


def test_side_fallback_takes_one_exit_once_and_never_a_claimed_one():
    m = OCOManager.__new__(OCOManager)
    m.note_exit_rp("1", "5", "X_LONG", 1)
    m.note_exit_rp("1", "2", "X_LONG", 2)
    assert m.exit_rp("99", side_key="X_LONG") == (7.0, "1", "2", ["1", "2"])
    assert m.exit_rp("98", side_key="X_LONG") is None  # claimed by the first exit


@pytest.mark.asyncio
async def test_unmatched_oco_exit_with_two_candidates_publishes_null_pnl_with_reason(
    oco: OCOManager, client, clean_strategy_positions
):
    sl_id, tp_id = _row_and_fill_leg(client)
    assert await oco.reconcile_from_exchange() == 1
    clean_strategy_positions["spid-dot"] = _strategy_row(tp_id, sl_id)
    oco.note_exit_rp("98", "-1", f"{SYMBOL}_LONG", 1)
    oco.note_exit_rp("99", "-7.5", f"{SYMBOL}_LONG", 2)
    close_mock = AsyncMock(return_value={"decision_id": "d1", "side": "LONG"})
    with (
        patch.object(strategy_position_manager, "close_strategy_position", close_mock),
        patch("tradeengine.dispatcher.execution_event_publisher") as pub,
    ):
        pub.publish = AsyncMock(return_value=True)
        client.fill_leg(sl_id, 0.0)
        await oco._monitor_iteration()
    extra = pub.publish.await_args.kwargs["extra"]
    assert extra["pnl"] is None
    assert extra["pnl_unavailable_reason"] == "no_exact_exit_rp"


def test_exit_rp_maps_stay_bounded():
    m = OCOManager.__new__(OCOManager)
    with patch("tradeengine.dispatcher.time.monotonic", return_value=1000.0):
        for i in range(600):
            m.note_exit_rp(str(i), "1", "X_LONG", i)
    assert len(m._exit_rp) == 512
    assert set(m._exit_rp_by_side["X_LONG"]) <= set(m._exit_rp)
    with patch("tradeengine.dispatcher.time.monotonic", return_value=1200.0):
        m.note_exit_rp("new", "1", "X_LONG", 1)
    assert list(m._exit_rp_by_side["X_LONG"]) == ["new"]  # older than 120 s dropped
    m.claim_exit_rp("new")
    assert m._exit_rp_by_side["X_LONG"] == {}
    m.note_exit_rp("new", "2", "X_LONG", 2)  # late trade of a claimed exit
    assert m._exit_rp_by_side["X_LONG"] == {}
