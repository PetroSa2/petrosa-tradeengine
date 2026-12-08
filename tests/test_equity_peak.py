"""Drawdown from the wallet-basis equity peak, which ages out, on /state (te#730, te#872)."""

import asyncio
from datetime import UTC, datetime, timedelta
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from tradeengine.equity_peak import (
    COLLECTION,
    RESEED_SECONDS,
    SAVE_MIN_SECONDS,
    EquityPeakTracker,
    peak_from_risk_inputs,
)
from tradeengine.exchange.binance import BinanceFuturesExchange


class Clock:
    def __init__(self):
        self.now = 1000.0

    def __call__(self):
        return self.now

    def advance(self, seconds):
        self.now += seconds


def _account(wallet, unrealized=None):
    info = {"total_wallet_balance": str(wallet)}
    if unrealized is not None:
        info["total_unrealized_profit"] = str(unrealized)
    return info


#: data-manager answering that the ledger has no wallet days (#839: the only case where the first
#: sample may start the peak). The peak-mechanics tests start from it.
NO_HISTORY = {
    "equity": {"days": 0, "peak": None, "source": "ledger_exchange_day_revision"}
}


def _tracker(
    accounts,
    stored=None,
    risk_inputs=NO_HISTORY,
    unrealized_pnl=0.0,
    clock=None,
    dm_down=False,
):
    client = MagicMock()
    client.query = AsyncMock(return_value={"data": [stored] if stored else []})
    client.upsert_one = AsyncMock(return_value={"updated_count": 1})
    if dm_down:
        client.request = AsyncMock(side_effect=RuntimeError("404"))
    else:
        client.request = AsyncMock(return_value=risk_inputs)
    exchange = MagicMock()
    exchange.get_account_info = AsyncMock(side_effect=list(accounts))
    position_manager = MagicMock()
    position_manager.get_total_unrealized_pnl.return_value = unrealized_pnl
    position_manager.get_notional_summary.return_value = (6000.0, 3000.0)
    return EquityPeakTracker(client, exchange, position_manager, clock=clock or Clock())


@pytest.mark.asyncio
async def test_unrealized_pnl_is_excluded_from_equity():
    tracker = _tracker([_account(100, 5)])

    await tracker.sample()

    assert tracker.state()["equity_now"] == 100


@pytest.mark.asyncio
async def test_the_position_manager_is_not_asked_for_unrealized_pnl():
    tracker = _tracker([_account(10000)], unrealized_pnl=-400.0)

    await tracker.sample()

    assert tracker.state()["equity_now"] == 10000
    tracker.position_manager.get_total_unrealized_pnl.assert_not_called()


@pytest.mark.asyncio
async def test_the_peak_only_rises_and_records_when():
    tracker = _tracker([_account(10000, 0), _account(10400, 0), _account(10100, 0)])

    await tracker.sample()
    await tracker.sample()
    peak_at = tracker.state()["peak_at"]
    await tracker.sample()

    state = tracker.state()
    assert state["equity_peak"] == 10400
    assert state["peak_at"] == peak_at
    assert state["from_peak_pct"] == pytest.approx((10400 - 10100) / 10400)


@pytest.mark.asyncio
async def test_a_new_high_is_persisted_at_most_once_a_minute():
    clock = Clock()
    tracker = _tracker(
        [_account(10000, 0), _account(10100, 0), _account(10200, 0)], clock=clock
    )

    await tracker.sample()
    assert tracker.client.upsert_one.await_count == 1
    clock.advance(10)
    await tracker.sample()  # a higher high 10 s later: held back
    assert tracker.client.upsert_one.await_count == 1
    clock.advance(SAVE_MIN_SECONDS)
    await tracker.sample()  # the held-back high is saved with the next sample

    saved = tracker.client.upsert_one.await_args.kwargs
    assert saved["collection"] == COLLECTION
    assert saved["record"]["equity_peak"] == 10200


@pytest.mark.asyncio
async def test_the_peak_survives_a_restart():
    clock = Clock()
    first = _tracker([_account(10000, 0), _account(10500, 0)], clock=clock)
    await first.sample()
    clock.advance(SAVE_MIN_SECONDS)
    await first.sample()
    saved = first.client.upsert_one.await_args.kwargs["record"]

    # A new pod: nothing sampled yet, the stored peak is read back, then a lower equity is sampled.
    second = _tracker([_account(10200, 0)], stored=saved)
    await second.seed()
    assert second.state()["equity_peak"] == 10500
    await second.sample()

    state = second.state()
    assert state["equity_peak"] == 10500
    assert state["from_peak_pct"] == pytest.approx((10500 - 10200) / 10500)


def _ago(days):
    return (datetime.now(UTC) - timedelta(days=days)).isoformat()


