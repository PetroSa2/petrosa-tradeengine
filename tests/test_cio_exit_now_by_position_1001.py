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
            "close_result": {"order_id": "o1", "status": "FILLED"},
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
    assert "unknown_position_id" in dispatcher.logger.warning.call_args.args[0]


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
        "status": "FILLED",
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
async def test_a_failed_close_can_be_asked_again(
    dispatcher: Dispatcher, monkeypatch: pytest.MonkeyPatch
) -> None:
    import tradeengine.dispatcher as dmod

    monkeypatch.setattr(dmod, "_CIO_EXIT_UNKNOWN_HOLD_SECONDS", 0.0)
    dispatcher.exchange.get_order_by_client_id = AsyncMock(return_value=None)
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


# ---- petrosa-tradeengine#1001 review B round 3: one close order per position, whatever fails ----


@pytest.fixture
def no_hold(monkeypatch: pytest.MonkeyPatch) -> None:
    import tradeengine.dispatcher as dmod

    monkeypatch.setattr(dmod, "_CIO_EXIT_UNKNOWN_HOLD_SECONDS", 0.0)


@pytest.fixture
def lookup(dispatcher: Dispatcher) -> AsyncMock:
    dispatcher.exchange.get_order_by_client_id = AsyncMock(return_value=None)
    return dispatcher.exchange.get_order_by_client_id


async def _exit_named(d: Dispatcher, pos: dict, spm_book: AsyncMock | None = None):
    with (
        patch("tradeengine.dispatcher.strategy_position_manager") as spm,
        patch("tradeengine.dispatcher.execution_event_publisher") as pub,
    ):
        spm.get_strategy_positions_by_strategy.return_value = [pos]
        spm.close_strategy_position = spm_book or AsyncMock(return_value={})
        spm.store_exit_client_order_ids = AsyncMock(return_value=True)
        pub.publish = AsyncMock(return_value=True)
        await d.handle_cio_position_lifecycle_action(
            action="exit_now",
            strategy_id="spread_liquidity",
            decision_payload={"position_id": pos["position_id"]},
        )
        return spm.close_strategy_position


def test_client_order_id_is_stable_and_fits_binance() -> None:
    from tradeengine.dispatcher import cio_exit_client_order_id as f

    assert f("sp-a") == f("sp-a") != f("sp-b")
    assert len(f("sp-a")) <= 36 and f("sp-a").startswith("cx-")


@pytest.mark.asyncio
async def test_close_carries_the_stable_client_order_id(
    dispatcher: Dispatcher, lookup: AsyncMock
) -> None:
    from tradeengine.dispatcher import cio_exit_client_order_id

    await _exit_named(dispatcher, _pos("sp-a", "pos-a", "cid-a"))
    kw = dispatcher.close_position_with_cleanup.await_args.kwargs
    assert kw["client_order_id"] == cio_exit_client_order_id("sp-a")


@pytest.mark.asyncio
async def test_timeout_then_resend_finds_the_order_and_sends_none(
    dispatcher: Dispatcher, lookup: AsyncMock, monkeypatch: pytest.MonkeyPatch
) -> None:
    # First close times out although it filled; the resend must see it on the exchange.
    import tradeengine.dispatcher as dmod

    monkeypatch.setattr(dmod, "_CIO_EXIT_UNKNOWN_HOLD_SECONDS", 0.0)
    a = _pos("sp-a", "pos-a", "cid-a")
    dispatcher.close_position_with_cleanup = AsyncMock(
        return_value={
            "position_closed": False,
            "close_result": None,
            "status": "failed",
        }
    )
    await _exit_named(dispatcher, a)
    lookup.return_value = {
        "order_id": 9,
        "status": "FILLED",
        "executed_qty": "1.0",
        "avg_price": "50000",
    }
    book = await _exit_named(dispatcher, a)
    assert dispatcher.close_position_with_cleanup.await_count == 1  # no second order
    assert book.await_args.kwargs["exit_quantity"] == 1.0
    assert a["status"] == "closed"


@pytest.mark.asyncio
async def test_unknown_outcome_holds_the_claim_and_a_failed_lookup_sends_nothing(
    dispatcher: Dispatcher, lookup: AsyncMock
) -> None:
    a = _pos("sp-a", "pos-a", "cid-a")
    dispatcher.close_position_with_cleanup = AsyncMock(
        return_value={
            "position_closed": False,
            "close_result": None,
            "status": "failed",
        }
    )
    await _exit_named(dispatcher, a)
    await _exit_named(dispatcher, a)  # inside the hold: no-op
    assert dispatcher.close_position_with_cleanup.await_count == 1
    dispatcher.__dict__["_cio_exit_claimed"].clear()
    lookup.side_effect = RuntimeError("exchange down")
    await _exit_named(dispatcher, a)
    assert dispatcher.close_position_with_cleanup.await_count == 1


