"""resolve_stop warms each symbol under its own lock (petrosa-tradeengine#942)."""

from __future__ import annotations

import asyncio
from unittest.mock import AsyncMock

import pytest

from tradeengine.stop_floor import StopFloorProvider, _SymbolInputs

SLOW, FAST = "AAAUSDT", "BBBUSDT"


def _provider(reads: list[str], gates: dict[str, asyncio.Event]) -> StopFloorProvider:
    provider = StopFloorProvider()
    provider.client = AsyncMock()
    provider.client.request = AsyncMock(return_value={})

    async def read_exchange(symbol: str) -> None:
        reads.append(symbol)
        if symbol in gates:
            await gates[symbol].wait()
        entry = provider._inputs.setdefault(symbol, _SymbolInputs())
        entry.tick, entry.price, entry.band = 0.1, 100.0, 0.5
        entry.exchange_fetched_at = provider._clock()

    provider._read_exchange = read_exchange  # type: ignore[method-assign]
    return provider


@pytest.mark.asyncio
async def test_slow_symbol_does_not_block_another_symbol():
    reads: list[str] = []
    gate = asyncio.Event()
    provider = _provider(reads, {SLOW: gate})
    slow = asyncio.create_task(provider.resolve_stop(SLOW, "LONG"))
    while SLOW not in reads:
        await asyncio.sleep(0)
    fast = await asyncio.wait_for(provider.resolve_stop(FAST, "LONG"), timeout=5)
    assert fast is not None
    assert not slow.done()
    gate.set()
    assert await slow is not None


@pytest.mark.asyncio
async def test_same_symbol_cold_calls_do_one_fetch():
    reads: list[str] = []
    gate = asyncio.Event()
    provider = _provider(reads, {SLOW: gate})
    first = asyncio.create_task(provider.resolve_stop(SLOW, "LONG"))
    while SLOW not in reads:
        await asyncio.sleep(0)
    second = asyncio.create_task(provider.resolve_stop(SLOW, "LONG"))
    await asyncio.sleep(0)
    gate.set()
    await asyncio.gather(first, second)
    assert reads == [SLOW]
    assert provider.client.request.await_count == 1


@pytest.mark.asyncio
async def test_locks_are_dropped_when_no_caller_holds_them():
    provider = _provider([], {})
    for index in range(20):
        await provider.resolve_stop(f"JUNK{index}USDT", "LONG")
    assert provider._warm_locks == {}


@pytest.mark.asyncio
async def test_cold_symbols_share_one_risk_inputs_get():
    reads: list[str] = []
    provider = _provider(reads, {})
    gate = asyncio.Event()

    async def request(*_args: object) -> dict:
        await gate.wait()
        return {}

    provider.client.request = AsyncMock(side_effect=request)
    tasks = [
        asyncio.create_task(provider.resolve_stop(f"S{i}USDT", "LONG"))
        for i in range(5)
    ]
    for _ in range(20):
        await asyncio.sleep(0)
    gate.set()
    await asyncio.gather(*tasks)
    assert len(reads) == 5
    assert provider.client.request.await_count == 1