@pytest.mark.asyncio
async def test_the_seed_is_data_managers_peak_even_when_the_stored_value_is_higher():
    stored = {"equity_peak": 9643.87, "peak_at": _ago(1)}
    risk_inputs = {
        "equity": {"peak": 9555.20, "peak_at": "2026-12-06", "peak_window_days": 7}
    }
    tracker = _tracker([_account(9000)], stored=stored, risk_inputs=risk_inputs)

    await tracker.seed()

    state = tracker.state()
    assert state["equity_peak"] == 9555.20
    assert state["peak_at"] == "2026-12-06"
    assert state["peak_source"] == "risk_inputs"


@pytest.mark.asyncio
async def test_a_wallet_close_above_the_peak_raises_it():
    risk_inputs = {"equity": {"peak": 100.0, "peak_at": _ago(1)}}
    tracker = _tracker([_account(105)], risk_inputs=risk_inputs)

    await tracker.sample()

    assert tracker.state()["equity_peak"] == 105


@pytest.mark.asyncio
async def test_the_reseed_drops_a_peak_older_than_the_window():
    clock = Clock()
    old = {"equity": {"peak": 10000.0, "peak_at": _ago(1), "peak_window_days": 7}}
    tracker = _tracker([_account(9000), _account(9000)], risk_inputs=old, clock=clock)
    await tracker.sample()
    assert tracker.state()["equity_peak"] == 10000.0
    # data-manager's window has moved on: its peak is now lower
    tracker.client.request = AsyncMock(
        return_value={
            "equity": {"peak": 9500.0, "peak_at": _ago(0), "peak_window_days": 7}
        }
    )
    clock.advance(RESEED_SECONDS)

    await tracker.sample()

    state = tracker.state()
    assert state["equity_peak"] == 9500.0
    assert state["from_peak_pct"] == pytest.approx(500 / 9500)


@pytest.mark.asyncio
async def test_a_local_wallet_high_inside_the_window_survives_the_reseed():
    clock = Clock()
    dm = {"equity": {"peak": 9500.0, "peak_at": _ago(2), "peak_window_days": 7}}
    tracker = _tracker([_account(9800), _account(9700)], risk_inputs=dm, clock=clock)
    await tracker.sample()  # wallet 9800 above data-manager's 9500
    clock.advance(RESEED_SECONDS)

    await tracker.sample()

    assert tracker.state()["equity_peak"] == 9800


@pytest.mark.asyncio
async def test_a_local_wallet_high_older_than_the_window_is_dropped_on_the_reseed():
    clock = Clock()
    dm = {"equity": {"peak": 9500.0, "peak_at": _ago(2), "peak_window_days": 7}}
    tracker = _tracker([_account(9400)], risk_inputs=dm, clock=clock)
    await tracker.seed()
    tracker.equity_peak, tracker.peak_at = 9800.0, _ago(8)
    tracker.peak_source = "wallet_high"
    clock.advance(RESEED_SECONDS)

    await tracker.sample()

    assert tracker.state()["equity_peak"] == 9500.0


@pytest.mark.asyncio
async def test_a_stored_peak_older_than_the_window_is_not_used_when_data_manager_is_down():
    stored = {"equity_peak": 9643.87, "peak_at": _ago(8)}
    tracker = _tracker([_account(9000)], stored=stored, dm_down=True)

    await tracker.seed()
    await tracker.sample()

    assert tracker.state()["equity_peak"] is None
    assert tracker.state()["from_peak_pct"] is None


@pytest.mark.asyncio
async def test_an_unavailable_data_manager_does_not_stop_the_tracker_and_the_drawdown_is_unknown():
    """#839: with no source answering, sampling goes on but the peak is never invented."""
    tracker = _tracker([_account(10000, 0)], dm_down=True)
    tracker.client.query = AsyncMock(side_effect=RuntimeError("down"))

    await tracker.seed()
    assert await tracker.sample() is True

    state = tracker.state()
    assert state["equity_now"] == 10000
    assert state["equity_peak"] is None
    assert state["from_peak_pct"] is None
    assert state["seeded"] is False


@pytest.mark.asyncio
async def test_a_failed_sample_keeps_the_last_value_and_a_failed_save_is_retried(
    caplog,
):
    clock = Clock()
    tracker = _tracker([_account(10000, 0), RuntimeError("exchange down")], clock=clock)
    tracker.client.upsert_one = AsyncMock(side_effect=RuntimeError("dm down"))
    await tracker.sample()  # the save fails: the high stays marked unsaved

    assert await tracker.sample() is False

    assert tracker.state()["equity_now"] == 10000
    assert tracker._unsaved is True


def test_the_state_without_a_sample_reports_nothing_invented():
    state = EquityPeakTracker(MagicMock(), MagicMock(), MagicMock()).state()

    assert state["equity_now"] is None
    assert state["equity_peak"] is None
    assert state["from_peak_pct"] is None
    assert state["net_notional_ratio"] is None


