"""Typed client for data-manager's pending position writes (te#920 part 2, te#931).

Create, claim, ack and fail. A claim carries a 60 s lease and a fencing token; ack and fail must send the owner and
the token they were given, and data-manager answers 409 when either is stale.
"""

from typing import Any

from tradeengine.services.data_manager_client import DataManagerClient

BASE_PATH = "/api/v1/trading/pending-writes"


class PendingWriteClient:
    def __init__(self) -> None:
        self.data_manager_client = DataManagerClient()

    async def _request(self, method: str, path: str, **kwargs: Any) -> dict[str, Any]:
        return await self.data_manager_client._client.request(method, path, **kwargs)

    async def create(
        self, op: str, position_id: str, seq: int, payload: dict[str, Any]
    ) -> bool:
        """Idempotent on (op, position_id, seq). True when the row is new. A different payload under the same
        key raises APIError 409; a payload data-manager rejects raises APIError 422."""
        response = await self._request(
            "POST",
            BASE_PATH,
            json={"op": op, "position_id": position_id, "seq": seq, "payload": payload},
        )
        return bool(response.get("created"))

    async def claim(self, owner: str, limit: int = 10) -> list[dict[str, Any]]:
        response = await self._request(
            "POST", f"{BASE_PATH}/claim", json={"owner": owner, "limit": limit}
        )
        return [dict(row) for row in response.get("writes", [])]

    async def open_counts(self) -> tuple[dict[str, int], bool]:
        """Open (pending or claimed) rows per position, and whether data-manager cut the list short."""
        response = await self._request("GET", f"{BASE_PATH}/open")
        counts = {str(k): int(v) for k, v in (response.get("positions") or {}).items()}
        return counts, bool(response.get("truncated"))

    async def ack(self, key: str, owner: str, fencing_token: int) -> None:
        await self._request(
            "POST",
            f"{BASE_PATH}/{key}/ack",
            json={"owner": owner, "fencing_token": fencing_token},
        )

    async def fail(
        self, key: str, owner: str, fencing_token: int, reason: str, retry: bool
    ) -> str:
        """Returns the row's new status: pending (will retry) or failed (final, e.g. at the attempt cap)."""
        response = await self._request(
            "POST",
            f"{BASE_PATH}/{key}/fail",
            json={
                "owner": owner,
                "fencing_token": fencing_token,
                "reason": reason[:500] or "unknown",
                "retry": retry,
            },
        )
        return str((response.get("write") or {}).get("status", ""))


pending_write_client = PendingWriteClient()
