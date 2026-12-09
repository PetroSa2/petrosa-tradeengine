"""
Tests for Data Manager position client operations.

Tests the integration between tradeengine and petrosa-data-manager API,
specifically for position tracking and P&L updates.
"""

from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from shared.mysql_client import DataManagerPositionClient


@pytest.fixture
def mock_data_manager_client():
    """Create a mock Data Manager client"""
    client = MagicMock()
    client._client = AsyncMock()
    return client


@pytest.fixture
def position_client(mock_data_manager_client):
    """Create a DataManagerPositionClient with mocked dependencies"""
    with patch(
        "shared.mysql_client.DataManagerClient",
        return_value=mock_data_manager_client,
    ):
        client = DataManagerPositionClient()
        return client


class TestUpsertPosition:
    """Test position upsert functionality"""

    @pytest.mark.asyncio
    async def test_upsert_position_success(self, position_client):
        """Test successful position upsert via Data Manager"""
        # Arrange
        position_client.data_manager_client._client.upsert_one = AsyncMock(
            return_value={"upserted_id": "test_id"}
        )

        position_data = {
            "position_id": "pos_123",
            "symbol": "BTCUSDT",
            "position_side": "LONG",
            "quantity": 0.001,
            "entry_price": 50000.0,
            "status": "open",
        }

        # Act
        result = await position_client.upsert_position(position_data)

        # Assert
        assert result.ok is True
        position_client.data_manager_client._client.upsert_one.assert_called_once()
        call_args = position_client.data_manager_client._client.upsert_one.call_args
        assert call_args.kwargs["database"] == "mongodb"
        assert call_args.kwargs["collection"] == "positions"
        assert call_args.kwargs["filter"] == {"position_id": "pos_123"}
        assert call_args.kwargs["record"] == position_data

    @pytest.mark.asyncio
    async def test_upsert_position_short(self, position_client):
        """Test position upsert for SHORT position"""
        # Arrange
        position_client.data_manager_client._client.upsert_one = AsyncMock(
            return_value={"upserted_id": "test_id"}
        )

        position_data = {
            "position_id": "pos_456",
            "symbol": "ETHUSDT",
            "position_side": "SHORT",
            "quantity": 0.01,
            "entry_price": 3000.0,
            "status": "open",
        }

        # Act
        result = await position_client.upsert_position(position_data)

        # Assert
        assert result.ok is True
        call_args = position_client.data_manager_client._client.upsert_one.call_args
        assert call_args.kwargs["filter"] == {"position_id": "pos_456"}

    @pytest.mark.asyncio
    async def test_upsert_position_requires_position_id(self, position_client):
        """Test position upsert defaults to LONG if position_side not specified"""
        # Arrange
        position_data = {
            "symbol": "BTCUSDT",
            "quantity": 0.001,
            "status": "open",
        }

        # Act
        result = await position_client.upsert_position(position_data)

        # Assert
        assert result.ok is False
        position_client.data_manager_client._client.upsert_one.assert_not_called()

    @pytest.mark.asyncio
    async def test_upsert_position_failure(self, position_client):
        """Test position upsert failure handling"""
        # Arrange
        position_client.data_manager_client._client.upsert_one = AsyncMock(
            side_effect=Exception("Connection failed")
        )

        position_data = {
            "position_id": "pos_failure",
            "symbol": "BTCUSDT",
            "position_side": "LONG",
            "quantity": 0.001,
            "status": "open",
        }

        # Act
        result = await position_client.upsert_position(position_data)

        # Assert
        assert result.ok is False