@pytest.mark.asyncio
async def test_net_notional_is_reported_over_equity():
    tracker = _tracker([_account(10000, 0)])
    await tracker.sample()

    assert tracker.state()["net_notional_ratio"] == pytest.approx(0.3)


def test_the_risk_inputs_shapes_are_read():
    assert peak_from_risk_inputs({"equity": {"peak": 5, "peak_at": "t"}}) == (5.0, "t")
    assert peak_from_risk_inputs({"equity_peak": "7.5"}) == (7.5, None)
    assert peak_from_risk_inputs({"equity": {}}) is None
    assert peak_from_risk_inputs({"equity": {"peak": -1}}) is None
    assert peak_from_risk_inputs("nope") is None


@pytest.mark.asyncio
async def test_the_loop_seeds_once_and_then_samples():
    tracker = _tracker([_account(10000, 0), _account(10100, 0), _account(10050, 0)])

    task = asyncio.create_task(tracker.run(interval_seconds=0.02))
    await asyncio.sleep(0.07)
    task.cancel()
    with pytest.raises(asyncio.CancelledError) as cancelled:
        await task

    assert cancelled.type is asyncio.CancelledError
    tracker.client.request.assert_awaited_once()
    assert tracker.state()["equity_peak"] == 10100


@pytest.mark.asyncio
async def test_state_endpoint_reports_the_drawdown_block():
    import tradeengine.api as api

    tracker = _tracker([_account(10000, 0), _account(9750, 300)])
    await tracker.sample()
    await tracker.sample()
    dispatcher = MagicMock()
    dispatcher.get_cio_state.return_value = {"risk_limits": {}}
    dispatcher.resolve_risk_cap = AsyncMock(
        return_value={"probe_mode": False, "max_position_size_usd": 1000.0}
    )
    with (
        patch.object(api, "dispatcher", dispatcher),
        patch.object(api, "equity_peak_tracker", tracker),
    ):
        state = await api.get_state(symbol="BTCUSDT", side=None)

    drawdown = state["drawdown"]
    assert drawdown["equity_now"] == 9750
    assert drawdown["equity_peak"] == 10000
    assert drawdown["from_peak_pct"] == pytest.approx(0.025)
    assert set(drawdown) >= {
        "equity_now",
        "equity_peak",
        "peak_at",
        "from_peak_pct",
        "net_notional_ratio",
    }


@pytest.mark.asyncio
async def test_the_exchange_account_info_carries_unrealized_profit():
    exchange = BinanceFuturesExchange()
    exchange.initialized = True
    exchange.client = MagicMock()
    exchange.client.futures_account.return_value = {
        "totalWalletBalance": "10000",
        "availableBalance": "4700",
        "totalUnrealizedProfit": "-250",
    }

    info = await exchange.get_account_info()

    assert info["total_unrealized_profit"] == "-250"
    assert info["total_wallet_balance"] == "10000"


# --- #839: an unseeded tracker reports the drawdown unknown, never 0 --------------------------


@pytest.mark.asyncio
async def test_unseeded_tracker_retries_and_seeds_when_data_manager_answers():
    tracker = _tracker(
        [_account(9500, 0), _account(9500, 0)], dm_down=True
    )  # data-manager down, store empty
    await tracker.seed()
    await tracker.sample()
    assert tracker.state()["from_peak_pct"] is None

    tracker.client.request = AsyncMock(
        return_value={"equity": {"peak": 10000.0, "peak_at": "2026-11-06T20:23:53Z"}}
    )
    await tracker.sample()  # retries the seed before using the sample

    state = tracker.state()
    assert state["seeded"] is True and state["peak_source"] == "risk_inputs"
    assert state["equity_peak"] == 10000.0
    assert state["from_peak_pct"] == pytest.approx(0.05)


@pytest.mark.asyncio
async def test_a_stored_peak_alone_seeds_while_data_manager_is_down():
    tracker = _tracker(
        [_account(9800, 0)],
        stored={"equity_peak": 10000.0, "peak_at": _ago(1)},
        dm_down=True,
    )
    await tracker.seed()
    await tracker.sample()
    state = tracker.state()
    assert state["peak_source"] == "stored"
    assert state["from_peak_pct"] == pytest.approx(0.02)


@pytest.mark.asyncio
async def test_confirmed_empty_history_starts_the_peak_from_the_first_sample_labelled(
    caplog,
):
    tracker = _tracker([_account(10000, 0), _account(9900, 0)])
    with caplog.at_level("WARNING"):
        await tracker.seed()
    assert "EQUITY_PEAK_FALLBACK" in caplog.text
    await tracker.sample()
    await tracker.sample()
    state = tracker.state()
    assert state["peak_source"] == "first_sample_fallback"
    assert state["equity_peak"] == 10000
    assert state["from_peak_pct"] == pytest.approx(0.01)


