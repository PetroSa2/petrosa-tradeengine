"""#961: own entry fills whose WS FILLED beat the REST reply were published with no decision_id.

Live shape (24 h read, 67 of 67 unknown-strategy rows): the fill arrives about 70 ms before the
`placed` event, and ``exchange_order_id_to_signal`` is only filled after ``mark_entry_submitted``
returns, later than the 0.25 s retry. ``pending_entry_by_client_id`` is registered before the
order is sent and carries the signal, so the fill resolves from it by the client order id.
"""

from __future__ import annotations

from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from prometheus_client import REGISTRY


@pytest.fixture
def dispatcher():
    from tradeengine.dispatcher import Dispatcher

    d = Dispatcher.__new__(Dispatcher)
    d.logger = MagicMock()
    d.exchange_order_id_to_signal = {}
    d.order_to_signal = {}
    d.pending_entry_by_client_id = {}
    d.position_manager = MagicMock()
    d.position_manager.persist_entry_fill = AsyncMock(return_value=True)
    return d


def _fill(order_id: int = 16907048087, client_id: str = "petrosa-abc") -> dict:
    # ETHUSDT SELL entry in hedge mode, as the live stream sends it
    return {
        "s": "ETHUSDT",
        "i": order_id,
        "c": client_id,
        "X": "FILLED",
        "S": "SELL",
        "ps": "SHORT",
        "o": "MARKET",
        "R": False,
        "L": "1529.48",
        "l": "0.014",
        "z": "0.014",
        "n": "0.0086",
        "N": "USDT",
        "t": 777,
    }


def _signal(strategy_id: str = "spread_liquidity", decision_id: str = "dec-live"):
    sig = MagicMock()
    sig.strategy_id = strategy_id
    sig.decision_id = decision_id
    sig.current_price = 1529.31
    sig.target_price = None
    return sig


def _counter(origin: str) -> float:
    return (
        REGISTRY.get_sample_value(
            "tradeengine_unattributed_entry_fills_total", {"origin": origin}
        )
        or 0.0
    )


async def _run(dispatcher, order_obj, *, deferred: bool = False):
    fake_spm = MagicMock()
    fake_spm.get_strategy_position_by_entry_order_id.return_value = None
    with (
        patch("tradeengine.dispatcher.execution_event_publisher") as pub,
        patch(
            "tradeengine.strategy_position_manager.strategy_position_manager", fake_spm
        ),
        patch("tradeengine.dispatcher.asyncio.sleep", new=AsyncMock()),
    ):
        pub.publish = AsyncMock(return_value=True)
        await dispatcher._on_user_data_fill(order_obj, _deferred=deferred)
    return pub


def _warned(dispatcher) -> bool:
    return any(
        "has no decision_id" in c.args[0]
        for c in dispatcher.logger.warning.call_args_list
    )


@pytest.mark.asyncio
async def test_fill_before_rest_reply_resolves_from_pending_entry(dispatcher):
    """Case B: signal map empty after the retry, pending entry present."""
    dispatcher.pending_entry_by_client_id["petrosa-abc"] = {
        "position_id": "pos-1",
        "signal": _signal(),
    }
    pub = await _run(dispatcher, _fill())

    kw = pub.publish.await_args.kwargs
    assert kw["strategy_id"] == "spread_liquidity"
    assert kw["decision_id"] == "dec-live"
    row = dispatcher.position_manager.persist_entry_fill.await_args.args[0]
    assert row["strategy_id"] == "spread_liquidity"
    assert row["decision_id"] == "dec-live"
    assert not _warned(dispatcher)


@pytest.mark.asyncio
async def test_deferred_pass_keeps_real_strategy_on_the_row(dispatcher):
    """Case F: the map entry is gone after the first pass; the row must not get strategy unknown."""
    dispatcher.pending_entry_by_client_id["petrosa-abc"] = {
        "position_id": "pos-1",
        "signal": _signal(),
    }
    await _run(dispatcher, _fill(), deferred=True)

    row = dispatcher.position_manager.persist_entry_fill.await_args.args[0]
    assert row["strategy_id"] == "spread_liquidity"
    assert not _warned(dispatcher)


@pytest.mark.asyncio
async def test_unregistered_fill_is_tagged_counted_once_and_never_writes_unknown(
    dispatcher,
):
    """An order the engine never registered: origin tag, one count, no strategy_id=unknown on the row."""
    dispatcher.pending_entry_by_client_id["petrosa-abc"] = {"position_id": "pos-1"}
    before = _counter("pending_entry_without_signal")
    pub = await _run(dispatcher, _fill())
    await _run(dispatcher, _fill(), deferred=True)

    assert pub.publish.await_args.kwargs["extra"]["attribution_origin"] == (
        "pending_entry_without_signal"
    )
    assert _counter("pending_entry_without_signal") == before + 1
    for call in dispatcher.position_manager.persist_entry_fill.await_args_list:
        assert "strategy_id" not in call.args[0]
        assert "decision_id" not in call.args[0]


@pytest.mark.asyncio
async def test_fill_with_no_registration_at_all_is_origin_unregistered(dispatcher):
    before = _counter("unregistered")
    pub = await _run(dispatcher, _fill(client_id="web_other_client"))

    assert pub.publish.await_args.kwargs["extra"]["attribution_origin"] == (
        "unregistered"
    )
    assert _counter("unregistered") == before + 1
