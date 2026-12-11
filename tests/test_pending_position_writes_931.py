"""te#931: failed position writes survive restarts and replay once, in order, through data-manager pending-writes.

A small in-memory stand-in for data-manager keeps the semantics that matter here: idempotent create on
(op, position_id, seq), a claim that hands out only the head row per position with a lease and a fencing token,
owner+token checks on ack and fail, and a position PATCH that is a version compare-and-set. Versions skip numbers,
as the real sequence does.
"""

from __future__ import annotations

import asyncio
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from typing import Any
from unittest.mock import patch

import pytest

from shared.retry import PersistResult
from shared.trading_store_client import TradingStoreClient
from tradeengine.services import persist_retry_queue as prq
from tradeengine.services.data_manager_client import APIError
from tradeengine.services.persist_retry_queue import (
    PendingWrite,
    PersistRetryQueue,
    pending_write_outcome_total,
)

OPEN = ("pending", "claimed")


class FakeDataManager:
    """Pending-writes store, positions with versions, and a PATCH that can fail on demand."""

    def __init__(self) -> None:
        self.rows: dict[tuple[str, str, int], dict[str, Any]] = {}
        self.now = 0.0
        self.docs: dict[str, dict[str, Any]] = {}
        self.versions: dict[str, int] = {}
        self.applied: list[tuple[str, dict[str, Any], int]] = []
        self.patch_errors: list[int] = []  # status codes to raise, one per PATCH call
        self.lose_next_ack = False
        self.create_down = False
        self.open_down = False
        self.max_attempts = 10  # data-manager parks a row as failed at this many claims
        self.gap = 3  # every applied write bumps the version by this much, like a gappy sequence

    def add_position(self, position_id: str, version: int, **fields: Any) -> None:
        self.docs[position_id] = {
            "position_id": position_id,
            "status": "open",
            **fields,
        }
        self.versions[position_id] = version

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
            "order": len(self.rows),
        }
        return True

    async def claim(self, owner, limit=10):
        out: list[dict[str, Any]] = []
        taken: set[str] = set()
        for row in sorted(self.rows.values(), key=lambda r: r["order"]):
            if len(out) >= limit:
                break
            expired = row["status"] == "claimed" and row["lease"] < self.now
            if not (row["status"] == "pending" or expired):
                continue
            earlier = any(
                other["position_id"] == row["position_id"]
                and other["status"] in OPEN
                and other["seq"] < row["seq"]
                for other in self.rows.values()
            )
            if earlier or row["position_id"] in taken:
                continue
            row.update(
                status="claimed",
                owner=owner,
                lease=self.now + 60,
                fencing_token=row["fencing_token"] + 1,
                attempts=row["attempts"] + 1,
            )
            taken.add(row["position_id"])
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
        row = self._holder(key, owner, fencing_token)
        if self.lose_next_ack:
            self.lose_next_ack = False
            raise APIError("ack lost", status_code=503)
        row["status"] = "acked"

    async def fail(self, key, owner, fencing_token, reason, retry) -> str:
        row = self._holder(key, owner, fencing_token)
        exhausted = row["attempts"] >= self.max_attempts
        row["status"] = "pending" if retry and not exhausted else "failed"
        row["last_error"] = reason
        return str(row["status"])

    # --- trading-store side ---
    async def get_position_with_version(self, position_id):
        if position_id not in self.docs:
            return None
        return dict(self.docs[position_id]), self.versions[position_id]

    async def cas_update_position(self, position_id, fields, expected_version) -> None:
        if self.patch_errors:
            raise APIError("boom", status_code=self.patch_errors.pop(0))
        doc = self.docs.get(position_id)
        if doc is None or doc["status"] != "open":
            raise APIError("not found", status_code=404)
        if self.versions[position_id] != expected_version:
            raise APIError("version conflict", status_code=409)
        doc.update(fields)
        self.versions[position_id] += self.gap
        self.applied.append((position_id, dict(fields), expected_version))

    async def request(self, method, url, params=None, json=None):
        """The position routes of data-manager, for tests that use the real TradingStoreClient."""
        position_id = url.rsplit("/", 1)[-1]
        if method == "GET":
            found = await self.get_position_with_version(position_id)
            if found is None:
                raise APIError("not found", status_code=404)
            return {**found[0], "version": found[1]}
        assert method == "PATCH"
        if params and "expected_version" in params:
            await self.cas_update_position(
                position_id, json, int(params["expected_version"])
            )
        else:  # a plain PATCH: always lands, bumps the version
            if position_id not in self.docs:
                raise APIError("not found", status_code=404)
            self.docs[position_id].update(json)
            self.versions[position_id] += self.gap
            self.applied.append((position_id, dict(json), -1))
        return {"position_id": position_id}

    def status_of(self, op, position_id, seq) -> str:
        return self.rows[(op, position_id, seq)]["status"]

    async def open_counts(self):
        if self.open_down:
            raise APIError("down", status_code=503)
        counts: dict[str, int] = {}
        for row in self.rows.values():
            if row["status"] in OPEN:
                counts[row["position_id"]] = counts.get(row["position_id"], 0) + 1
        return counts, False

    def only_row(self) -> dict[str, Any]:
        return next(iter(self.rows.values()))


