"""te#931: failed position writes survive restarts and replay once, through data-manager pending-writes.

A small in-memory stand-in for data-manager keeps the real semantics that matter here: idempotent create on
(op, position_id, seq), a lease with a fencing token on claim, owner+token checks on ack and fail, and a
version compare-and-set on the position PATCH.
"""

from __future__ import annotations

import asyncio
from typing import Any
from unittest.mock import patch

import pytest

from tradeengine.services.data_manager_client import APIError
from tradeengine.services.persist_retry_queue import (
    PendingWrite,
    PersistRetryQueue,
    pending_write_outcome_total,
)


class FakeDataManager:
    """Pending-writes store, position versions and a PATCH that can fail on demand."""

    def __init__(self) -> None:
        self.rows: dict[tuple[str, str, int], dict[str, Any]] = {}
        self.now = 0.0
        self.versions: dict[str, int] = {}
        self.applied: list[tuple[str, dict[str, Any], int]] = []
        self.patch_errors: list[int] = []  # status codes to raise, one per PATCH call
        self.create_down = False

    # --- pending-writes client side ---
    async def create(self, op, position_id, seq, payload) -> bool:
        if self.create_down:
            raise APIError("down", status_code=503)
        key = (op, position_id, seq)
        if key in self.rows:
            if self.rows[key]["payload"] != payload:
                raise APIError("different payload", status_code=409)
            return False
        self.rows[key] = {
            "idempotency_key": f"k{seq}-{op}-{position_id}",
            "op": op,
            "position_id": position_id,
            "seq": seq,
            "payload": payload,
            "status": "pending",
            "fencing_token": 0,
            "attempts": 0,
            "owner": None,
            "lease": 0.0,
        }
        return True

    async def claim(self, owner, limit=10):
        out = []
        for row in sorted(
            self.rows.values(), key=lambda r: (r["position_id"], r["seq"])
        ):
            if len(out) >= limit:
                break
            expired = row["status"] == "claimed" and row["lease"] < self.now
            if row["status"] == "pending" or expired:
                row.update(
                    status="claimed",
                    owner=owner,
                    lease=self.now + 60,
                    fencing_token=row["fencing_token"] + 1,
                    attempts=row["attempts"] + 1,
                )
                out.append(dict(row))
        return out

    def _holder(self, key, owner, token) -> dict[str, Any]:
        for row in self.rows.values():
            if row["idempotency_key"] == key:
                if (
                    row["status"] != "claimed"
                    or row["owner"] != owner
                    or row["fencing_token"] != token
                ):
                    raise APIError("stale", status_code=409)
                return row
        raise APIError("missing", status_code=404)

    async def ack(self, key, owner, fencing_token) -> None:
        self._holder(key, owner, fencing_token)["status"] = "acked"

    async def fail(self, key, owner, fencing_token, reason, retry) -> None:
        row = self._holder(key, owner, fencing_token)
        row["status"] = "pending" if retry else "failed"
        row["last_error"] = reason

    # --- trading-store side ---
    async def get_position_version(self, position_id):
        return self.versions.get(position_id)

    async def cas_update_position(self, position_id, fields, expected_version) -> None:
        if self.patch_errors:
            raise APIError("boom", status_code=self.patch_errors.pop(0))
        if position_id not in self.versions:
            raise APIError("not found", status_code=404)
        if self.versions[position_id] != expected_version:
            raise APIError("version conflict", status_code=409)
        self.versions[position_id] += 1
        self.applied.append((position_id, dict(fields), expected_version))

    def status_of(self, op, position_id, seq) -> str:
        return self.rows[(op, position_id, seq)]["status"]


def _pod(dm: FakeDataManager, name: str, leader: bool = True) -> PersistRetryQueue:
    queue = PersistRetryQueue(drain_interval=0.01)
    queue.configure_durable(client=dm, store=dm, is_leader=lambda: leader, owner=name)
    return queue