@pytest.mark.asyncio
async def test_restart_mid_close_a_fresh_dispatcher_finds_the_order(
    lookup: AsyncMock,
) -> None:
    # The claim lives in memory; after a restart the exchange is the memory.
    d = Dispatcher.__new__(Dispatcher)
    d.logger = MagicMock()
    d.exchange = AsyncMock()
    d.exchange.get_order_by_client_id = AsyncMock(
        return_value={"order_id": 9, "status": "FILLED", "executed_qty": "1.0"}
    )
    d.close_position_with_cleanup = AsyncMock()
    a = _pos("sp-a", "pos-a", "cid-a")
    await _exit_named(d, a)
    d.close_position_with_cleanup.assert_not_awaited()
    assert a["status"] == "closed"


@pytest.mark.asyncio
async def test_cancellation_frees_the_claim(
    dispatcher: Dispatcher, lookup: AsyncMock
) -> None:
    import asyncio

    a = _pos("sp-a", "pos-a", "cid-a")
    dispatcher.close_position_with_cleanup = AsyncMock(
        side_effect=asyncio.CancelledError()
    )
    with pytest.raises(asyncio.CancelledError):
        await _exit_named(dispatcher, a)
    assert "sp-a" not in dispatcher.__dict__["_cio_exit_claimed"]
    # the next attempt asks the exchange (nothing there) and may close
    dispatcher.close_position_with_cleanup = AsyncMock(
        return_value={
            "position_closed": True,
            "close_result": {"status": "FILLED"},
            "status": "success",
        }
    )
    await _exit_named(dispatcher, a)
    assert dispatcher.close_position_with_cleanup.await_count == 1


@pytest.mark.asyncio
async def test_partial_fill_books_only_the_filled_quantity_and_row_is_partially_closed(
    dispatcher: Dispatcher, lookup: AsyncMock
) -> None:
    a = _pos("sp-a", "pos-a", "cid-a")
    dispatcher.close_position_with_cleanup.return_value["close_result"] = {
        "order_id": "o1",
        "status": "PARTIALLY_FILLED",
        "executed_qty": "0.4",
        "fill_price": 50000.0,
    }
    book = await _exit_named(dispatcher, a)
    assert book.await_args.kwargs["exit_quantity"] == 0.4
    assert a["status"] == "partially_closed"  # #1008


# ---- review B round 4: a recovered exit is booked and announced; a NEW ack is booked from a re-read ----


async def _exit_with_pub(d: Dispatcher, pos: dict, payload: dict):
    with (
        patch("tradeengine.dispatcher.strategy_position_manager") as spm,
        patch("tradeengine.dispatcher.execution_event_publisher") as pub,
    ):
        spm.get_strategy_positions_by_strategy.return_value = [pos]
        spm.close_strategy_position = AsyncMock(return_value={})
        spm.store_exit_client_order_ids = AsyncMock(return_value=True)
        pub.publish = AsyncMock(return_value=True)
        await d.handle_cio_position_lifecycle_action(
            action="exit_now", strategy_id="spread_liquidity", decision_payload=payload
        )
        return spm.close_strategy_position, pub.publish


@pytest.mark.asyncio
@pytest.mark.parametrize("payload", [{"position_id": "pos-a"}, {}])
async def test_already_on_exchange_books_and_publishes_in_both_modes(
    dispatcher: Dispatcher, lookup: AsyncMock, payload: dict
) -> None:
    a = _pos("sp-a", "pos-a", "cid-a")
    lookup.return_value = {"order_id": 9, "status": "FILLED", "executed_qty": "1.0"}
    book, publish = await _exit_with_pub(dispatcher, a, payload)
    dispatcher.close_position_with_cleanup.assert_not_awaited()
    assert book.await_count == 1
    assert publish.await_count == 1
    assert a["status"] == "closed"


@pytest.mark.asyncio
async def test_named_new_ack_is_booked_from_the_reread_order(
    dispatcher: Dispatcher, lookup: AsyncMock
) -> None:
    a = _pos("sp-a", "pos-a", "cid-a")
    dispatcher.close_position_with_cleanup.return_value["close_result"] = {
        "order_id": "o1",
        "status": "NEW",
        "executed_qty": "0",
    }
    lookup.side_effect = [
        None,  # before sending
        {
            "order_id": "o1",
            "status": "FILLED",
            "executed_qty": "1.0",
            "avg_price": "50000",
        },
    ]
    book, publish = await _exit_with_pub(dispatcher, a, {"position_id": "pos-a"})
    assert book.await_args.kwargs["exit_quantity"] == 1.0
    assert book.await_args.kwargs["exit_price"] == 50000.0
    assert a["status"] == "closed"
    assert publish.await_count == 1