class TestPositionContractRequests:
    """Pin the request contracts used by the position persistence paths."""

    @pytest.mark.asyncio
    async def test_position_updates_send_plain_column_maps(self, position_client):
        position_client.data_manager_client._client.update_one = AsyncMock(
            return_value={"updated_count": 1}
        )

        update = {"status": "closed", "exit_price": 101.25}
        result = await position_client.update_position("pos-1", update)

        assert result.ok is True
        call = position_client.data_manager_client._client.update_one.call_args
        assert call.kwargs["update"] == update
        assert "$set" not in call.kwargs["update"]

    @pytest.mark.asyncio
    async def test_risk_order_update_uses_updated_count(self, position_client):
        position_client.data_manager_client._client.update_one = AsyncMock(
            return_value={"updated_count": 1}
        )

        result = await position_client.update_position_risk_orders(
            "pos-1", {"stop_loss_order_id": "sl-1"}
        )

        assert result.ok is True

    @pytest.mark.asyncio
    async def test_close_position_sends_plain_column_map(self, position_client):
        position_client.data_manager_client._client.update_one = AsyncMock(
            return_value={"updated_count": 1}
        )

        result = await position_client.close_position(
            "BTCUSDT", "LONG", {"status": "closed", "exit_price": 100.0}
        )

        assert result.ok is True
        call = position_client.data_manager_client._client.update_one.call_args
        assert call.kwargs["update"] == {"status": "closed", "exit_price": 100.0}

    @pytest.mark.asyncio
    async def test_open_positions_query_contains_filter(self, position_client):
        position_client.data_manager_client._client.query = AsyncMock(
            return_value={"data": []}
        )

        await position_client.get_open_positions("strategy-1")

        call = position_client.data_manager_client._client.query.call_args
        assert call.kwargs["filter"] == {
            "status": "open",
            "strategy_id": "strategy-1",
        }
        assert call.kwargs["sort"] == {"entry_time": -1}
        assert "params" not in call.kwargs

    @pytest.mark.asyncio
    async def test_upsert_position_no_upsert_parameter(self, position_client):
        """Verify upsert_one is called without deprecated 'upsert' parameter"""
        # Arrange
        position_client.data_manager_client._client.upsert_one = AsyncMock(
            return_value={"upserted_id": "test_id"}
        )

        position_data = {
            "position_id": "pos_contract",
            "symbol": "BTCUSDT",
            "position_side": "LONG",
            "quantity": 0.001,
            "status": "open",
        }

        # Act
        await position_client.upsert_position(position_data)

        # Assert
        call_args = position_client.data_manager_client._client.upsert_one.call_args
        # Verify no deprecated 'upsert' parameter in call
        assert "upsert" not in call_args.kwargs
        # Verify correct parameters are used
        assert "database" in call_args.kwargs
        assert "collection" in call_args.kwargs
        assert "filter" in call_args.kwargs
        assert "record" in call_args.kwargs

    @pytest.mark.asyncio
    async def test_dedicated_position_writers_use_schema_collections_and_columns(
        self, position_client
    ):
        position_client.data_manager_client._client.insert_one = AsyncMock(
            return_value={"inserted_id": "row-1"}
        )
        payload = {
            "strategy_position_id": "strategy-1",
            "strategy_id": "mean-reversion",
            "symbol": "BTCUSDT",
            "side": "LONG",
            "entry_quantity": 1.0,
            "entry_price": 100.0,
            "entry_time": "2026-09-28T00:00:00Z",
            "position_id": "must-be-dropped",
            "signed_quantity": 1.0,
        }

        result = await position_client.create_strategy_position(payload)

        assert result.ok is True
        call = position_client.data_manager_client._client.insert_one.call_args
        assert call.kwargs["collection"] == "strategy_positions"
        assert call.kwargs["database"] == "mongodb"
        assert "position_id" not in call.kwargs["record"]
        assert "signed_quantity" not in call.kwargs["record"]

    @pytest.mark.asyncio
    async def test_dedicated_close_updates_own_table_by_natural_key(
        self, position_client
    ):
        position_client.data_manager_client._client.update_one = AsyncMock(
            return_value={"updated_count": 1}
        )

        result = await position_client.update_strategy_position(
            "strategy-1",
            {
                "status": "closed",
                "exit_price": 101.0,
                "realized_pnl": 1.0,
                "position_id": "must-be-dropped",
            },
        )

        assert result.ok is True
        call = position_client.data_manager_client._client.update_one.call_args
        assert call.kwargs["collection"] == "strategy_positions"
        assert call.kwargs["filter"] == {"strategy_position_id": "strategy-1"}
        assert call.kwargs["update"] == {
            "status": "closed",
            "exit_price": 101.0,
            "realized_pnl": 1.0,
        }

    @pytest.mark.asyncio
    async def test_exchange_and_contribution_use_distinct_collections(
        self, position_client
    ):
        position_client.data_manager_client._client.insert_one = AsyncMock(
            return_value={"inserted_id": "row-1"}
        )

        exchange = await position_client.create_exchange_position(
            {
                "exchange_position_key": "BTCUSDT_LONG",
                "symbol": "BTCUSDT",
                "side": "LONG",
            }
        )
        contribution = await position_client.create_position_contribution(
            {
                "contribution_id": "contribution-1",
                "strategy_position_id": "strategy-1",
                "symbol": "BTCUSDT",
                "position_side": "LONG",
            }
        )

        assert exchange.ok is True
        assert contribution.ok is True
        calls = position_client.data_manager_client._client.insert_one.call_args_list
        assert [call.kwargs["collection"] for call in calls] == [
            "exchange_positions",
            "position_contributions",
        ]