def _write(pid: str = "p1", **data: Any) -> PendingWrite:
    return PendingWrite(
        operation="update_position",
        data={"_retry_position_id": pid, **data},
        symbol="BTCUSDT",
        position_id=pid,
    )


async def _enqueue(queue: PersistRetryQueue, *writes: PendingWrite) -> None:
    for write in writes:
        assert queue.enqueue(write) is True
        await asyncio.gather(*queue._persist_tasks)


@pytest.fixture(autouse=True)
def no_sleep():
    async def instant(_delay):
        return None

    with patch("tradeengine.services.persist_retry_queue.asyncio.sleep", instant):
        yield


@pytest.mark.asyncio
async def test_restart_mid_queue_loses_nothing_and_applies_in_order():
    dm = FakeDataManager()
    dm.versions["p1"] = 4
    before = _pod(dm, "pod-a")
    await _enqueue(before, _write(risk_order_id="o1"), _write(risk_order_id="o2"))
    assert before.depth == 0  # held durably, not in memory
    assert before.has_pending("p1")

    after = _pod(dm, "pod-a")  # the process restarted: nothing in memory
    await after._drain_durable()
    assert [(a[1]["risk_order_id"], a[2]) for a in dm.applied] == [("o1", 4), ("o2", 5)]
    assert dm.versions["p1"] == 6
    await after._drain_durable()
    assert len(dm.applied) == 2  # nothing applies twice
    assert all(r["status"] == "acked" for r in dm.rows.values())


@pytest.mark.asyncio
async def test_two_pods_reclaim_after_lease_expiry_and_stale_ack_is_abandoned():
    dm = FakeDataManager()
    dm.versions["p1"] = 0
    await _enqueue(_pod(dm, "pod-a"), _write(risk_order_id="o1"))

    crashed_rows = await dm.claim(
        "pod-a"
    )  # pod-a claims, then dies before it applies or acks
    dm.now += 61
    pod_b = _pod(dm, "pod-b")
    await pod_b._drain_durable()
    assert len(dm.applied) == 1

    # pod-a wakes up with the old claim (token 1): everything it does is refused
    abandoned = pending_write_outcome_total.labels("update_position", "abandoned")
    before = abandoned._value.get()
    await _pod(dm, "pod-a")._replay_durable(crashed_rows[0])
    assert abandoned._value.get() == before + 1
    assert len(dm.applied) == 1
    assert dm.status_of("update_position", "p1", 1) == "acked"


@pytest.mark.asyncio
async def test_stale_fencing_token_cannot_ack_a_reclaimed_row():
    dm = FakeDataManager()
    dm.versions["p1"] = 0
    await _enqueue(_pod(dm, "pod-a"), _write(risk_order_id="o1"))
    first = (await dm.claim("pod-a"))[0]
    dm.now += 61
    second = (await dm.claim("pod-a"))[0]  # same owner, newer token
    assert second["fencing_token"] == first["fencing_token"] + 1
    with pytest.raises(APIError) as error:
        await dm.ack(first["idempotency_key"], "pod-a", first["fencing_token"])
    assert error.value.status_code == 409


@pytest.mark.asyncio
async def test_cas_applies_once_and_a_replayed_row_is_terminal():
    dm = FakeDataManager()
    dm.versions["p1"] = 2
    pod = _pod(dm, "pod-a")
    await _enqueue(pod, _write(risk_order_id="o1"))
    row = (await dm.claim("pod-a"))[0]
    await pod._replay_durable(row)
    assert dm.applied == [("p1", {"risk_order_id": "o1"}, 2)]

    # a duplicate of the same write (lost ack, reclaimed row) meets a moved version: 409, terminal, no second apply
    dm.rows[("update_position", "p1", 3)]["status"] = "pending"
    dm.rows[("update_position", "p1", 3)]["owner"] = None
    again = (await dm.claim("pod-a"))[0]
    await pod._replay_durable(again)
    assert len(dm.applied) == 1
    assert dm.status_of("update_position", "p1", 3) == "failed"
    assert "p1" in pod.never_persisted