@pytest.mark.asyncio
async def test_unbooked_new_ack_publishes_no_closed_event_and_is_booked_later(
    dispatcher: Dispatcher, lookup: AsyncMock, monkeypatch: pytest.MonkeyPatch
) -> None:
    import tradeengine.dispatcher as dmod

    monkeypatch.setattr(dmod, "_CIO_EXIT_UNKNOWN_HOLD_SECONDS", 0.0)
    a = _pos("sp-a", "pos-a", "cid-a")
    new = {"order_id": "o1", "status": "NEW", "executed_qty": "0"}
    dispatcher.close_position_with_cleanup.return_value["close_result"] = new
    lookup.return_value = None  # nothing known yet, also on the re-read
    book, publish = await _exit_with_pub(dispatcher, a, {"position_id": "pos-a"})
    assert book.await_count == 0 and publish.await_count == 0
    assert a["status"] == "open"
    # later the exchange shows the fill: booked and announced once, no second order
    lookup.return_value = {"order_id": "o1", "status": "FILLED", "executed_qty": "1.0"}
    book, publish = await _exit_with_pub(dispatcher, a, {"position_id": "pos-a"})
    assert dispatcher.close_position_with_cleanup.await_count == 1
    assert book.await_count == 1 and publish.await_count == 1


@pytest.mark.asyncio
async def test_closed_rows_leave_no_claim_behind(
    dispatcher: Dispatcher, lookup: AsyncMock
) -> None:
    a = _pos("sp-a", "pos-a", "cid-a")
    await _exit_with_pub(dispatcher, a, {"position_id": "pos-a"})
    assert a["status"] == "closed"
    assert "sp-a" not in dispatcher.__dict__["_cio_exit_claimed"]


def _real_dispatcher() -> tuple[Dispatcher, AsyncMock]:
    from tradeengine.exchange_truth_store import ExchangeTruthStore, PositionSnapshot

    exchange = AsyncMock()
    exchange.execute = AsyncMock(
        return_value={"status": "FILLED", "order_id": "c1", "executed_qty": "1.0"}
    )
    exchange.get_order_by_client_id = AsyncMock(return_value=None)
    disp = Dispatcher(exchange=exchange)
    disp.protective_leg_manager.request_sync = MagicMock()  # type: ignore[method-assign]
    disp.position_manager.close_position_record = AsyncMock()  # type: ignore[method-assign]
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
    return disp, exchange


@pytest.mark.asyncio
async def test_the_stable_client_order_id_reaches_the_order_sent_to_the_exchange() -> (
    None
):
    from tradeengine.dispatcher import cio_exit_client_order_id

    disp, exchange = _real_dispatcher()
    await _exit_with_pub(disp, _pos("sp-a", "pos-a", "cid-a"), {"position_id": "pos-a"})
    sent = exchange.execute.await_args.args[0]
    assert sent.client_order_id == cio_exit_client_order_id("sp-a")


@pytest.mark.asyncio
@pytest.mark.parametrize("status", ["NEW", "PARTIALLY_FILLED"])
async def test_lookup_finding_a_new_or_partial_order_sends_no_second_order(
    status: str,
) -> None:
    disp, exchange = _real_dispatcher()
    exchange.get_order_by_client_id.return_value = {
        "order_id": 9,
        "status": status,
        "executed_qty": "0",
    }
    await _exit_with_pub(disp, _pos("sp-a", "pos-a", "cid-a"), {"position_id": "pos-a"})
    exchange.execute.assert_not_awaited()


# ---- petrosa-tradeengine#1008: a partial close is partially_closed, announced as such, and the remainder is retried ----

_PARTIAL = {
    "order_id": "o1",
    "status": "PARTIALLY_FILLED",
    "executed_qty": "0.4",
    "avg_price": "50000",
}


@pytest.mark.asyncio
async def test_partial_close_is_partially_closed_and_announced_not_closed(
    dispatcher: Dispatcher, lookup: AsyncMock
) -> None:
    a = _pos("sp-a", "pos-a", "cid-a")
    dispatcher.close_position_with_cleanup.return_value["close_result"] = dict(_PARTIAL)
    lookup.return_value = None
    book, publish = await _exit_with_pub(dispatcher, a, {"position_id": "pos-a"})
    assert book.await_args.kwargs["exit_quantity"] == 0.4
    assert a["status"] == "partially_closed" and a["exit_quantity"] == 0.4
    assert publish.await_args.kwargs["extra"]["position_status"] == "partially_closed"
    assert isinstance(dispatcher.__dict__["_cio_exit_claimed"]["sp-a"], float)  # held
    assert "partial_fill_remainder_open" in dispatcher.logger.error.call_args.args[0]