def _pod(dm: FakeDataManager, name: str, leader: bool = True) -> PersistRetryQueue:
    queue = PersistRetryQueue(drain_interval=0.01)
    queue.configure_durable(client=dm, store=dm, is_leader=lambda: leader, owner=name)
    queue._remote_known = True  # as after a first snapshot that found nothing open
    return queue


def _write(pid: str = "p1", op: str = "update_position", **data: Any) -> PendingWrite:
    return PendingWrite(
        operation=op,
        data={"_retry_position_id": pid, **data},
        symbol="BTCUSDT",
        position_id=pid,
    )


async def _enqueue(queue: PersistRetryQueue, *writes: PendingWrite) -> None:
    for write in writes:
        assert queue.enqueue(write) is True
    await asyncio.gather(*queue._persist_tasks)


async def _drain(queue: PersistRetryQueue) -> None:
    """One pass of the drain loop: reload the open counts, then replay."""
    queue._backoff_until = 0.0
    await queue.refresh_open()
    await queue._drain_durable()


def _counter(op: str, outcome: str) -> float:
    return pending_write_outcome_total.labels(op, outcome)._value.get()


@pytest.mark.asyncio
async def test_restart_mid_queue_loses_nothing_and_applies_in_order_across_version_gaps():
    dm = FakeDataManager()
    dm.add_position("p1", 4)
    before = _pod(dm, "pod-a")
    await _enqueue(before, _write(risk_order_id="o1"), _write(risk_order_id="o2"))
    assert before.depth == 0  # held durably, not in memory
    assert before.has_pending("p1")

    after = _pod(dm, "pod-a")  # the process restarted: nothing in memory
    await _drain(after)
    # the second write expects the version the first one actually left (4 -> 7), not 4 + 1
    assert [(a[1]["risk_order_id"], a[2]) for a in dm.applied] == [("o1", 4), ("o2", 7)]
    await _drain(after)
    assert len(dm.applied) == 2  # nothing applies twice
    assert all(r["status"] == "acked" for r in dm.rows.values())
    assert not after.has_pending("p1")


@pytest.mark.asyncio
async def test_has_pending_is_true_from_the_enqueue_call_not_after_the_create():
    dm = FakeDataManager()
    dm.add_position("p1", 0)
    pod = _pod(dm, "pod-a")
    assert not pod.has_pending("p1")
    pod.enqueue(_write(risk_order_id="o1"))
    assert pod.has_pending("p1")  # the background create has not run yet
    assert dm.rows == {}
    await asyncio.gather(*pod._persist_tasks)
    assert pod.has_pending("p1")
    await _drain(pod)
    assert not pod.has_pending("p1")


@pytest.mark.asyncio
async def test_has_pending_stays_true_when_the_create_falls_back_to_memory():
    dm = FakeDataManager()
    dm.add_position("p1", 0)
    dm.create_down = True
    pod = _pod(dm, "pod-a")
    pod.enqueue(_write(risk_order_id="o1"))
    assert pod.has_pending("p1")
    await asyncio.gather(*pod._persist_tasks)
    assert pod.depth == 1
    assert pod.has_pending("p1")  # now held by the in-memory queue
    assert "p1" not in pod._inflight