@pytest.mark.asyncio
async def test_an_errored_equity_block_is_not_empty_history():
    errored = {
        "equity": {
            "available": False,
            "sufficient": False,
            "error": "wallet read failed",
        }
    }
    tracker = _tracker([_account(10000, 0)], risk_inputs=errored)
    await tracker.seed()
    await tracker.sample()
    assert tracker.state()["from_peak_pct"] is None


@pytest.mark.asyncio
async def test_a_november_stored_peak_loses_to_the_data_manager_peak_of_december():
    stored = {"equity_peak": 9643.87, "peak_at": "2026-11-20T10:00:00+00:00"}
    risk_inputs = {"equity": {"peak": 9555.20, "peak_at": "2026-12-06T00:00:00+00:00"}}
    tracker = _tracker([_account(9400)], stored=stored, risk_inputs=risk_inputs)

    await tracker.seed()

    assert tracker.state()["equity_peak"] == 9555.20


@pytest.mark.asyncio
async def test_a_restart_keeps_an_in_window_wallet_high_above_the_data_manager_peak():
    stored = {
        "equity_peak": 9800.0,
        "peak_at": _ago(1),
        "peak_source": "wallet_high",
    }
    dm = {"equity": {"peak": 9500.0, "peak_at": _ago(2), "peak_window_days": 7}}
    tracker = _tracker([_account(9700)], stored=stored, risk_inputs=dm)

    await tracker.seed()
    await tracker.sample()

    state = tracker.state()
    assert state["equity_peak"] == 9800.0
    assert state["from_peak_pct"] == pytest.approx(100 / 9800)


@pytest.mark.asyncio
async def test_a_wallet_high_older_than_the_window_is_not_kept_on_restart():
    stored = {"equity_peak": 9800.0, "peak_at": _ago(8), "peak_source": "wallet_high"}
    dm = {"equity": {"peak": 9500.0, "peak_at": _ago(2), "peak_window_days": 7}}
    tracker = _tracker([_account(9400)], stored=stored, risk_inputs=dm)

    await tracker.seed()

    assert tracker.state()["equity_peak"] == 9500.0


@pytest.mark.asyncio
async def test_a_data_manager_seed_that_beats_the_stored_value_is_saved_over_it():
    stored = {"equity_peak": 9643.87, "peak_at": _ago(1)}
    dm = {"equity": {"peak": 9555.20, "peak_at": _ago(2), "peak_window_days": 7}}
    tracker = _tracker([_account(9000)], stored=stored, risk_inputs=dm)

    await tracker.seed()
    await tracker.sample()

    record = tracker.client.upsert_one.await_args.kwargs["record"]
    assert record["equity_peak"] == 9555.20
    assert record["peak_source"] == "risk_inputs"


def test_the_window_boundary_is_inclusive():
    import tradeengine.equity_peak as ep

    now = datetime(2026, 12, 8, 12, 0, tzinfo=UTC)

    class FixedDatetime(datetime):
        @classmethod
        def now(cls, tz=None):
            return now

    with patch.object(ep, "datetime", FixedDatetime):
        assert ep._within_window((now - timedelta(days=7)).isoformat(), 7) is True
        assert (
            ep._within_window((now - timedelta(days=7, seconds=1)).isoformat(), 7)
            is False
        )


@pytest.mark.asyncio
async def test_peak_at_stays_put_when_the_reseed_returns_the_same_peak_value():
    clock = Clock()
    dm = {"equity": {"peak": 9555.2, "peak_at": "2026-12-06T00:00:00+00:00"}}
    tracker = _tracker([_account(9000), _account(9000)], risk_inputs=dm, clock=clock)
    await tracker.sample()
    tracker.client.request = AsyncMock(
        return_value={
            "equity": {"peak": 9555.2, "peak_at": "2026-12-07T00:00:00+00:00"}
        }
    )
    clock.advance(RESEED_SECONDS)

    await tracker.sample()

    assert tracker.state()["peak_at"] == "2026-12-06T00:00:00+00:00"


@pytest.mark.asyncio
async def test_a_restarted_wallet_high_survives_the_first_reseed():
    clock = Clock()
    stored = {"equity_peak": 9800.0, "peak_at": _ago(1), "peak_source": "wallet_high"}
    dm = {"equity": {"peak": 9500.0, "peak_at": _ago(2), "peak_window_days": 7}}
    tracker = _tracker(
        [_account(9700), _account(9700)], stored=stored, risk_inputs=dm, clock=clock
    )
    await tracker.seed()
    await tracker.sample()
    clock.advance(RESEED_SECONDS)

    await tracker.sample()  # runs the re-read

    state = tracker.state()
    assert state["equity_peak"] == 9800.0
    assert state["from_peak_pct"] == pytest.approx(100 / 9800)
