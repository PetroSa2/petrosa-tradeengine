"""petrosa-tradeengine#1001: exit_now closes only the position the message names."""

from __future__ import annotations

from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from tradeengine.dispatcher import Dispatcher


def _pos(sp_id: str, position_id: str, client_id: str, **kw) -> dict:
    base = {
        "strategy_position_id": sp_id,
        "position_id": position_id,
        "client_order_id": client_id,
        "strategy_id": "spread_liquidity",
        "decision_id": "dec-1",
        "symbol": "BTCUSDT",
        "side": "SHORT",
        "entry_quantity": 1.0,
        "status": "open",
        "exchange_position_key": "BTCUSDT_SHORT",
    }
    base.update(kw)
    return base


@pytest.fixture
def dispatcher() -> Dispatcher:
    d = Dispatcher.__new__(Dispatcher)
    d.logger = MagicMock()
    d.exchange = AsyncMock()
    d.oco_manager = AsyncMock()
    d.close_position_with_cleanup = AsyncMock(
        return_value={
            "position_closed": True,
            "close_result": {"order_id": "o1"},
            "status": "success",
        }
    )
    return d


async def _exit(d: Dispatcher, positions: list[dict], payload: dict) -> dict:
    with (
        patch("tradeengine.dispatcher.strategy_position_manager") as spm,
        patch("tradeengine.dispatcher.execution_event_publisher") as pub,
    ):
        spm.get_strategy_positions_by_strategy.return_value = positions
        pub.publish = AsyncMock(return_value=True)
        return await d.handle_cio_position_lifecycle_action(
            action="exit_now", strategy_id="spread_liquidity", decision_payload=payload
        )


def _closed_ids(d: Dispatcher) -> list[str]:
    return [
        c.kwargs["position_id"] for c in d.close_position_with_cleanup.await_args_list
    ]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "key", ["position_id", "strategy_position_id", "client_order_id"]
)
async def test_closes_only_the_named_position(dispatcher: Dispatcher, key: str) -> None:
    a = _pos("sp-a", "pos-a", "cid-a")
    b = _pos("sp-b", "pos-b", "cid-b")
    wanted = {
        "position_id": "pos-a",
        "strategy_position_id": "sp-a",
        "client_order_id": "cid-a",
    }[key]
    result = await _exit(dispatcher, [a, b], {"position_id": wanted})
    assert _closed_ids(dispatcher) == ["pos-a"]  # sp-b, the sibling, is untouched
    assert result["positions_affected"] == 1


@pytest.mark.asyncio
async def test_unknown_id_is_a_noop_with_a_log_line(dispatcher: Dispatcher) -> None:
    result = await _exit(
        dispatcher, [_pos("sp-a", "pos-a", "cid-a")], {"position_id": "nope"}
    )
    dispatcher.close_position_with_cleanup.assert_not_awaited()
    assert result["positions_affected"] == 0
    assert "unknown_position_id" in dispatcher.logger.info.call_args.args[0]


@pytest.mark.asyncio
async def test_second_exit_for_a_closed_position_is_a_noop(
    dispatcher: Dispatcher,
) -> None:
    closed = _pos("sp-a", "pos-a", "cid-a", status="closed")
    result = await _exit(dispatcher, [closed], {"position_id": "pos-a"})
    dispatcher.close_position_with_cleanup.assert_not_awaited()
    assert result["positions_affected"] == 0


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "payload", [{}, {"position_id": None}, {"position_id": ""}, {"position_id": 7}]
)
async def test_without_an_id_every_open_position_is_closed(
    dispatcher: Dispatcher, payload: dict
) -> None:
    result = await _exit(
        dispatcher,
        [_pos("sp-a", "pos-a", "cid-a"), _pos("sp-b", "pos-b", "cid-b")],
        payload,
    )
    assert sorted(_closed_ids(dispatcher)) == ["pos-a", "pos-b"]
    assert result["positions_affected"] == 2