@pytest.mark.asyncio
async def test_next_exit_closes_the_remainder_with_a_new_client_order_id(
    dispatcher: Dispatcher, lookup: AsyncMock, no_hold: None
) -> None:
    from tradeengine.dispatcher import cio_exit_client_order_id as cid

    a = _pos("sp-a", "pos-a", "cid-a")
    dispatcher.close_position_with_cleanup.return_value["close_result"] = dict(_PARTIAL)
    lookup.return_value = None
    await _exit_with_pub(dispatcher, a, {"position_id": "pos-a"})
    dispatcher.close_position_with_cleanup.return_value["close_result"] = {
        "order_id": "o2",
        "status": "FILLED",
        "executed_qty": "0.6",
        "avg_price": "50100",
    }
    book, publish = await _exit_with_pub(dispatcher, a, {"position_id": "pos-a"})
    first, second = dispatcher.close_position_with_cleanup.await_args_list
    assert first.kwargs["quantity"] == 1.0
    assert second.kwargs["quantity"] == pytest.approx(0.6)
    assert second.kwargs["client_order_id"] == cid("sp-a", 0.4) != cid("sp-a")
    assert len(cid("sp-a", 0.4)) <= 36
    assert book.await_args.kwargs["exit_quantity"] == 0.6
    assert a["status"] == "closed"
    assert publish.await_args.kwargs["extra"]["position_status"] == "closed"


@pytest.mark.asyncio
async def test_row_the_manager_already_marked_partial_is_not_booked_twice(
    dispatcher: Dispatcher, lookup: AsyncMock
) -> None:
    a = _pos("sp-a", "pos-a", "cid-a")
    dispatcher.close_position_with_cleanup.return_value["close_result"] = dict(_PARTIAL)

    async def manager_books(
        **kw,
    ) -> dict:  # what close_strategy_position does to the live row
        a["status"] = "partially_closed"
        a["exit_quantity"] = kw["exit_quantity"]
        return {}

    lookup.return_value = None
    with (
        patch("tradeengine.dispatcher.strategy_position_manager") as spm,
        patch("tradeengine.dispatcher.execution_event_publisher") as pub,
    ):
        spm.get_strategy_positions_by_strategy.return_value = [a]
        spm.close_strategy_position = AsyncMock(side_effect=manager_books)
        spm.store_exit_client_order_ids = AsyncMock(return_value=True)
        pub.publish = AsyncMock(return_value=True)
        await dispatcher.handle_cio_position_lifecycle_action(
            action="exit_now",
            strategy_id="spread_liquidity",
            decision_payload={"position_id": "pos-a"},
        )
    assert a["exit_quantity"] == 0.4 and a["status"] == "partially_closed"


@pytest.mark.asyncio
async def test_a_fully_closed_row_is_still_skipped(
    dispatcher: Dispatcher, lookup: AsyncMock
) -> None:
    a = _pos("sp-a", "pos-a", "cid-a", status="closed")
    await _exit_with_pub(dispatcher, a, {})
    dispatcher.close_position_with_cleanup.assert_not_awaited()


# ---- review B of #1012: no entry-quantity fallback, earlier orders settled first, hold after a partial ----


@pytest.mark.asyncio
@pytest.mark.parametrize("exit_qty", [1.0, 1.0 - 1e-12, "not-a-number", 2.0])
async def test_no_remainder_or_unparseable_quantity_sends_no_order(
    dispatcher: Dispatcher, lookup: AsyncMock, exit_qty: object
) -> None:
    a = _pos(
        "sp-a", "pos-a", "cid-a", status="partially_closed", exit_quantity=exit_qty
    )
    book, publish = await _exit_with_pub(dispatcher, a, {"position_id": "pos-a"})
    dispatcher.close_position_with_cleanup.assert_not_awaited()
    assert book.await_count == 0 and publish.await_count == 0
    assert "no_remainder" in dispatcher.logger.warning.call_args.args[0]


@pytest.mark.asyncio
async def test_float_noise_in_the_booked_quantity_still_closes_the_row(
    dispatcher: Dispatcher, lookup: AsyncMock, no_hold: None
) -> None:
    a = _pos("sp-a", "pos-a", "cid-a", status="partially_closed", exit_quantity=0.7)
    dispatcher.close_position_with_cleanup.return_value["close_result"] = {
        "order_id": "o2",
        "status": "FILLED",
        "executed_qty": "0.3",  # 1.0 - 0.7 is 0.30000000000000004 in floats
        "avg_price": "50000",
    }
    lookup.return_value = None
    await _exit_with_pub(dispatcher, a, {"position_id": "pos-a"})
    assert a["status"] == "closed"


def _by_cid(orders: dict):
    from tradeengine.dispatcher import cio_exit_client_order_id as cid

    table = {cid("sp-a", q) if q else cid("sp-a"): o for q, o in orders.items()}
    return AsyncMock(side_effect=lambda _symbol, c: table.get(c))


def _partial_row() -> dict:
    return _pos("sp-a", "pos-a", "cid-a", status="partially_closed", exit_quantity=0.4)