@pytest.mark.asyncio
async def test_a_follower_sees_the_leader_finish_through_the_open_counts():
    dm = FakeDataManager()
    dm.add_position("p1", 0)
    follower = _pod(dm, "pod-b", leader=False)
    await _enqueue(follower, _write(risk_order_id="o1"))
    await follower.refresh_open()
    assert follower.has_queued("p1")  # data-manager says the row is open
    await _drain(_pod(dm, "pod-a"))  # the leader replays it
    assert follower.has_queued("p1")  # not reloaded yet: still held, the safe side
    await follower.refresh_open()
    assert not follower.has_queued("p1")


@pytest.mark.asyncio
async def test_two_pods_reclaim_after_lease_expiry_and_stale_ack_is_abandoned():
    dm = FakeDataManager()
    dm.add_position("p1", 0)
    await _enqueue(_pod(dm, "pod-a"), _write(risk_order_id="o1"))

    crashed_rows = await dm.claim(
        "pod-a"
    )  # pod-a claims, then dies before it applies or acks
    dm.now += 61
    await _drain(_pod(dm, "pod-b"))
    assert len(dm.applied) == 1

    # pod-a wakes up with the old claim (token 1): everything it does is refused
    before = _counter("update_position", "abandoned")
    assert await _pod(dm, "pod-a")._replay_durable(crashed_rows[0]) == "abandoned"
    assert _counter("update_position", "abandoned") == before + 1
    assert len(dm.applied) == 1
    assert dm.status_of("update_position", "p1", dm.only_row()["seq"]) == "acked"


@pytest.mark.asyncio
async def test_stale_fencing_token_cannot_ack_a_reclaimed_row():
    dm = FakeDataManager()
    dm.add_position("p1", 0)
    await _enqueue(_pod(dm, "pod-a"), _write(risk_order_id="o1"))
    first = (await dm.claim("pod-a"))[0]
    dm.now += 61
    second = (await dm.claim("pod-a"))[0]  # same owner, newer token
    assert second["fencing_token"] == first["fencing_token"] + 1
    with pytest.raises(APIError) as error:
        await dm.ack(first["idempotency_key"], "pod-a", first["fencing_token"])
    assert error.value.status_code == 409


@pytest.mark.asyncio
async def test_lost_ack_after_apply_is_not_applied_twice_and_not_a_false_never_persisted():
    dm = FakeDataManager()
    dm.add_position("p1", 2)
    pod = _pod(dm, "pod-a")
    await _enqueue(pod, _write(risk_order_id="o1"))
    dm.lose_next_ack = True
    await _drain(pod)
    assert len(dm.applied) == 1  # applied, ack lost, row still claimed
    dm.now += 61  # lease runs out; the row is reclaimed
    await _drain(pod)
    assert (
        len(dm.applied) == 1
    )  # the fields are already there: acked, not applied again
    assert dm.only_row()["status"] == "acked"
    assert "p1" not in pod.never_persisted


@pytest.mark.asyncio
async def test_a_non_cas_result_with_error_unknown_is_a_failure_not_applied():
    dm = FakeDataManager()
    pod = _pod(dm, "pod-a")

    async def update_strategy_position(**kwargs: Any) -> PersistResult:
        return PersistResult(ok=False, error="unknown", reason="permanent")

    pod.register("update_strategy_position", update_strategy_position)
    await _enqueue(pod, _write("sp1", op="update_strategy_position", status="closed"))
    await _drain(pod)
    assert dm.only_row()["status"] == "pending"  # retried, not acked
    assert "sp1" not in pod.never_persisted


@pytest.mark.asyncio
async def test_datetime_fields_compare_equal_across_formats_so_no_second_patch():
    dm = FakeDataManager()
    # the API returns ISO strings with Z; the queued write carried a naive datetime and an aware one
    dm.add_position(
        "p1",
        2,
        updated_at="2026-12-11T10:00:00Z",
        closed_at="2026-12-11T10:00:00+00:00",
    )
    pod = _pod(dm, "pod-a")
    await _enqueue(
        pod,
        _write(
            updated_at=datetime(2026, 12, 11, 10, 0, 0),
            closed_at=datetime(
                2026, 12, 11, 12, 0, 0, tzinfo=timezone(timedelta(hours=2))
            ),
        ),
    )
    await _drain(pod)
    assert dm.applied == []  # already there: acked without a PATCH
    assert dm.only_row()["status"] == "acked"