class TestRestartSafeClose921:
    """#921: decision_id persisted; contribution closed by strategy_position_id."""

    @pytest.mark.asyncio
    async def test_strategy_position_payload_carries_decision_id(self, position_client):
        position_client.data_manager_client._client.insert_one = AsyncMock(
            return_value={"inserted_id": "row-1"}
        )

        await position_client.create_strategy_position(
            {
                "strategy_position_id": "sp-1",
                "symbol": "BTCUSDT",
                "decision_id": "dec-1",
            }
        )

        record = (
            position_client.data_manager_client._client.insert_one.call_args.kwargs[
                "record"
            ]
        )
        assert record["decision_id"] == "dec-1"

    @pytest.mark.asyncio
    async def test_restart_close_matches_active_contribution(self, position_client):
        """A fresh manager has no in-memory contributions; close must still match."""
        from decimal import Decimal

        from tradeengine.strategy_position_manager import StrategyPositionManager

        position_client.data_manager_client._client.update_one = AsyncMock(
            return_value={"updated_count": 1}
        )
        manager = StrategyPositionManager()
        manager.strategy_positions["sp-1"] = {
            "strategy_position_id": "sp-1",
            "decision_id": "dec-1",
            "exchange_position_key": "BTCUSDT_LONG",
        }

        with patch(
            "tradeengine.strategy_position_manager.position_client", position_client
        ):
            await manager._close_contribution(
                "sp-1", Decimal("51000"), 10.0, 2.0, "take_profit"
            )

            # scale-out then final close: second close must still match
            await manager._close_contribution(
                "sp-1", Decimal("52000"), 5.0, 1.0, "take_profit"
            )

        calls = position_client.data_manager_client._client.update_one.call_args_list
        assert len(calls) == 2
        for call in calls:
            assert call.kwargs["collection"] == "position_contributions"
            assert call.kwargs["filter"] == {"strategy_position_id": "sp-1"}
        assert calls[1].kwargs["update"]["exit_price"] == 52000.0
        assert manager.strategy_positions["sp-1"]["decision_id"] == "dec-1"


class _FakeContributions:
    """In-memory position_contributions doc behind the CAS client calls."""

    def __init__(self, close_seq=None):
        self.doc = {"strategy_position_id": "sp-1", "close_seq": close_seq}
        self.before_cas = None  # hook: runs between the read and the CAS

    async def query(self, database, collection, **kwargs):
        return {"data": [{"close_seq": self.doc.get("close_seq")}]}

    async def request(self, method, url, json=None, **kwargs):
        if self.before_cas:
            hook, self.before_cas = self.before_cas, None
            hook()
        if all(self.doc.get(k) == v for k, v in json["filter"].items()):
            self.doc.update(json["set"])
            return {"matched": True}
        return {"matched": False}


class TestContributionCloseSeq921:
    @pytest.mark.asyncio
    async def test_stale_queued_retry_after_final_close_is_noop(self, position_client):
        """Scale-out fails and is queued; final close lands; retry drains."""
        store = _FakeContributions()
        position_client.data_manager_client._client = store

        final = await position_client.update_position_contribution(
            "sp-1", {"exit_price": 52000.0, "close_seq": 2.0}
        )
        stale = await position_client.update_position_contribution(
            "sp-1", {"exit_price": 51000.0, "close_seq": 1.0}
        )

        assert final.ok is True
        assert stale.ok is True
        assert store.doc["exit_price"] == 52000.0
        assert store.doc["close_seq"] == 2.0

    @pytest.mark.asyncio
    async def test_retry_that_goes_stale_in_flight_does_not_overwrite(
        self, position_client
    ):
        """The newer close lands between the stale write's read and its CAS."""
        store = _FakeContributions()
        position_client.data_manager_client._client = store

        def newer_close_lands():
            store.doc.update({"exit_price": 52000.0, "close_seq": 2.0})

        store.before_cas = newer_close_lands
        result = await position_client.update_position_contribution(
            "sp-1", {"exit_price": 51000.0, "close_seq": 1.0}
        )

        assert result.ok is True
        assert store.doc["exit_price"] == 52000.0
        assert store.doc["close_seq"] == 2.0

    @pytest.mark.asyncio
    async def test_newer_close_lands_over_older(self, position_client):
        store = _FakeContributions(close_seq=1.0)
        position_client.data_manager_client._client = store

        result = await position_client.update_position_contribution(
            "sp-1", {"exit_price": 52000.0, "close_seq": 2.0}
        )

        assert result.ok is True
        assert store.doc["exit_price"] == 52000.0

    @pytest.mark.asyncio
    async def test_missing_contribution_is_a_failure(self, position_client):
        client = position_client.data_manager_client._client
        client.query = AsyncMock(return_value={"data": []})
        client.request = AsyncMock()

        result = await position_client.update_position_contribution(
            "sp-1", {"close_seq": 1.0}
        )

        assert result.ok is False
        client.request.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_cas_error_is_a_failure(self, position_client):
        client = position_client.data_manager_client._client
        client.query = AsyncMock(side_effect=RuntimeError("down"))

        result = await position_client.update_position_contribution(
            "sp-1", {"close_seq": 1.0}
        )

        assert result.ok is False