@pytest.mark.asyncio
async def test_first_order_finishing_late_is_booked_and_only_the_rest_is_sent(
    dispatcher: Dispatcher, no_hold: None
) -> None:
    a = _partial_row()
    dispatcher.close_position_with_cleanup.return_value["close_result"] = {
        "order_id": "o2",
        "status": "FILLED",
        "executed_qty": "0.3",
        "avg_price": "50000",
    }
    dispatcher.exchange.get_order_by_client_id = _by_cid(
        {
            0: {
                "order_id": "o1",
                "status": "FILLED",
                "executed_qty": "0.7",
                "avg_price": "50000",
                "commission": 0.035,
            }
        }
    )
    book, _ = await _exit_with_pub(dispatcher, a, {"position_id": "pos-a"})
    late, rest = book.await_args_list
    assert late.kwargs["exit_quantity"] == pytest.approx(0.3)
    assert late.kwargs["exit_fee"] == pytest.approx(0.015)  # 0.3 of 0.7 of the fee
    assert dispatcher.close_position_with_cleanup.await_args.kwargs[
        "quantity"
    ] == pytest.approx(0.3)
    assert rest.kwargs["exit_quantity"] == pytest.approx(0.3)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("fee", "booked"), [({"commission": 0.0}, 0.0), ({}, None)], ids=["zero", "none"]
)
async def test_a_late_fill_fee_of_zero_is_known_and_a_missing_one_is_not(
    dispatcher: Dispatcher, no_hold: None, fee: dict, booked: float | None
) -> None:
    order = {"order_id": "o1", "status": "FILLED", "executed_qty": "1.0", **fee}
    dispatcher.exchange.get_order_by_client_id = _by_cid({0: order})
    book, _ = await _exit_with_pub(dispatcher, _partial_row(), {"position_id": "pos-a"})
    assert book.await_args.kwargs["exit_fee"] == booked


@pytest.mark.asyncio
async def test_first_order_filling_the_rest_late_sends_nothing_and_closes_the_row(
    dispatcher: Dispatcher, no_hold: None
) -> None:
    a = _partial_row()
    dispatcher.exchange.get_order_by_client_id = _by_cid(
        {
            0: {
                "order_id": "o1",
                "status": "FILLED",
                "executed_qty": "1.0",
                "avg_price": "50000",
            }
        }
    )
    book, publish = await _exit_with_pub(dispatcher, a, {"position_id": "pos-a"})
    dispatcher.close_position_with_cleanup.assert_not_awaited()
    assert book.await_args.kwargs["exit_quantity"] == pytest.approx(0.6)
    assert a["status"] == "closed" and publish.await_count == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("state", ["PARTIALLY_FILLED", "NEW", "lookup_fails"])
async def test_an_earlier_order_still_working_or_unknown_holds_the_remainder(
    dispatcher: Dispatcher, no_hold: None, state: str
) -> None:
    a = _partial_row()
    if state == "lookup_fails":
        dispatcher.exchange.get_order_by_client_id = AsyncMock(
            side_effect=[None, OSError("down")]
        )
    else:
        dispatcher.exchange.get_order_by_client_id = _by_cid(
            {0: {"order_id": "o1", "status": state, "executed_qty": "0.4"}}
        )
    book, publish = await _exit_with_pub(dispatcher, a, {"position_id": "pos-a"})
    dispatcher.close_position_with_cleanup.assert_not_awaited()
    assert book.await_count == 0 and publish.await_count == 0


@pytest.mark.asyncio
async def test_an_earlier_remainder_order_is_looked_up_too(
    dispatcher: Dispatcher, lookup: AsyncMock, no_hold: None
) -> None:
    from tradeengine.dispatcher import cio_exit_client_order_id as cid

    a = _pos("sp-a", "pos-a", "cid-a")
    dispatcher.close_position_with_cleanup.return_value["close_result"] = dict(_PARTIAL)
    lookup.return_value = None
    await _exit_with_pub(dispatcher, a, {"position_id": "pos-a"})  # 0.4 booked
    dispatcher.close_position_with_cleanup.return_value["close_result"] = {
        "order_id": "o2",
        "status": "FILLED",
        "executed_qty": "0.2",
        "avg_price": "50000",
    }
    await _exit_with_pub(
        dispatcher, a, {"position_id": "pos-a"}
    )  # remainder order R1 sent, 0.6 booked
    asked: list[str] = []

    async def seen(_s: str, c: str):
        asked.append(c)

    dispatcher.exchange.get_order_by_client_id = seen
    await _exit_with_pub(dispatcher, a, {"position_id": "pos-a"})
    assert cid("sp-a") in asked and cid("sp-a", 0.4) in asked


@pytest.mark.asyncio
async def test_a_retry_right_after_a_partial_is_held(
    dispatcher: Dispatcher, lookup: AsyncMock
) -> None:
    a = _pos("sp-a", "pos-a", "cid-a")
    dispatcher.close_position_with_cleanup.return_value["close_result"] = dict(_PARTIAL)
    lookup.return_value = None
    await _exit_with_pub(dispatcher, a, {"position_id": "pos-a"})
    await _exit_with_pub(dispatcher, a, {"position_id": "pos-a"})
    assert dispatcher.close_position_with_cleanup.await_count == 1