@pytest.mark.asyncio
async def test_a_different_datetime_is_still_applied():
    dm = FakeDataManager()
    dm.add_position("p1", 2, updated_at="2026-12-11T10:00:00Z")
    pod = _pod(dm, "pod-a")
    await _enqueue(pod, _write(updated_at=datetime(2026, 12, 11, 11, 0, 0)))
    await _drain(pod)
    assert len(dm.applied) == 1


@pytest.mark.asyncio
async def test_a_row_parked_at_the_attempt_cap_clears_pending_and_is_a_visible_loss():
    dm = FakeDataManager()
    dm.add_position("p1", 1)
    dm.max_attempts = 1
    dm.patch_errors = [503]
    pod = _pod(dm, "pod-a")
    await _enqueue(pod, _write(risk_order_id="o1"))
    before = _counter("update_position", "terminal")
    await _drain(pod)
    assert dm.only_row()["status"] == "failed"
    assert _counter("update_position", "terminal") == before + 1
    assert not pod.has_queued("p1")  # live writes are no longer held behind it
    assert "p1" in pod.never_persisted  # but the loss stays visible


@pytest.mark.asyncio
async def test_a_row_parked_elsewhere_clears_only_when_data_manager_says_so():
    dm = FakeDataManager()
    dm.add_position("p1", 1)
    pod = _pod(dm, "pod-a")
    await _enqueue(pod, _write(risk_order_id="o1"))
    dm.only_row()["status"] = (
        "failed"  # parked by data-manager while a crashed holder had it
    )
    await _drain(pod)
    assert not pod.has_queued("p1")  # data-manager's open count is 0


@pytest.mark.asyncio
async def test_an_empty_claim_does_not_clear_a_row_leased_by_an_old_leader():
    dm = FakeDataManager()
    dm.add_position("p1", 1)
    await _enqueue(_pod(dm, "old-leader"), _write(risk_order_id="o1"))
    await dm.claim("old-leader")  # leased: no one else can claim it for 60 s
    pod = _pod(dm, "new-leader")
    with patch.object(prq.time, "monotonic", return_value=prq.time.monotonic() + 600):
        await _drain(pod)  # the claim comes back empty, long after the enqueue
    assert pod.has_queued("p1")  # still open at data-manager: live writes keep waiting


@pytest.mark.asyncio
async def test_a_create_still_in_flight_keeps_the_position_queued_across_a_reload():
    dm = FakeDataManager()
    dm.add_position("p1", 1)
    pod = _pod(dm, "pod-a")
    gate = asyncio.Event()
    real_create = dm.create

    async def slow_create(*args):
        await gate.wait()
        return await real_create(*args)

    with patch.object(dm, "create", slow_create):
        pod.enqueue(_write(risk_order_id="o1"))
        await pod.refresh_open()  # data-manager has nothing yet
        assert pod.has_queued("p1")
        gate.set()
        await asyncio.gather(*pod._persist_tasks)
    assert pod.has_queued("p1")  # confirmed after the last reload began
    await pod.refresh_open()
    assert pod.has_queued("p1")  # and now data-manager counts it


@pytest.mark.asyncio
async def test_a_leaked_count_on_an_active_position_clears_itself_from_data_manager():
    dm = FakeDataManager()
    dm.add_position("p1", 1)
    pod = _pod(dm, "pod-a")
    pod._remote_open["p1"] = 1  # leaked: data-manager has no open row for p1
    assert pod.has_queued("p1")
    await pod.refresh_open()
    assert not pod.has_queued("p1")


@pytest.mark.asyncio
async def test_open_counts_unreadable_holds_every_live_write():
    dm = FakeDataManager()
    dm.add_position("p1", 1)
    pod = _pod(dm, "pod-a")
    dm.open_down = True
    assert await pod.refresh_open() is False
    assert pod.has_queued("p1") and pod.has_queued("never-seen")


def _store_pod(dm: FakeDataManager, name: str = "pod-a"):
    """A pod whose store is the real TradingStoreClient talking to the fake routes, and which is also the
    process-wide queue the store consults."""
    store = TradingStoreClient()
    store.data_manager_client = SimpleNamespace(
        _client=SimpleNamespace(request=dm.request)
    )  # type: ignore[assignment]
    queue = PersistRetryQueue(drain_interval=0.01)
    queue.configure_durable(client=dm, store=store, is_leader=lambda: True, owner=name)
    queue._remote_known = True
    return store, queue


