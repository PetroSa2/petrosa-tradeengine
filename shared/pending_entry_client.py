"""Typed client for data-manager's pending-entries API (tradeengine#915).

A pending entry is an entry order whose protective stop-loss/take-profit legs are not placed yet. It is kept in
data-manager, keyed by the entry's client order id, so a restart cannot lose the legs it owes.
"""

import logging
from typing import Any

from tradeengine.services.data_manager_client import APIError, DataManagerClient

logger = logging.getLogger(__name__)
BASE_PATH = "/api/v1/trading/pending-entries"
PAGE_SIZE = 500
MAX_LIST_PAGES = 100
OPEN_STATUSES = ("submitting", "pending", "placing", "needs_protection")


class PendingEntryConflict(Exception):
    """The expected status (or version) no longer matches: someone else moved the entry."""


class PendingEntryClient:
    def __init__(self) -> None:
        self.data_manager_client = DataManagerClient()

    async def _request(self, method: str, path: str, **kwargs: Any) -> dict[str, Any]:
        return await self.data_manager_client._client.request(method, path, **kwargs)

    async def create(
        self, client_order_id: str, status: str, data: dict[str, Any]
    ) -> dict[str, Any]:
        """Idempotent create. Raises when data-manager is unreachable, so the caller does not submit."""
        response = await self._request(
            "PUT",
            f"{BASE_PATH}/{client_order_id}",
            json={"status": status, "data": data},
        )
        return dict(response["entry"])

    async def get(self, client_order_id: str) -> dict[str, Any]:
        response = await self._request("GET", f"{BASE_PATH}/{client_order_id}")
        return dict(response["entry"])

    async def transition(
        self,
        client_order_id: str,
        expected_status: str,
        status: str,
        fields: dict[str, Any] | None = None,
        expected_version: int | None = None,
    ) -> dict[str, Any]:
        if expected_version is None:
            # data-manager requires a version on every PATCH. Read it, then compare-and-set on it: if anyone
            # moves the row in between, the PATCH is a 409. Callers that hold a lease pass their own version.
            current = await self.get(client_order_id)
            if current.get("status") != expected_status:
                raise PendingEntryConflict(
                    f"status={current.get('status')} expected={expected_status}"
                )
            expected_version = int(current["version"])
        body: dict[str, Any] = {
            "expected_status": expected_status,
            "status": status,
            "expected_version": expected_version,
            "fields": fields or {},
        }
        try:
            response = await self._request(
                "PATCH", f"{BASE_PATH}/{client_order_id}", json=body
            )
        except APIError as exc:
            if exc.status_code == 409:
                raise PendingEntryConflict(str(exc)) from exc
            raise
        return dict(response["entry"])

    async def list_open(self) -> list[dict[str, Any]]:
        """Every open entry."""
        return await self.list_status("open")

    async def list_status(self, status: str) -> list[dict[str, Any]]:
        """Every entry in ``status``. Follows ``next_after`` until the listing is complete; a page that says it was cut
        short but names no continuation raises, so a caller never works from a partial list."""
        entries: list[dict[str, Any]] = []
        after: str | None = None
        for _ in range(MAX_LIST_PAGES):
            params: dict[str, Any] = {"status": status, "limit": PAGE_SIZE}
            if after:
                params["after"] = after
            response = await self._request("GET", BASE_PATH, params=params)
            entries.extend(dict(entry) for entry in response.get("entries", []))
            if not response.get("truncated"):
                return entries
            after = response.get("next_after")
            if not after:
                raise RuntimeError(
                    "pending-entries listing truncated without next_after"
                )
        raise RuntimeError("pending-entries listing did not finish")


pending_entry_store = PendingEntryClient()