@pytest.mark.asyncio
async def test_new_ack_of_a_remainder_is_reread_by_the_remainder_client_id(
    dispatcher: Dispatcher, no_hold: None
) -> None:
    from tradeengine.dispatcher import cio_exit_client_order_id as cid

    a = _partial_row()
    dispatcher.close_position_with_cleanup.return_value["close_result"] = {
        "order_id": "o2",
        "status": "NEW",
        "executed_qty": "0",
    }
    remainder_lookups = 0

    async def lookup(_symbol: str, c: str):
        nonlocal remainder_lookups
        if c != cid("sp-a", 0.4):
            return None
        remainder_lookups += 1
        if remainder_lookups == 1:
            return None  # before sending: nothing there
        return {  # the re-read after the NEW ack
            "order_id": "o2",
            "status": "FILLED",
            "executed_qty": "0.6",
            "avg_price": "50000",
        }

    dispatcher.exchange.get_order_by_client_id = lookup
    book, publish = await _exit_with_pub(dispatcher, a, {"position_id": "pos-a"})
    assert book.await_args.kwargs["exit_quantity"] == pytest.approx(0.6)
    assert a["status"] == "closed" and publish.await_count == 1


@pytest.mark.asyncio
async def test_a_close_still_partially_filling_keeps_the_hold_until_it_finishes(
    dispatcher: Dispatcher, lookup: AsyncMock, monkeypatch: pytest.MonkeyPatch
) -> None:
    import tradeengine.dispatcher as dmod

    a = _pos("sp-a", "pos-a", "cid-a")
    dispatcher.close_position_with_cleanup.return_value["close_result"] = dict(_PARTIAL)
    lookup.return_value = None
    await _exit_with_pub(dispatcher, a, {"position_id": "pos-a"})
    monkeypatch.setattr(
        dmod, "_CIO_EXIT_UNKNOWN_HOLD_SECONDS", 0.0
    )  # the hold has run out
    dispatcher.exchange.get_order_by_client_id = _by_cid(
        {
            0: {**_PARTIAL, "executed_qty": "0.5"}
        }  # the first order is still PARTIALLY_FILLED
    )
    await _exit_with_pub(dispatcher, a, {"position_id": "pos-a"})
    assert dispatcher.close_position_with_cleanup.await_count == 1  # no remainder sent


# ---- petrosa-tradeengine#1009: the exit fee reaches the booking on the NEW-ack re-read and the recovered exit ----

_FEE = {"commission": 0.02, "commission_asset": "USDT", "trade_id": 12}


@pytest.mark.asyncio
async def test_new_ack_reread_books_the_exit_fee(
    dispatcher: Dispatcher, lookup: AsyncMock
) -> None:
    a = _pos("sp-a", "pos-a", "cid-a")
    dispatcher.close_position_with_cleanup.return_value["close_result"] = {
        "order_id": "o1",
        "status": "NEW",
        "executed_qty": "0",
    }
    lookup.side_effect = [
        None,
        {
            "order_id": "o1",
            "status": "FILLED",
            "executed_qty": "1.0",
            "avg_price": "50000",
            **_FEE,
        },
    ]
    book, _ = await _exit_with_pub(dispatcher, a, {"position_id": "pos-a"})
    kw = book.await_args.kwargs
    assert kw["exit_fee"] == 0.02 and kw["exit_fee_asset"] == "USDT"
    assert kw["trade_id"] == "12"


@pytest.mark.asyncio
async def test_recovered_exit_books_the_exit_fee(
    dispatcher: Dispatcher, lookup: AsyncMock
) -> None:
    a = _pos("sp-a", "pos-a", "cid-a")
    lookup.return_value = {
        "order_id": 9,
        "status": "FILLED",
        "executed_qty": "1.0",
        "avg_price": "50000",
        **_FEE,
    }
    book, _ = await _exit_with_pub(dispatcher, a, {"position_id": "pos-a"})
    dispatcher.close_position_with_cleanup.assert_not_awaited()
    assert book.await_args.kwargs["exit_fee"] == 0.02


# ---- petrosa-tradeengine#1019: a fee the re-read could not give is unknown, not the first reply's fee ----