@pytest.mark.asyncio
async def test_an_older_queued_write_never_overwrites_a_newer_live_write():
    dm = FakeDataManager()
    dm.add_position("p1", 1, sl_order_id="sl-old")
    store, queue = _store_pod(dm)
    with patch.object(prq, "persist_retry_queue", queue):
        # the first write failed and is queued: it carries the OLD stop-loss id
        await _enqueue(queue, _write(sl_order_id="sl-queued-old"))
        # a live write with the NEWER id arrives while the old one is still queued
        result = await store.update_position("p1", {"sl_order_id": "sl-live-new"})
        assert result.ok and result.extra == {"queued": True}
        await asyncio.gather(*queue._persist_tasks)
        assert (
            dm.docs["p1"]["sl_order_id"] == "sl-old"
        )  # nothing went straight to data-manager
        for _ in range(3):
            await _drain(queue)
    assert [a[1]["sl_order_id"] for a in dm.applied] == ["sl-queued-old", "sl-live-new"]
    assert (
        dm.docs["p1"]["sl_order_id"] == "sl-live-new"
    )  # the newest write is the one that stays
    assert not queue.has_queued("p1")


@pytest.mark.asyncio
async def test_a_live_write_goes_straight_through_when_nothing_is_queued():
    dm = FakeDataManager()
    dm.add_position("p1", 1)
    store, queue = _store_pod(dm)
    with patch.object(prq, "persist_retry_queue", queue):
        result = await store.update_position("p1", {"sl_order_id": "sl-live"})
    assert result.ok and not result.extra
    assert dm.docs["p1"]["sl_order_id"] == "sl-live"
    assert dm.rows == {}


@pytest.mark.asyncio
async def test_a_replay_is_not_diverted_back_into_the_queue():
    dm = FakeDataManager()
    dm.add_position("p1", 1)
    store, queue = _store_pod(dm)

    async def replay_via_store(**kwargs: Any) -> Any:
        pid = kwargs.pop("_retry_position_id")
        return await store.update_position(
            pid, kwargs
        )  # what the registered handlers do

    queue.register("custom_op", replay_via_store)
    with patch.object(prq, "persist_retry_queue", queue):
        await _enqueue(queue, _write(op="custom_op", sl_order_id="sl-1"))
        await _drain(queue)
    assert dm.docs["p1"]["sl_order_id"] == "sl-1"
    assert len(dm.rows) == 1  # no second row was created by the replay
    assert dm.only_row()["status"] == "acked"


@pytest.mark.asyncio
async def test_a_terminal_loss_does_not_hold_later_live_writes_behind_the_queue():
    dm = FakeDataManager()
    dm.add_position("p1", 1)
    store, queue = _store_pod(dm)
    queue.never_persisted.add("p1")
    with patch.object(prq, "persist_retry_queue", queue):
        result = await store.update_position("p1", {"sl_order_id": "sl-live"})
    assert result.ok and not result.extra
    assert dm.docs["p1"]["sl_order_id"] == "sl-live"


@pytest.mark.asyncio
async def test_a_full_queue_returns_a_failure_instead_of_a_silent_queued_ok():
    dm = FakeDataManager()
    dm.add_position("p1", 1)
    store = TradingStoreClient()
    store.data_manager_client = SimpleNamespace(
        _client=SimpleNamespace(request=dm.request)
    )  # type: ignore[assignment]
    queue = PersistRetryQueue(max_size=1)  # memory mode
    queue.enqueue(_write(sl_order_id="a"))
    with patch.object(prq, "persist_retry_queue", queue):
        result = await store.update_position("p1", {"sl_order_id": "b"})
    assert result.ok is False
    assert result.reason == "transient"


@pytest.mark.asyncio
async def test_a_failing_non_cas_write_is_retried_not_dropped():
    dm = FakeDataManager()
    pod = _pod(dm, "pod-a")

    async def create_position(**kwargs: Any) -> PersistResult:
        return PersistResult(ok=False, error="timeout", reason="transient")

    pod.register("create_position", create_position)
    await _enqueue(pod, _write("p9", op="create_position", symbol="X"))
    await _drain(pod)
    assert dm.only_row()["status"] == "pending"
    assert "p9" not in pod.never_persisted


