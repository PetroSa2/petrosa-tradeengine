"""In-memory stand-in for data-manager's pending-entries API (tradeengine#915)."""

import time
from typing import Any

from shared.pending_entry_client import OPEN_STATUSES, PendingEntryConflict
from tradeengine.services.data_manager_client import APIError

# A copy of data-manager's ALLOWED_TRANSITIONS (data_manager/db/repositories/pending_entry_repository.py, PR #1039):
# the store refuses the same moves, so a transition data-manager would answer 422 fails here too. Keep in step.
ALLOWED_TRANSITIONS: dict[str, frozenset[str]] = {
    "submitting": frozenset({"pending", "dropped", "needs_protection"}),
    "pending": frozenset({"placing", "done", "dropped", "needs_protection"}),
    "placing": frozenset({"placing", "pending", "done", "dropped", "needs_protection"}),
    "needs_protection": frozenset({"placing", "done", "dropped"}),
    "done": frozenset(),
    "dropped": frozenset(),
}


class FakePendingEntryStore:
    def __init__(self) -> None:
        self.rows: dict[str, dict[str, Any]] = {}
        self.down = False
        self.calls: list[tuple[str, str]] = []

    def _check(self) -> None:
        if self.down:
            raise ConnectionError("data-manager down")

    async def create(self, client_order_id, status, data):
        self._check()
        self.calls.append(("create", client_order_id))
        if client_order_id not in self.rows:
            self.rows[client_order_id] = {
                "client_order_id": client_order_id,
                "status": status,
                "version": 1,
                "data": dict(data),
            }
        return dict(self.rows[client_order_id])

    async def transition(
        self,
        client_order_id,
        expected_status,
        status,
        fields=None,
        expected_version=None,
    ):
        self._check()
        self.calls.append(("transition", f"{expected_status}>{status}"))
        if status not in ALLOWED_TRANSITIONS.get(expected_status, frozenset()):
            raise APIError(
                f"{expected_status} -> {status}", status_code=422, body="illegal"
            )
        row = self.rows.get(client_order_id)
        if (
            row is None
            or row["status"] != expected_status
            or (expected_version is not None and row["version"] != expected_version)
        ):
            raise PendingEntryConflict(client_order_id)
        row["status"] = status
        row["version"] += 1
        row["data"].update(fields or {})
        row["updated_at"] = time.time()
        return dict(row)

    async def get(self, client_order_id):
        self._check()
        row = self.rows.get(client_order_id)
        if row is None:
            raise KeyError(client_order_id)
        return dict(row)

    async def list_open(self):
        self._check()
        return [dict(r) for r in self.rows.values() if r["status"] in OPEN_STATUSES]