async def _book_with_the_real_manager(
    d: Dispatcher, pos: dict, first_reply: dict
) -> tuple[dict, dict, dict]:
    """Run exit_now into the real manager: (stored row, stored contribution, close event)."""
    from shared.mysql_client import DataManagerPositionClient as Store
    from tradeengine.strategy_position_manager import StrategyPositionManager

    d.close_position_with_cleanup.return_value["close_result"] = first_reply
    manager = StrategyPositionManager()
    manager.strategy_positions[pos["strategy_position_id"]] = pos
    manager._persist_call = AsyncMock(return_value=MagicMock(ok=True, failed=False))
    with (
        patch("tradeengine.dispatcher.strategy_position_manager", manager),
        patch("tradeengine.dispatcher.execution_event_publisher") as pub,
        patch(
            "tradeengine.strategy_position_manager.execution_event_publisher"
        ) as closed,
    ):
        pub.publish = closed.publish = AsyncMock(return_value=True)
        await d.handle_cio_position_lifecycle_action(
            action="exit_now",
            strategy_id="spread_liquidity",
            decision_payload={"position_id": pos["position_id"]},
        )
    sent = {c.args[0]: c.args[3] for c in manager._persist_call.await_args_list}
    event = next(
        c.kwargs["extra"]
        for c in closed.publish.await_args_list
        if c.kwargs["event_type"] == "position_closed"
    )
    return (
        Store._columns(
            sent["update_strategy_position"], Store._STRATEGY_POSITION_COLUMNS
        ),
        Store._columns(
            sent["update_position_contribution"], Store._CONTRIBUTION_COLUMNS
        ),
        event,
    )


_ACK = {"order_id": "o1", "status": "NEW", "executed_qty": "0", "fees": 0.0}
_FIRST_PARTIAL = {
    "order_id": "o1",
    "status": "PARTIALLY_FILLED",
    "executed_qty": "0.4",
    "fees": 0.008,
    "fee_asset": "USDT",
    "commission": 0.008,
    "commission_asset": "USDT",
}
_REREAD = {
    "order_id": "o1",
    "status": "FILLED",
    "executed_qty": "1.0",
    "avg_price": "90",
}


@pytest.mark.asyncio
@pytest.mark.parametrize("first_reply", [_ACK, _FIRST_PARTIAL], ids=["ack", "partial"])
async def test_a_fee_dropped_on_the_reread_is_booked_as_unknown(
    dispatcher: Dispatcher, lookup: AsyncMock, first_reply: dict
) -> None:
    pos = _pos("sp-a", "pos-a", "cid-a", entry_price=100.0, entry_fee=0.5)
    lookup.side_effect = [None, dict(_REREAD)]

    row, contribution, event = await _book_with_the_real_manager(
        dispatcher, pos, dict(first_reply)
    )

    assert row["exit_fee_unknown"] is True
    assert contribution["exit_fee"] is None and event["fee"] is None
    # Everything but the fee is booked as before; the total holds only the known entry fee.
    assert row["status"] == "closed" and row["exit_quantity"] == 1.0
    assert row["realized_pnl"] == pytest.approx(9.5)
    assert row["commission_total"] == pytest.approx(0.5)


@pytest.mark.asyncio
async def test_a_known_exit_fee_leaves_no_unknown_mark(
    dispatcher: Dispatcher, lookup: AsyncMock
) -> None:
    pos = _pos("sp-a", "pos-a", "cid-a", entry_price=100.0, entry_fee=0.5)
    lookup.side_effect = [None, {**_REREAD, **_FEE}]

    row, contribution, event = await _book_with_the_real_manager(
        dispatcher, pos, dict(_FIRST_PARTIAL)
    )

    assert "exit_fee_unknown" not in row
    assert contribution["exit_fee"] == float(event["fee"]) == 0.02
    assert row["realized_pnl"] == pytest.approx(9.48)


@pytest.mark.asyncio
async def test_one_unknown_part_keeps_the_row_marked() -> None:
    """A later part with a known fee does not make the row's total complete; a fee of 0 is known."""
    from tradeengine.strategy_position_manager import StrategyPositionManager

    manager = StrategyPositionManager()
    manager._persist_call = AsyncMock(return_value=MagicMock(ok=True, failed=False))
    with patch(
        "tradeengine.strategy_position_manager.execution_event_publisher"
    ) as pub:
        pub.publish = AsyncMock(return_value=True)
        for sp_id, fees in (("sp-a", (None, 0.02)), ("sp-b", (0.0, 0.02))):
            manager.strategy_positions[sp_id] = _pos(sp_id, "p", "c", entry_price=100.0)
            for n, fee in enumerate(fees):
                await manager.close_strategy_position(
                    sp_id,
                    90.0,
                    0.5,
                    close_reason="cio_exit_now",
                    exit_order_id=f"o{n}",
                    exit_fee=fee,
                )
    rows = manager.strategy_positions
    assert rows["sp-a"]["exit_fee_unknown"] is True
    assert "exit_fee_unknown" not in rows["sp-b"]


# ---- petrosa-tradeengine#1022: a fee is known only when the trades cover the filled quantity ----