@pytest.mark.asyncio
@pytest.mark.parametrize("missing", [True, False])
async def test_replay_404_is_terminal_and_counted(missing):
    dm = FakeDataManager()
    if not missing:
        dm.add_position("p1", 7, status="closed")
        dm.docs["p1"]["status"] = "closed"
    pod = _pod(dm, "pod-a")
    await _enqueue(pod, _write(risk_order_id="o1"))
    before = _counter("update_position", "terminal")
    await _drain(pod)
    row = dm.only_row()
    assert row["status"] == "failed"
    assert row["last_error"].startswith("404")
    assert _counter("update_position", "terminal") == before + 1
    assert dm.applied == []
    assert "p1" in pod.never_persisted
    assert not pod.has_pending("p1") or "p1" in pod.never_persisted
    await _drain(pod)
    assert dm.applied == []  # a terminal row is not claimed again


@pytest.mark.asyncio
async def test_a_writer_slipping_in_between_read_and_patch_is_read_again_not_terminal():
    dm = FakeDataManager()
    dm.add_position("p1", 1)
    pod = _pod(dm, "pod-a")
    await _enqueue(pod, _write(risk_order_id="o1"))
    real = dm.cas_update_position
    calls = {"n": 0}

    async def racing(position_id, fields, expected_version):
        calls["n"] += 1
        if calls["n"] == 1:
            dm.versions[position_id] += 10  # another writer wins the race once
        return await real(position_id, fields, expected_version)

    with patch.object(dm, "cas_update_position", racing):
        await _drain(pod)
    assert dm.applied == [("p1", {"risk_order_id": "o1"}, 11)]
    assert dm.only_row()["status"] == "acked"
    assert "p1" not in pod.never_persisted


@pytest.mark.asyncio
@pytest.mark.parametrize("status", [500, 503])
async def test_5xx_retries_then_applies_once(status):
    dm = FakeDataManager()
    dm.add_position("p1", 1)
    dm.patch_errors = [status, status]
    pod = _pod(dm, "pod-a")
    await _enqueue(pod, _write(risk_order_id="o1"))
    await _drain(pod)
    assert dm.only_row()["status"] == "pending"
    assert pod._backoff_until > 0  # the whole queue waits before the next claim
    await _drain(pod)
    assert dm.applied == []
    await _drain(pod)
    assert dm.applied == [("p1", {"risk_order_id": "o1"}, 1)]
    assert dm.only_row()["status"] == "acked"
    assert pod._backoff_until == 0.0
    assert "p1" not in pod.never_persisted


@pytest.mark.asyncio
async def test_backoff_blocks_the_next_claim_until_it_passes():
    dm = FakeDataManager()
    dm.add_position("p1", 1)
    dm.patch_errors = [503]
    pod = _pod(dm, "pod-a")
    await _enqueue(pod, _write(risk_order_id="o1"))
    await pod._drain_durable()
    assert dm.applied == []
    await pod._drain_durable()  # still inside the backoff: no claim at all
    assert dm.only_row()["attempts"] == 1
    pod._backoff_until = 0.0
    await pod._drain_durable()
    assert dm.applied and dm.only_row()["status"] == "acked"


@pytest.mark.asyncio
async def test_a_retrying_head_row_holds_back_the_later_rows_of_its_position():
    dm = FakeDataManager()
    dm.add_position("p1", 1)
    dm.add_position("p2", 1)
    pod = _pod(dm, "pod-a")
    await _enqueue(
        pod,
        _write("p1", risk_order_id="a1"),
        _write("p1", risk_order_id="a2"),
        _write("p2", risk_order_id="b1"),
    )
    dm.patch_errors = [503]  # the first PATCH (p1's head row) fails once
    await _drain(pod)
    # a2 did not overtake the failed head a1 (p2 is another position and may go)
    assert [a for a in dm.applied if a[0] == "p1"] == []
    await _drain(pod)
    assert [a[1]["risk_order_id"] for a in dm.applied if a[0] == "p1"] == ["a1", "a2"]
    assert [a[1]["risk_order_id"] for a in dm.applied if a[0] == "p2"] == ["b1"]
    assert dm.applied.index(("p1", {"risk_order_id": "a1"}, 1)) < next(
        i for i, a in enumerate(dm.applied) if a[1] == {"risk_order_id": "a2"}
    )