@pytest.mark.asyncio
async def test_scale_out_ignores_a_position_id(dispatcher: Dispatcher) -> None:
    dispatcher._cio_scale_out = AsyncMock(return_value={"status": "ok"})
    with patch("tradeengine.dispatcher.strategy_position_manager") as spm:
        spm.get_strategy_positions_by_strategy.return_value = [
            _pos("sp-a", "pos-a", "cid-a"),
            _pos("sp-b", "pos-b", "cid-b"),
        ]
        result = await dispatcher.handle_cio_position_lifecycle_action(
            action="scale_out",
            strategy_id="spread_liquidity",
            decision_payload={"position_id": "pos-a"},
        )
    assert result["positions_affected"] == 2


@pytest.mark.asyncio
async def test_two_exits_with_the_same_id_close_once_and_siblings_keep_their_quantity(
    dispatcher: Dispatcher,
) -> None:
    # Review finding: the row started "open" and stayed open, so a repeat closed again (from a sibling's qty).
    a = _pos("sp-a", "pos-a", "cid-a")
    b = _pos("sp-b", "pos-b", "cid-b", entry_quantity=2.0)
    dispatcher.close_position_with_cleanup.return_value["close_result"] = {
        "order_id": "o1",
        "fill_price": 50000.0,
    }
    with (
        patch("tradeengine.dispatcher.strategy_position_manager") as spm,
        patch("tradeengine.dispatcher.execution_event_publisher") as pub,
    ):
        spm.get_strategy_positions_by_strategy.return_value = [a, b]
        spm.close_strategy_position = AsyncMock(
            return_value={}
        )  # books, but even if it marks nothing
        pub.publish = AsyncMock(return_value=True)
        for _ in range(2):
            await dispatcher.handle_cio_position_lifecycle_action(
                action="exit_now",
                strategy_id="spread_liquidity",
                decision_payload={"position_id": "pos-a"},
            )
    assert _closed_ids(dispatcher) == ["pos-a"]
    spm.close_strategy_position.assert_awaited_once()
    kw = spm.close_strategy_position.await_args.kwargs
    assert kw["strategy_position_id"] == "sp-a"
    assert kw["exit_price"] == 50000.0
    assert kw["close_reason"] == "cio_exit_now"
    assert a["status"] == "closed"
    assert b["status"] == "open" and b["entry_quantity"] == 2.0


@pytest.mark.asyncio
async def test_concurrent_exits_with_the_same_id_close_once(
    dispatcher: Dispatcher,
) -> None:
    import asyncio

    a = _pos("sp-a", "pos-a", "cid-a")
    gate = asyncio.Event()

    async def slow_close(**_kw):
        await gate.wait()
        return {
            "position_closed": True,
            "close_result": {"order_id": "o1"},
            "status": "success",
        }

    dispatcher.close_position_with_cleanup = AsyncMock(side_effect=slow_close)
    with (
        patch("tradeengine.dispatcher.strategy_position_manager") as spm,
        patch("tradeengine.dispatcher.execution_event_publisher") as pub,
    ):
        spm.get_strategy_positions_by_strategy.return_value = [a]
        spm.close_strategy_position = AsyncMock(return_value={})
        pub.publish = AsyncMock(return_value=True)
        call = dispatcher.handle_cio_position_lifecycle_action(
            action="exit_now",
            strategy_id="spread_liquidity",
            decision_payload={"position_id": "pos-a"},
        )
        first = asyncio.ensure_future(call)
        await asyncio.sleep(0)
        second = await asyncio.wait_for(  # a second close would block on the gate
            dispatcher.handle_cio_position_lifecycle_action(
                action="exit_now",
                strategy_id="spread_liquidity",
                decision_payload={"position_id": "pos-a"},
            ),
            timeout=2,
        )
        gate.set()
        await first
    assert dispatcher.close_position_with_cleanup.await_count == 1
    assert second["details"][0]["status"] == "already_requested"