@pytest.mark.asyncio
@pytest.mark.parametrize("missing", [True, False])
async def test_replay_404_and_409_are_terminal_and_counted(missing):
    dm = FakeDataManager()
    if not missing:
        dm.versions["p1"] = 7
    pod = _pod(dm, "pod-a")
    await _enqueue(pod, _write(risk_order_id="o1"))
    if not missing:
        dm.versions["p1"] = (
            9  # someone else moved the position after the write was queued
        )
    counter = pending_write_outcome_total.labels("update_position", "terminal")
    before = counter._value.get()
    await pod._drain_durable()
    row = next(iter(dm.rows.values()))
    assert row["status"] == "failed"
    assert row["last_error"].startswith("404" if missing else "409")
    assert counter._value.get() == before + 1
    assert dm.applied == []
    assert "p1" in pod.never_persisted
    assert not pod._durable_open
    await pod._drain_durable()
    assert dm.applied == []  # a terminal row is not claimed again


@pytest.mark.asyncio
@pytest.mark.parametrize("status", [500, 503])
async def test_5xx_retries_then_applies_once(status):
    dm = FakeDataManager()
    dm.versions["p1"] = 1
    dm.patch_errors = [status, status]
    pod = _pod(dm, "pod-a")
    await _enqueue(pod, _write(risk_order_id="o1"))
    await pod._drain_durable()
    assert dm.status_of("update_position", "p1", 2) == "pending"
    assert dm.applied == []
    await pod._drain_durable()
    assert dm.applied == []
    await pod._drain_durable()
    assert dm.applied == [("p1", {"risk_order_id": "o1"}, 1)]
    assert dm.status_of("update_position", "p1", 2) == "acked"
    assert "p1" not in pod.never_persisted


@pytest.mark.asyncio
async def test_only_the_leader_drains():
    dm = FakeDataManager()
    dm.versions["p1"] = 0
    await _enqueue(_pod(dm, "pod-a"), _write(risk_order_id="o1"))
    follower = _pod(dm, "pod-b", leader=False)
    await follower._drain_durable()
    assert dm.applied == []
    assert dm.status_of("update_position", "p1", 1) == "pending"


@pytest.mark.asyncio
async def test_data_manager_unreachable_falls_back_to_memory():
    dm = FakeDataManager()
    dm.versions["p1"] = 0
    dm.create_down = True
    pod = _pod(dm, "pod-a")
    await _enqueue(pod, _write(risk_order_id="o1"))
    assert pod.depth == 1
    assert pod.has_pending("p1")


@pytest.mark.asyncio
async def test_unknown_version_is_read_at_replay_time():
    dm = FakeDataManager()  # position unknown when queued: version unreadable
    pod = _pod(dm, "pod-a")
    await _enqueue(pod, _write(risk_order_id="o1"))
    payload = next(iter(dm.rows.values()))["payload"]
    assert payload["expected_version"] is None
    dm.versions["p1"] = 3
    await pod._drain_durable()
    assert dm.applied == [("p1", {"risk_order_id": "o1"}, 3)]


@pytest.mark.asyncio
async def test_seq_collision_with_another_pod_takes_the_next_seq():
    dm = FakeDataManager()
    dm.versions["p1"] = 0
    await _enqueue(_pod(dm, "pod-a"), _write(risk_order_id="o1"))
    # a second pod queues a different write for the same position and meets the same seq
    await _enqueue(_pod(dm, "pod-b"), _write(risk_order_id="o2"))
    assert sorted(seq for (_op, _pid, seq) in dm.rows) == [1, 2]
    await _pod(dm, "pod-a")._drain_durable()
    assert [a[1]["risk_order_id"] for a in dm.applied] == ["o1", "o2"]


@pytest.mark.asyncio
async def test_without_durable_mode_enqueue_stays_in_memory():
    queue = PersistRetryQueue()
    assert queue.enqueue(_write(risk_order_id="o1")) is True
    assert queue.depth == 1