@pytest.mark.asyncio
async def test_a_claim_never_outlives_the_lease():
    dm = FakeDataManager()
    for n in range(5):
        dm.add_position(f"p{n}", 0)
    pod = _pod(dm, "pod-a")
    await _enqueue(pod, *[_write(f"p{n}", risk_order_id="o") for n in range(5)])
    real = dm.cas_update_position

    async def slow(position_id, fields, expected_version):
        await asyncio.sleep(0.12)
        return await real(position_id, fields, expected_version)

    with (
        patch.object(dm, "cas_update_position", slow),
        patch.object(prq, "_LEASE_WORK_SECONDS", 0.3),
        patch.object(prq, "_MIN_ROW_SECONDS", 0.1),
    ):
        await _drain(pod)
    done = [r for r in dm.rows.values() if r["status"] == "acked"]
    left = [r for r in dm.rows.values() if r["status"] == "claimed"]
    assert 0 < len(done) < 5  # the pass stopped before the lease could run out
    assert len(done) + len(left) == 5
    assert len(dm.applied) == len(done)  # nothing was applied without being acked
    dm.now += 61  # the lease expires; the rest is reclaimed and finished
    await _drain(pod)
    assert len(dm.applied) == 5
    assert all(r["status"] == "acked" for r in dm.rows.values())


@pytest.mark.asyncio
async def test_only_the_leader_drains():
    dm = FakeDataManager()
    dm.add_position("p1", 0)
    await _enqueue(_pod(dm, "pod-a"), _write(risk_order_id="o1"))
    await _drain(_pod(dm, "pod-b", leader=False))
    assert dm.applied == []
    assert dm.only_row()["status"] == "pending"


@pytest.mark.asyncio
async def test_data_manager_unreachable_falls_back_to_memory():
    dm = FakeDataManager()
    dm.add_position("p1", 0)
    dm.create_down = True
    pod = _pod(dm, "pod-a")
    await _enqueue(pod, _write(risk_order_id="o1"))
    assert pod.depth == 1
    assert pod.has_pending("p1")


@pytest.mark.asyncio
async def test_unknown_position_gets_a_clock_seq_and_replays_when_it_exists():
    dm = FakeDataManager()  # position unknown when queued
    pod = _pod(dm, "pod-a")
    await _enqueue(pod, _write(risk_order_id="o1"), _write(risk_order_id="o2"))
    seqs = sorted(r["seq"] for r in dm.rows.values())
    assert seqs[1] == seqs[0] + 1
    dm.add_position("p1", 3)
    await _drain(pod)
    await _drain(pod)
    assert [a[1]["risk_order_id"] for a in dm.applied] == ["o1", "o2"]


@pytest.mark.asyncio
async def test_seq_collision_with_another_pod_takes_the_next_seq():
    dm = FakeDataManager()
    dm.add_position("p1", 0)
    await _enqueue(_pod(dm, "pod-a"), _write(risk_order_id="o1"))
    # a second pod queues a different write for the same position and meets the same seq
    await _enqueue(_pod(dm, "pod-b"), _write(risk_order_id="o2"))
    assert sorted(seq for (_op, _pid, seq) in dm.rows) == [1, 2]
    pod = _pod(dm, "pod-a")
    await _drain(pod)
    assert [a[1]["risk_order_id"] for a in dm.applied] == ["o1", "o2"]


@pytest.mark.asyncio
async def test_without_durable_mode_enqueue_stays_in_memory():
    queue = PersistRetryQueue()
    assert queue.enqueue(_write(risk_order_id="o1")) is True
    assert queue.depth == 1