def _reply(status: str, executed: str | None, fees: float, *fills: tuple) -> dict:
    """An execute reply: no ``commission`` key, only ``fees`` summed from ``fills``."""
    return {
        "order_id": "o1",
        "status": status,
        "executed_qty": executed,
        "fill_price": 90.0,
        "fees": fees,
        "fee_asset": "USDT",
        "fills": [
            {"qty": q, "commission": c, "commissionAsset": (asset or ["USDT"])[0]}
            for q, c, *asset in fills
        ],
    }


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "first_reply,reread,quantity",
    [
        (_reply("FILLED", "1.0", 0.0), None, 1.0),
        (_reply("PARTIALLY_FILLED", "0.4", 0.0), RuntimeError("down"), 0.4),
        (_reply("PARTIALLY_FILLED", "0.4", 0.0), None, 0.4),
        (_reply("FILLED", "1.0", 0.008, ("0.4", "0.008")), None, 1.0),
        (_reply("FILLED", "1.0", 0.012, ("0.4", None), ("0.6", "0.012")), None, 1.0),
        (_reply("PARTIALLY_FILLED", "0.4", 0.02, ("1.0", "0.02")), None, 0.4),
        (
            _reply("FILLED", "1.0", 0.01, ("0.4", "0.008"), ("0.6", "0.002", "BNB")),
            None,
            1.0,
        ),
        (
            _reply("FILLED", "1.0", 0.02, ("0.4", "0.008", ""), ("0.6", "0.012", "")),
            None,
            1.0,
        ),
    ],
    ids=[
        "no-trades",
        "reread-raises",
        "reread-none",
        "some-trades",
        "no-commission",
        "more-trades",
        "two-assets",
        "no-asset",
    ],
)
async def test_fills_that_do_not_match_the_quantity_give_an_unknown_fee(
    dispatcher: Dispatcher,
    lookup: AsyncMock,
    first_reply: dict,
    reread: Exception | None,
    quantity: float,
) -> None:
    pos = _pos("sp-a", "pos-a", "cid-a", entry_price=100.0, entry_fee=0.5)
    lookup.side_effect = [None, reread]

    row, contribution, event = await _book_with_the_real_manager(
        dispatcher, pos, dict(first_reply)
    )

    assert row["exit_quantity"] == quantity
    assert row["exit_fee_unknown"] is True
    assert contribution["exit_fee"] is None and event["fee"] is None


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "executed,fill",
    [
        ("1.0", ("nan", "0.02")),
        ("1.0", ("inf", "0.02")),
        ("inf", ("1.0", "0.02")),
        ("1.0", ("1.0", "nan")),
        ("1.0", ("1.0", "inf")),
        ("1.0", ("1.0", "n/a")),
    ],
)
async def test_a_reply_number_that_is_not_finite_gives_an_unknown_fee(
    dispatcher: Dispatcher, lookup: AsyncMock, executed: str, fill: tuple
) -> None:
    dispatcher.close_position_with_cleanup.return_value["close_result"] = _reply(
        "FILLED", executed, 0.02, fill
    )
    book, _ = await _exit_with_pub(
        dispatcher, _pos("sp-a", "pos-a", "cid-a"), {"position_id": "pos-a"}
    )
    assert book.await_args.kwargs["exit_fee"] is None


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "first_reply,fee",
    [
        (_reply("FILLED", "1.0", 0.0, ("1.0", "0")), 0.0),
        (_reply("FILLED", "1.0", 0.02, ("0.4", "0.008"), ("0.6", "0.012")), 0.02),
        (_reply("FILLED", None, 0.02, ("1.0", "0.02")), 0.02),
        # ten floats of 0.1 add up to 0.9999999999999999
        (_reply("FILLED", "1.0", 0.02, *[("0.1", "0.002")] * 10), 0.02),
    ],
    ids=["real-zero", "known", "no-executed-qty", "float-rounding"],
)
async def test_fills_that_cover_the_quantity_give_a_known_fee(
    dispatcher: Dispatcher, lookup: AsyncMock, first_reply: dict, fee: float
) -> None:
    pos = _pos("sp-a", "pos-a", "cid-a", entry_price=100.0, entry_fee=0.5)

    row, contribution, event = await _book_with_the_real_manager(
        dispatcher, pos, dict(first_reply)
    )

    assert "exit_fee_unknown" not in row
    assert contribution["exit_fee"] == float(event["fee"]) == fee


@pytest.mark.asyncio
async def test_a_looked_up_fee_wins_over_the_first_replys_fills(
    dispatcher: Dispatcher, lookup: AsyncMock
) -> None:
    """The first reply's fills already add up to what the second read reports; its commission is the fee."""
    pos = _pos("sp-a", "pos-a", "cid-a", entry_price=100.0, entry_fee=0.5)
    lookup.side_effect = [None, {**_REREAD, **_FEE}]
    first = _reply("PARTIALLY_FILLED", "0.4", 0.02, ("0.4", "0.008"), ("0.6", "0.012"))

    row, contribution, event = await _book_with_the_real_manager(dispatcher, pos, first)

    assert "exit_fee_unknown" not in row
    assert contribution["exit_fee"] == float(event["fee"]) == 0.02
