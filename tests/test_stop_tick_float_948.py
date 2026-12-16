"""One-tick stop refresh must not be refused by float noise (petrosa-tradeengine#948)."""

from __future__ import annotations

import pytest

from tests.test_derived_stop_floor_742 import BTC, _provider
from tradeengine.stop_floor import stop_moved_beyond_tolerance


@pytest.mark.asyncio
async def test_tick_exact_short_stop_stays_exact():
    provider = await _provider()
    contract = await provider.resolve_stop(
        BTC, "SHORT", stop_loss=46077.7, reference_price=45174.2
    )
    assert contract["stop_price"] == 46077.7


@pytest.mark.asyncio
async def test_tick_exact_long_stop_stays_exact():
    provider = await _provider()
    contract = await provider.resolve_stop(
        BTC, "LONG", stop_loss=44270.7, reference_price=45174.2
    )
    assert contract["stop_price"] == 44270.7


@pytest.mark.asyncio
async def test_off_tick_short_stop_still_rounds_up():
    provider = await _provider()
    contract = await provider.resolve_stop(
        BTC, "SHORT", stop_loss=46077.71, reference_price=45174.2
    )
    assert contract["stop_price"] == 46077.8


@pytest.mark.asyncio
async def test_off_tick_long_stop_still_rounds_down():
    provider = await _provider()
    contract = await provider.resolve_stop(
        BTC, "LONG", stop_loss=44270.79, reference_price=45174.2
    )
    assert contract["stop_price"] == 44270.7


def test_one_tick_move_passes():
    assert stop_moved_beyond_tolerance(46077.7, 46077.8, 0.1) is False


def test_two_tick_move_is_refused():
    assert stop_moved_beyond_tolerance(46077.7, 46077.9, 0.1) is True