@pytest.mark.asyncio
async def test_restart_with_rows_already_queued_in_data_manager_holds_live_writes():
    dm = FakeDataManager()
    dm.add_position("p1", 1, sl_order_id="sl-old")
    old_store, old_pod = _store_pod(dm, "pod-old")
    await _enqueue(
        old_pod, _write(sl_order_id="sl-queued")
    )  # queued, then the pod is replaced

    store = TradingStoreClient()
    store.data_manager_client = SimpleNamespace(
        _client=SimpleNamespace(request=dm.request)
    )  # type: ignore[assignment]
    new_pod = PersistRetryQueue(
        drain_interval=0.01
    )  # nothing in memory, nothing loaded
    new_pod.configure_durable(
        client=dm, store=store, is_leader=lambda: True, owner="pod-new"
    )
    with patch.object(prq, "persist_retry_queue", new_pod):
        # before the first load every write waits: unknown is treated as queued
        early = await store.update_position("p2", {"sl_order_id": "x"})
        assert early.extra == {"queued": True}
        await new_pod.refresh_open()  # what startup does before live writes run
        assert new_pod.has_queued("p1") and not new_pod.has_queued("p3")
        live = await store.update_position("p1", {"sl_order_id": "sl-live-new"})
        assert live.extra == {"queued": True}
        await asyncio.gather(*new_pod._persist_tasks)
        assert dm.docs["p1"]["sl_order_id"] == "sl-old"
        for _ in range(3):
            await _drain(new_pod)
    assert [a[1]["sl_order_id"] for a in dm.applied if a[0] == "p1"] == [
        "sl-queued",
        "sl-live-new",
    ]
    assert dm.docs["p1"]["sl_order_id"] == "sl-live-new"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("method", "args", "op", "key"),
    [
        (
            "update_strategy_position",
            ("sp1", {"status": "closed"}),
            "update_strategy_position",
            "sp1",
        ),
        (
            "update_position_contribution",
            ("sp1", {"status": "closed"}),
            "update_position_contribution",
            "sp1",
        ),
        (
            "create_strategy_position",
            ({"strategy_position_id": "sp1", "symbol": "X"},),
            "create_strategy_position",
            "sp1",
        ),
        (
            "create_position_contribution",
            ({"contribution_id": "c1", "symbol": "X"},),
            "create_position_contribution",
            "c1",
        ),
    ],
)
async def test_strategy_and_contribution_live_writes_wait_and_say_so_honestly(
    method, args, op, key
):
    from shared.mysql_client import DataManagerPositionClient

    dm = FakeDataManager()
    queue = _pod(dm, "pod-a")
    await _enqueue(queue, _write(key, op=op, status="open"))
    client = DataManagerPositionClient.__new__(DataManagerPositionClient)
    with patch.object(prq, "persist_retry_queue", queue):
        result = await getattr(client, method)(*args)
    # not reported as persisted: the caller sees "queued", not a fake ok
    assert result.ok is False
    assert result.reason == "queued"
    assert result.extra == {"queued": True}
    await asyncio.gather(*queue._persist_tasks)
    seqs = sorted(r["seq"] for r in dm.rows.values())
    assert len(seqs) == 2 and seqs[1] > seqs[0]
    assert {r["op"] for r in dm.rows.values()} == {op}


@pytest.mark.asyncio
async def test_a_contribution_close_with_close_seq_is_never_diverted():
    from shared.mysql_client import DataManagerPositionClient

    dm = FakeDataManager()
    queue = _pod(dm, "pod-a")
    await _enqueue(
        queue, _write("sp1", op="update_position_contribution", status="open")
    )
    client = DataManagerPositionClient.__new__(DataManagerPositionClient)
    sentinel = PersistResult(ok=False, error="stale close", reason="permanent")
    with (
        patch.object(prq, "persist_retry_queue", queue),
        patch.object(
            DataManagerPositionClient, "_update_contribution_cas", return_value=sentinel
        ) as cas,
    ):
        result = await client.update_position_contribution("sp1", {"close_seq": 2.0})
    assert cas.await_count == 1  # straight to the close_seq compare-and-set
    assert result is sentinel  # the real result, a CAS failure stays visible
    assert len(dm.rows) == 1  # nothing was added to the queue


def test_a_queued_result_is_not_queued_a_second_time():
    from tradeengine import strategy_position_manager as spm

    queued = PersistResult(
        ok=False,
        reason="queued",
        operation="update_strategy_position",
        position_id="sp1",
    )
    with patch.object(spm.persist_retry_queue, "enqueue") as enqueue:
        spm._on_persist_failure(queued, {"symbol": "X"})
    assert enqueue.call_count == 0


@pytest.mark.asyncio
async def test_open_route_missing_404_queues_every_live_write():
    dm = FakeDataManager()
    dm.add_position("p1", 1)
    store, queue = _store_pod(dm)

    async def missing():
        raise APIError("not found", status_code=404)

    with (
        patch.object(dm, "open_counts", missing),
        patch.object(prq, "persist_retry_queue", queue),
    ):
        assert await queue.refresh_open() is False
        result = await store.update_position("p1", {"sl_order_id": "live"})
        assert result.extra == {
            "queued": True
        }  # held, not written ahead of anything unseen
        await asyncio.gather(*queue._persist_tasks)
    assert dm.docs["p1"].get("sl_order_id") is None
    assert len(dm.rows) == 1
