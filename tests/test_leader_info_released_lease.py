"""get_leader_info maps a released lease (held false) to no_leader."""

from unittest.mock import AsyncMock

import pytest

from shared.distributed_lock import DistributedLockManager


async def _info(response):
    manager = DistributedLockManager()
    manager.lease_client.get = AsyncMock(return_value=response)
    try:
        return await manager.get_leader_info()
    finally:
        await manager.close()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "response",
    [{"held": False, "owner": None}, {"held": False, "owner": "pod-a"}, None],
)
async def test_no_leader_when_released_or_missing(response):
    info = await _info(response)
    assert info["status"] == "no_leader"
    assert "leader_pod_id" not in info


@pytest.mark.asyncio
async def test_leader_when_held():
    info = await _info({"held": True, "owner": "pod-a"})
    assert info["status"] == "leader"
    assert info["leader_pod_id"] == "pod-a"


@pytest.mark.asyncio
async def test_leader_when_held_key_missing_legacy_response():
    info = await _info({"owner": "pod-a", "expires_at": "2026-01-01T00:00:00Z"})
    assert info == {
        "leader_pod_id": "pod-a",
        "status": "leader",
        "last_heartbeat": None,
        "is_current_leader": False,
        "current_pod_id": info["current_pod_id"],
        "elected_at": None,
        "expires_at": "2026-01-01T00:00:00Z",
    }
