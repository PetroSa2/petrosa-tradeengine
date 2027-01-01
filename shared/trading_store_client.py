"""Typed client for the MongoDB-backed trading state exposed by data-manager."""

import asyncio
import logging
from datetime import UTC, datetime

from shared.position_identity import (
    known_strategy,
    unknown_identity_fields,
    without_identity_downgrade,
)
from shared.retry import PersistResult, is_transient_error
from tradeengine.services.data_manager_client import APIError, DataManagerClient

logger = logging.getLogger(__name__)

# Only a write that carries an unknown strategy or decision reads the row first; it must not hold a close up.
_IDENTITY_READ_SECONDS = 2.0


class TradingStoreClient:
    """Persist trading state through data-manager's typed MongoDB endpoints."""

    def __init__(self) -> None:
        self.data_manager_client = DataManagerClient()

    async def connect(self) -> None:
        await self.data_manager_client.connect()

    async def disconnect(self) -> None:
        await self.data_manager_client.disconnect()

    async def health_check(self) -> dict[str, object]:
        """Return data-manager health without exposing the underlying client."""
        try:
            health = await self.data_manager_client._client.health()
            return {
                "status": "healthy"
                if health.get("status") == "healthy"
                else "unhealthy",
                "service": "data-manager",
                "details": health,
            }
        except Exception as exc:
            logger.error("Data Manager health check failed: %s", exc)
            return {"status": "unhealthy", "service": "data-manager", "error": str(exc)}

    async def get_daily_pnl_record(self, date: str) -> dict[str, float | None] | None:
        """Return the daily-P&L row with its loss base; a missing row is None."""
        try:
            response = await self.data_manager_client._client.request(
                "GET", f"/api/v1/trading/daily-pnl/{date}"
            )
        except APIError as exc:
            if exc.status_code == 404:
                return None
            raise
        base = response.get("daily_loss_base")
        return {
            "daily_pnl": float(response["daily_pnl"]),
            "daily_loss_base": None if base is None else float(base),
        }

    async def get_daily_pnl(self, date: str) -> float | None:
        """Return the MongoDB daily-P&L row, treating a missing row as empty."""
        record = await self.get_daily_pnl_record(date)
        return None if record is None else record["daily_pnl"]

    async def update_daily_pnl(
        self, date: str, value: float, daily_loss_base: float | None = None
    ) -> PersistResult:
        """Idempotently store an absolute daily-P&L value.

        The loss base is sent only when given, so a write without it keeps
        the stored one.
        """
        body: dict[str, object] = {
            "daily_pnl": value,
            "updated_at": datetime.now(UTC).isoformat(),
        }
        if daily_loss_base is not None:
            body["daily_loss_base"] = daily_loss_base
        try:
            await self.data_manager_client._client.request(
                "PUT", f"/api/v1/trading/daily-pnl/{date}", json=body
            )
            logger.info(
                "Updated daily P&L for %s: %s via MongoDB trading store", date, value
            )
            return PersistResult(ok=True, operation="update_daily_pnl")
        except Exception as exc:
            logger.error(
                "Failed to update daily P&L for %s (store=mongodb): %s", date, exc
            )
            return PersistResult(
                ok=False,
                error=str(exc),
                reason="transient" if is_transient_error(exc) else "permanent",
                operation="update_daily_pnl",
            )

    async def get_open_positions(self) -> list[dict[str, object]]:
        """Read every open position, following the cursor returned by the API."""
        legacy = self._legacy_override("get_open_positions")
        if legacy is not None:
            return await legacy()
        rows: list[dict[str, object]] = []
        cursor: str | None = ""
        while True:
            params: dict[str, object] = {"status": "open", "limit": 500}
            if cursor:
                params["cursor"] = cursor
            response = await self.data_manager_client._client.request(
                "GET", "/api/v1/trading/positions", params=params
            )
            page = response.get("data", [])
            if isinstance(page, list):
                rows.extend(row for row in page if isinstance(row, dict))
            cursor_value = response.get("next_cursor")
            cursor = str(cursor_value) if cursor_value else None
            if cursor is None:
                return rows

    async def get_position(self, position_id: str) -> dict[str, object] | None:
        """Return one position, treating a missing id as an empty result."""
        legacy = self._legacy_override("get_position")
        if legacy is not None:
            return await legacy(position_id)
        try:
            response = await self.data_manager_client._client.request(
                "GET", f"/api/v1/trading/positions/{position_id}"
            )
        except APIError as exc:
            if exc.status_code == 404:
                return None
            raise
        data = response.get("data", response)
        return data if isinstance(data, dict) else None

    async def create_position(self, position: dict[str, object]) -> PersistResult:
        """Create a position; duplicate ids are an idempotent success."""
        legacy = self._legacy_override("create_position")
        if legacy is not None:
            return await legacy(position)
        position_id = str(position.get("position_id", ""))
        symbol = str(position.get("symbol", ""))
        try:
            await self.data_manager_client._client.request(
                "POST", "/api/v1/trading/positions", json=position
            )
            return PersistResult(
                ok=True,
                operation="create_position",
                symbol=symbol,
                position_id=position_id,
            )
        except APIError as exc:
            if exc.status_code == 409:
                logger.info(
                    "Position %s already exists; treating POST as idempotent",
                    position_id,
                )
                return PersistResult(
                    ok=True,
                    operation="create_position",
                    symbol=symbol,
                    position_id=position_id,
                )
            return PersistResult(
                ok=False,
                error=str(exc),
                reason="transient" if is_transient_error(exc) else "permanent",
                operation="create_position",
                symbol=symbol,
                position_id=position_id,
            )
        except Exception as exc:
            return PersistResult(
                ok=False,
                error=str(exc),
                reason="transient" if is_transient_error(exc) else "permanent",
                operation="create_position",
                symbol=symbol,
                position_id=position_id,
            )

    async def upsert_position(self, position: dict[str, object]) -> PersistResult:
        """Idempotently upsert a position through data-manager's typed API."""
        legacy = self._legacy_override("upsert_position")
        if legacy is not None:
            return await legacy(position)  # type: ignore[no-any-return]
        position_id = str(position.get("position_id", ""))
        symbol = str(position.get("symbol", ""))
        if not position_id:
            return PersistResult(
                ok=False,
                error="position_id is required",
                reason="permanent",
                operation="upsert_position",
                symbol=symbol,
            )
        diverted = self._behind_queue(
            "upsert_position", position_id, dict(position), symbol
        )
        if diverted is not None:
            return diverted
        try:
            if unknown_identity_fields(position):
                # The row may be new, and MySQL needs a strategy_id on it, so "unknown" is dropped only when
                # the stored row knows better. A failed read fails the write: the caller retries it.
                position = without_identity_downgrade(
                    position, await self._stored_identity(position_id)
                )
            response = await self.data_manager_client._client.upsert_one(
                database="mongodb",
                collection="positions",
                filter={"position_id": position_id},
                record=position,
            )
            if response.get("failed", 0):
                return PersistResult(
                    ok=False,
                    error=str(response),
                    reason="permanent",
                    operation="upsert_position",
                    symbol=symbol,
                    position_id=position_id,
                )
            return PersistResult(
                ok=True,
                operation="upsert_position",
                symbol=symbol,
                position_id=position_id,
                extra={
                    "idempotent_duplicate": not bool(response.get("upserted", False))
                },
            )
        except Exception as exc:
            return PersistResult(
                ok=False,
                error=str(exc),
                reason="transient" if is_transient_error(exc) else "permanent",
                operation="upsert_position",
                symbol=symbol,
                position_id=position_id,
            )

    async def _stored_identity(self, position_id: str) -> dict[str, object]:
        """The stored row, {} when there is none. Raises when it cannot be read in time."""
        try:
            row = await asyncio.wait_for(
                self.get_position(position_id), _IDENTITY_READ_SECONDS
            )
        except TimeoutError as exc:
            raise APIError("position identity read timed out") from exc
        return row or {}

    async def stored_strategy_id(self, position_id: str) -> str | None:
        """The real strategy on the stored row, None when it has none. Raises when it cannot be read in time."""
        return known_strategy(
            (await self._stored_identity(position_id)).get("strategy_id")
        )

    @staticmethod
    def _behind_queue(
        operation: str, position_id: str, data: dict[str, object], symbol: str = ""
    ) -> PersistResult | None:
        """See persist_retry_queue.divert_behind_queue (te#931)."""
        from tradeengine.services import persist_retry_queue as queue_module

        return queue_module.divert_behind_queue(operation, position_id, data, symbol)

    async def update_position(
        self, position_id: str, fields: dict[str, object]
    ) -> PersistResult:
        """Patch only caller-provided fields on a position."""
        legacy = self._legacy_override("update_position")
        if legacy is not None:
            return await legacy(position_id, fields)
        diverted = self._behind_queue("update_position", position_id, dict(fields))
        if diverted is not None:
            return diverted
        if unknown_identity_fields(fields):
            stored: dict[str, object] | None
            try:
                stored = await self._stored_identity(position_id)
            except Exception as exc:
                logger.warning(
                    "Stored identity of position %s not readable (%s); unknown identity left out",
                    position_id,
                    exc,
                )
                stored = None
            fields = without_identity_downgrade(fields, stored)
        try:
            await self.data_manager_client._client.request(
                "PATCH", f"/api/v1/trading/positions/{position_id}", json=fields
            )
            return PersistResult(
                ok=True, operation="update_position", position_id=position_id
            )
        except Exception as exc:
            return PersistResult(
                ok=False,
                error=str(exc),
                reason="transient" if is_transient_error(exc) else "permanent",
                operation="update_position",
                position_id=position_id,
                status_code=getattr(exc, "status_code", None),
            )

    async def correct_closed_position(
        self,
        position_id: str,
        correction: dict[str, object],
        fields: dict[str, object],
    ) -> PersistResult:
        """Give a closed row its late P&L (#1032); safe to send again.

        PATCH answers 404 for a closed row. The correction route takes one only while its P&L is unknown and
        audits it, but takes no ``fields`` (the exit order id), so those follow in a PUT.
        """
        path = f"/api/v1/trading/positions/{position_id}"
        try:
            request = self.data_manager_client._client.request
            await request("POST", f"{path}/pnl-correction", json=correction)
            await request("PUT", path, json=fields)
            return PersistResult(
                ok=True, operation="correct_closed_position", position_id=position_id
            )
        except Exception as exc:
            return PersistResult(
                ok=False,
                error=str(exc),
                reason="transient" if is_transient_error(exc) else "permanent",
                operation="correct_closed_position",
                position_id=position_id,
                status_code=getattr(exc, "status_code", None),
            )

    async def get_position_with_version(
        self, position_id: str
    ) -> tuple[dict[str, object], int] | None:
        """The position and its durable write version from one read; None when it does not exist (te#931)."""
        try:
            response = await self.data_manager_client._client.request(
                "GET",
                f"/api/v1/trading/positions/{position_id}",
                params={"include_version": "true"},
            )
        except APIError as exc:
            if exc.status_code == 404:
                return None
            raise
        document = dict(response)
        version = int(document.pop("version", 0) or 0)
        return document, version

    async def cas_update_position(
        self, position_id: str, fields: dict[str, object], expected_version: int
    ) -> None:
        """Patch only while the position's version still equals expected_version.

        Raises APIError: 404 (no open position) and 409 (version moved) are final for the caller;
        anything else is retryable.
        """
        await self.data_manager_client._client.request(
            "PATCH",
            f"/api/v1/trading/positions/{position_id}",
            params={"expected_version": expected_version},
            json=fields,
        )

    async def update_position_risk_orders(
        self, position_id: str, fields: dict[str, object]
    ) -> PersistResult:
        """Patch risk-order fields without adding defaults."""
        legacy = self._legacy_override("update_position_risk_orders")
        if legacy is not None:
            return await legacy(position_id, fields)
        return await self.update_position(position_id, fields)

    async def supersede_position(
        self,
        row_id: str,
        *,
        expected_before: dict[str, object],
        reason_code: str,
        evidence_ref: str,
        applied_by: str,
        approved_by: str,
        dry_run_adjustment_id: str,
    ) -> PersistResult:
        """Apply a primary-key supersede through data-manager#467 only."""
        try:
            await self.data_manager_client._client.request(
                "POST",
                "/api/v1/ledger/positions/supersede",
                json={
                    "id": row_id,
                    "expected_before": expected_before,
                    "reason_code": reason_code,
                    "evidence_ref": evidence_ref,
                    "applied_by": applied_by,
                    "approved_by": approved_by,
                    "dry_run_adjustment_id": dry_run_adjustment_id,
                },
            )
            return PersistResult(ok=True, operation="supersede", position_id=row_id)
        except Exception as exc:
            return PersistResult(
                ok=False,
                error=str(exc),
                reason="transient" if is_transient_error(exc) else "permanent",
                operation="supersede",
                position_id=row_id,
            )

    async def close_position(
        self, symbol: str, position_side: str, fields: dict[str, object]
    ) -> PersistResult:
        """Close the matching open position through its id-based patch endpoint."""
        legacy = self._legacy_override("close_position")
        if legacy is not None:
            return await legacy(symbol, position_side, fields)
        rows = await self.get_open_positions()
        for row in rows:
            if (
                row.get("symbol") == symbol
                and row.get("position_side") == position_side
            ):
                return await self.update_position(str(row["position_id"]), fields)
        return PersistResult(
            ok=False, error="position not found", operation="close_position"
        )

    @staticmethod
    def _legacy_override(name: str) -> object | None:
        try:
            from shared.mysql_client import DataManagerPositionClient, position_client
            from tradeengine.services.data_manager_client import BaseDataManagerClient

            method = getattr(position_client, name)
            original = getattr(DataManagerPositionClient, name)
            if getattr(method, "__func__", method) is not original:
                return method
            query = position_client.data_manager_client._client.query
            if (
                name in {"get_open_positions", "get_position", "upsert_position"}
                and getattr(query, "__func__", query) is not BaseDataManagerClient.query
            ):
                return method
            upsert = position_client.data_manager_client._client.upsert_one
            if (
                name == "upsert_position"
                and getattr(upsert, "__func__", upsert)
                is not BaseDataManagerClient.upsert_one
            ):
                return method
        except (AttributeError, ImportError):
            return None
        return None


trading_store = TradingStoreClient()