@pytest.mark.asyncio
async def test_a_failed_close_can_be_asked_again(dispatcher: Dispatcher) -> None:
    a = _pos("sp-a", "pos-a", "cid-a")
    dispatcher.close_position_with_cleanup = AsyncMock(
        side_effect=[
            {"position_closed": False, "close_result": None, "status": "failed"},
            {
                "position_closed": True,
                "close_result": {"order_id": "o2"},
                "status": "success",
            },
        ]
    )
    for _ in range(2):
        await _exit(dispatcher, [a], {"position_id": "pos-a"})
    assert dispatcher.close_position_with_cleanup.await_count == 2


@pytest.mark.asyncio
async def test_named_exit_keeps_the_side_legs_and_the_old_path_does_not(
    dispatcher: Dispatcher,
) -> None:
    await _exit(dispatcher, [_pos("sp-a", "pos-a", "cid-a")], {"position_id": "pos-a"})
    assert (
        dispatcher.close_position_with_cleanup.await_args.kwargs["keep_side_protection"]
        is True
    )
    dispatcher.close_position_with_cleanup.reset_mock()
    await _exit(dispatcher, [_pos("sp-b", "pos-b", "cid-b")], {})
    assert (
        "keep_side_protection"
        not in dispatcher.close_position_with_cleanup.await_args.kwargs
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("keep", [True, False])
async def test_close_with_cleanup_cancels_the_side_legs_only_without_keep(
    keep: bool,
) -> None:
    # With keep_side_protection the legs stay and the #651 leg sync resizes them to the side quantity left
    # (tests/test_protective_legs_651.py::test_ac2_resize_side_10_to_6 proves the resize).
    from tradeengine.exchange_truth_store import ExchangeTruthStore, PositionSnapshot

    exchange = AsyncMock()
    exchange.execute = AsyncMock(return_value={"status": "FILLED", "order_id": "c1"})
    disp = Dispatcher(exchange=exchange)
    disp.protective_leg_manager.request_sync = MagicMock()  # type: ignore[method-assign]
    disp.position_manager.close_position_record = AsyncMock()  # type: ignore[method-assign]
    disp.oco_manager.active_oco_pairs["BTCUSDT_SHORT"] = [{"status": "active"}]
    disp.oco_manager.cancel_oco_pair = AsyncMock(return_value=True)  # type: ignore[method-assign]
    store = ExchangeTruthStore()
    store._positions = {
        ("BTCUSDT", "SHORT"): PositionSnapshot(
            symbol="BTCUSDT",
            side="SHORT",
            quantity=3.0,
            entry_price=1.0,
            unrealized_pnl=0.0,
        )
    }
    store._is_ready = True
    disp.user_data_consumer = MagicMock(store=store)  # type: ignore[assignment]

    result = await disp.close_position_with_cleanup(
        position_id="pos-a",
        symbol="BTCUSDT",
        position_side="SHORT",
        quantity=1.0,
        reason="cio_exit_now",
        cio_audited=True,
        keep_side_protection=keep,
    )
    assert result["position_closed"] is True
    assert disp.oco_manager.cancel_oco_pair.await_count == (0 if keep else 1)
    disp.protective_leg_manager.request_sync.assert_called_with(
        "BTCUSDT", "SHORT", reason="close:cio_exit_now"
    )
    assert (
        exchange.execute.await_args.args[0].amount == 1.0
    )  # only this position, not the side


@pytest.mark.asyncio
async def test_close_all_during_a_named_close_does_not_close_the_row_again(
    dispatcher: Dispatcher,
) -> None:
    import asyncio

    a = _pos("sp-a", "pos-a", "cid-a")
    b = _pos("sp-b", "pos-b", "cid-b")
    gate = asyncio.Event()

    async def close(**kw):
        if kw["position_id"] == "pos-a":
            await gate.wait()
        return {
            "position_closed": True,
            "close_result": {"order_id": "o"},
            "status": "success",
        }

    dispatcher.close_position_with_cleanup = AsyncMock(side_effect=close)
    with (
        patch("tradeengine.dispatcher.strategy_position_manager") as spm,
        patch("tradeengine.dispatcher.execution_event_publisher") as pub,
    ):
        spm.get_strategy_positions_by_strategy.return_value = [a, b]
        spm.close_strategy_position = AsyncMock(return_value={})
        pub.publish = AsyncMock(return_value=True)
        named = asyncio.ensure_future(
            dispatcher.handle_cio_position_lifecycle_action(
                action="exit_now",
                strategy_id="spread_liquidity",
                decision_payload={"position_id": "pos-a"},
            )
        )
        await asyncio.sleep(0)
        await asyncio.wait_for(
            dispatcher.handle_cio_position_lifecycle_action(
                action="exit_now", strategy_id="spread_liquidity", decision_payload={}
            ),
            timeout=2,
        )
        gate.set()
        await named
        # and a close-all after it is done: still nothing more for either row
        await dispatcher.handle_cio_position_lifecycle_action(
            action="exit_now", strategy_id="spread_liquidity", decision_payload={}
        )
    assert sorted(_closed_ids(dispatcher)) == [
        "pos-a",
        "pos-b",
    ]  # each row once on the exchange


@pytest.mark.asyncio
async def test_failed_event_publish_books_first_keeps_the_claim_and_retries(
    dispatcher: Dispatcher, monkeypatch: pytest.MonkeyPatch
) -> None:
    import tradeengine.dispatcher as dmod

    monkeypatch.setattr(dmod, "_CIO_EXIT_EVENT_RETRY_DELAYS", (0.0, 0.0))
    a = _pos("sp-a", "pos-a", "cid-a")
    order: list[str] = []
    with (
        patch("tradeengine.dispatcher.strategy_position_manager") as spm,
        patch("tradeengine.dispatcher.execution_event_publisher") as pub,
    ):
        spm.get_strategy_positions_by_strategy.return_value = [a]
        spm.close_strategy_position = AsyncMock(
            side_effect=lambda **_: order.append("book") or {}
        )

        async def publish(**_kw):
            order.append("publish")
            raise RuntimeError("nats down")

        pub.publish = AsyncMock(side_effect=publish)
        for _ in range(2):
            await dispatcher.handle_cio_position_lifecycle_action(
                action="exit_now",
                strategy_id="spread_liquidity",
                decision_payload={"position_id": "pos-a"},
            )
    assert (
        dispatcher.close_position_with_cleanup.await_count == 1
    )  # never a second close
    assert order == [
        "book",
        "publish",
        "publish",
        "publish",
    ]  # booked first, publish retried alone
    assert a["status"] == "closed"


@pytest.mark.asyncio
async def test_failed_event_publish_on_close_all_does_not_close_again(
    dispatcher: Dispatcher, monkeypatch: pytest.MonkeyPatch
) -> None:
    import tradeengine.dispatcher as dmod

    monkeypatch.setattr(dmod, "_CIO_EXIT_EVENT_RETRY_DELAYS", ())
    a = _pos("sp-a", "pos-a", "cid-a")
    with (
        patch("tradeengine.dispatcher.strategy_position_manager") as spm,
        patch("tradeengine.dispatcher.execution_event_publisher") as pub,
    ):
        spm.get_strategy_positions_by_strategy.return_value = [a]
        pub.publish = AsyncMock(side_effect=RuntimeError("nats down"))
        for payload in ({}, {"position_id": "pos-a"}, {}):
            await dispatcher.handle_cio_position_lifecycle_action(
                action="exit_now",
                strategy_id="spread_liquidity",
                decision_payload=payload,
            )
    assert dispatcher.close_position_with_cleanup.await_count == 1
