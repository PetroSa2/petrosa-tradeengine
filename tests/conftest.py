"""
Global test configuration and fixtures for petrosa-tradeengine.
"""

import os
import sys

# Disable OpenTelemetry auto-initialization during tests (BEFORE any imports)
os.environ["OTEL_NO_AUTO_INIT"] = "1"
os.environ["OTEL_SDK_DISABLED"] = "true"
os.environ["OTEL_PYTHON_LOGGING_AUTO_INSTRUMENTATION_ENABLED"] = "false"

# Set up test environment BEFORE any imports
os.environ.update(
    {
        "ENVIRONMENT": "test",
        "DEPLOYMENT_TIER": "qa",
        "LOG_LEVEL": "DEBUG",
        "NATS_URL": "nats://localhost:4222",
        "BINANCE_API_KEY": "test_api_key",
        "BINANCE_API_SECRET": "test_api_secret",
        "BINANCE_TESTNET": "true",
        "REDIS_URL": "redis://localhost:6379",
        "JWT_SECRET_KEY": "test_jwt_secret_key_for_testing_only",
        "PROMETHEUS_ENABLED": "false",
        "NATS_ENABLED": "false",
        "SIMULATION_ENABLED": "true",
    }
)

# Add tests directory to path for otel_cleanup
sys.path.append(os.path.dirname(__file__))

from collections.abc import Generator  # noqa: E402
from unittest.mock import AsyncMock, MagicMock, Mock, patch  # noqa: E402

import pytest  # noqa: E402
from otel_cleanup import cleanup_logging, restore_all_otel_init_patches  # noqa: E402

# Loaded here, while ``binance`` is still the real package: it subclasses the real
# Client, and several test modules put a mock in ``sys.modules["binance"]``.
import tradeengine.exchange.binance_client  # noqa: E402, F401


# =============================================================================
# GLOBAL BINANCE CLIENT MOCK
# =============================================================================
# This prevents ANY real network calls to Binance during tests
@pytest.fixture(scope="session", autouse=True)
def mock_binance_global():
    """Globally mock Binance clients to prevent network calls."""
    mock_client = Mock()

    # Mock return values for common methods
    mock_client.futures_ping.return_value = {}
    mock_client.futures_account.return_value = {
        "totalWalletBalance": "10000.0",
        "availableBalance": "5000.0",
        "assets": [],
    }
    mock_client.futures_exchange_info.return_value = {"symbols": []}
    mock_client.futures_symbol_ticker.return_value = {
        "symbol": "BTCUSDT",
        "price": "50000.0",
    }
    mock_client.futures_get_open_orders.return_value = []
    mock_client.futures_position_information.return_value = []
    mock_client.futures_get_position_mode.return_value = {"dualSidePosition": False}

    # Patch in all confirmed locations where Client is imported
    with (
        patch("binance.Client", return_value=mock_client),
        patch("tradeengine.exchange.binance.Client", return_value=mock_client),
        patch("tradeengine.leverage_manager.Client", return_value=mock_client),
    ):
        yield {"client": mock_client}


@pytest.fixture(scope="session", autouse=True)
def mock_rate_limit_monitor():
    """Globally mock RateLimitMonitor to prevent NATS connection hangs."""
    mock_monitor = MagicMock()
    mock_monitor.start = AsyncMock()
    mock_monitor.stop = AsyncMock()
    mock_monitor.update_from_headers = AsyncMock()

    with patch(
        "tradeengine.exchange.binance.RateLimitMonitor", return_value=mock_monitor
    ):
        yield mock_monitor


@pytest.fixture(scope="session", autouse=True)
def setup_test_environment() -> Generator[None, None, None]:
    """Set up test environment."""
    yield


@pytest.fixture(autouse=True)
def pending_entry_store(monkeypatch):
    """tradeengine#915: orders persist a pending entry in data-manager first; tests use an in-memory store."""
    from shared import pending_entry_client
    from tests.pending_entry_fake import FakePendingEntryStore

    store = FakePendingEntryStore()
    monkeypatch.setattr(pending_entry_client, "pending_entry_store", store)
    return store


@pytest.fixture(autouse=True)
def cleanup_logging_state():
    """Clean up logging state before and after each test.

    NOTE: We deliberately do NOT call patch.stopall() here because it
    destroys session-scoped mocks (e.g. mock_binance_global).  OTEL
    patch cleanup is handled by restore_all_otel_init_patches() in
    teardown, which selectively restores only otel_init patches.
    """
    # BEFORE test — only reset logging handlers
    cleanup_logging()

    yield


@pytest.fixture(autouse=True)
def _restore_route_config_managers():
    """The config routes hold a module-level manager that the API lifespan sets. The dispatcher falls back to it
    (#728), so a manager left behind by a lifespan test would be read as the live config by any later test that
    runs an order through the dispatcher. Restore the pre-test value after each test."""
    from tradeengine import api_config_routes, api_filter_routes

    saved = (api_config_routes._config_manager, api_filter_routes._config_manager)
    yield
    api_config_routes._config_manager, api_filter_routes._config_manager = saved


@pytest.fixture(autouse=True)
def _restore_persist_retry_queue_mode():
    """te#931: the API lifespan turns on durable mode for the process-wide retry queue. Left on, every later
    test's position and contribution writes would be held behind a queue that never loaded. Restore the
    pre-test mode after each test."""
    from tradeengine.services.persist_retry_queue import persist_retry_queue as queue

    saved = (queue._pending_client, queue._store, queue._is_leader, queue._remote_known)
    yield
    (queue._pending_client, queue._store, queue._is_leader, queue._remote_known) = saved
    # Writes a test left queued would hold later tests' live writes for the same id behind them.
    while not queue._queue.empty():
        queue._queue.get_nowait()
    queue._draining = []
    queue._inflight.clear()
    queue._created_at.clear()
    queue._remote_open.clear()
    queue.never_persisted.clear()


@pytest.fixture(autouse=True)
def _restore_api_module_isolation():
    """Guard against sys.modules["petrosa_otel"] replacement leaking into
    tradeengine.api's module namespace and poisoning app.user_middleware
    with a non-awaitable MagicMock dispatch function.

    Some test modules replace sys.modules["petrosa_otel"] at collection time;
    if tradeengine.api is subsequently imported, config_rate_limit_middleware
    becomes a MagicMock and all TestClient-based tests fail with TypeError at
    starlette/middleware/base.py. This fixture detects and repairs that
    poisoned state before each test, then restores the snapshot after.
    """
    import importlib
    from unittest.mock import MagicMock as _MM

    api_mod = sys.modules.get("tradeengine.api")
    crm = getattr(api_mod, "config_rate_limit_middleware", None) if api_mod else None

    if isinstance(crm, _MM) and api_mod is not None:
        # Temporarily clear mocked petrosa_otel to load the real one
        _mocked = {k: v for k, v in sys.modules.items() if k.startswith("petrosa_otel")}
        for k in _mocked:
            del sys.modules[k]
        try:
            _real_po = importlib.import_module("petrosa_otel")
            _real_crm = getattr(_real_po, "config_rate_limit_middleware", None)
        except ImportError:
            _real_crm = None
        finally:
            # Re-install whatever was there so other tests keep their mock state
            sys.modules.update(_mocked)
            for k in [
                k
                for k in sys.modules
                if k.startswith("petrosa_otel") and k not in _mocked
            ]:
                del sys.modules[k]

        if _real_crm and not isinstance(_real_crm, _MM):
            from starlette.middleware import Middleware
            from starlette.middleware.base import BaseHTTPMiddleware

            api_mod.config_rate_limit_middleware = _real_crm
            api_mod.app.user_middleware = [
                Middleware(BaseHTTPMiddleware, dispatch=_real_crm)
                if (
                    m.cls == BaseHTTPMiddleware
                    and isinstance(m.kwargs.get("dispatch"), _MM)
                )
                else m
                for m in api_mod.app.user_middleware
            ]
            try:
                api_mod.app.middleware_stack = None
            except AttributeError:
                pass

    # Snapshot state (clean if api was poisoned above)
    saved_po = {k: v for k, v in sys.modules.items() if k.startswith("petrosa_otel")}
    api_mod = sys.modules.get("tradeengine.api")
    saved_middleware = list(api_mod.app.user_middleware) if api_mod else None
    saved_crm = (
        getattr(api_mod, "config_rate_limit_middleware", None) if api_mod else None
    )
    saved_setup = getattr(api_mod, "setup_telemetry", None) if api_mod else None

    yield

    # Restore petrosa_otel sys.modules entries
    for k in [k for k in sys.modules if k.startswith("petrosa_otel")]:
        if k in saved_po:
            sys.modules[k] = saved_po[k]
        else:
            del sys.modules[k]
    for k, v in saved_po.items():
        sys.modules[k] = v

    # Restore tradeengine.api singletons
    api_mod = sys.modules.get("tradeengine.api")
    if api_mod is not None and saved_middleware is not None:
        api_mod.app.user_middleware = saved_middleware
        api_mod.config_rate_limit_middleware = saved_crm
        api_mod.setup_telemetry = saved_setup
        try:
            api_mod.app.middleware_stack = None
        except AttributeError:
            pass


@pytest.fixture()
def real_petrosa_otel():
    """Temporarily restore the real petrosa_otel module for tests that need it.

    test_consumer.py replaces sys.modules["petrosa_otel"] with a MagicMock at
    module level, which poisons any subsequent import of petrosa_otel symbols.
    This fixture saves the mock, loads the real module from disk, and restores
    the saved state after the test.
    """
    import importlib

    saved = {k: v for k, v in sys.modules.items() if k.startswith("petrosa_otel")}
    for key in list(sys.modules.keys()):
        if key.startswith("petrosa_otel"):
            del sys.modules[key]
    importlib.import_module("petrosa_otel")
    yield
    for key in list(sys.modules.keys()):
        if key.startswith("petrosa_otel"):
            del sys.modules[key]
    sys.modules.update(saved)

    # AFTER test — reset logging and selectively restore OTEL patches
    cleanup_logging()
    restore_all_otel_init_patches()


# =============================================================================
# SESSION SCOPE MOCKS (Optimization)
# =============================================================================


@pytest.fixture(scope="session")
def mock_mongodb_client_session():
    """Session-scoped Mock MongoDB client."""
    mock_client = Mock()
    mock_db = Mock()
    mock_collection = Mock()
    mock_client.return_value = mock_db
    mock_db.__getitem__.return_value = mock_collection
    mock_collection.find_one.return_value = None
    mock_collection.insert_one.return_value = Mock(inserted_id="test_id")
    mock_collection.find.return_value = []
    return mock_client


@pytest.fixture(scope="session")
def mock_nats_client_session():
    """Session-scoped Mock NATS client."""
    mock_client = AsyncMock()
    mock_client.publish = AsyncMock()
    mock_client.subscribe = AsyncMock()
    mock_client.close = AsyncMock()
    return mock_client


# =============================================================================
# FUNCTION SCOPE FIXTURES (For backward compatibility)
# =============================================================================


def get_real_configure_logging():
    """
    Helper function to get the real configure_logging function, not a mock.

    NOTE: We do NOT call patch.stopall() here because it destroys session-scoped
    mocks (e.g. mock_binance_global). Only reload the otel_init module.
    """
    import importlib
    import sys

    if "otel_init" in sys.modules:
        module = sys.modules["otel_init"]
        module_file = getattr(module, "__file__", None)

        if module_file and module_file.endswith(".py"):
            try:
                importlib.reload(module)

                fresh_otel_init = sys.modules["otel_init"]
                fresh_func = getattr(fresh_otel_init, "configure_logging", None)

                if fresh_func:
                    if "tradeengine.api" in sys.modules:
                        sys.modules["tradeengine.api"].otel_init = fresh_otel_init

                    def wrapped_configure_logging(*args, func=fresh_func, **kwargs):
                        return func(*args, **kwargs)

                    wrapped_configure_logging._module = fresh_otel_init
                    wrapped_configure_logging._original_func = fresh_func
                    return wrapped_configure_logging
            except Exception:
                pass

    import otel_init

    func = otel_init.configure_logging

    def wrapped_configure_logging(*args, **kwargs):
        return func(*args, **kwargs)

    wrapped_configure_logging._module = otel_init
    wrapped_configure_logging._original_func = func
    return wrapped_configure_logging


@pytest.fixture
def mock_mongodb_client(mock_mongodb_client_session):
    """Mock data-manager client for tests that still use this fixture name."""
    yield mock_mongodb_client_session


@pytest.fixture
def mock_nats_client(mock_nats_client_session):
    """Mock NATS client for testing."""
    with patch("nats.connect", return_value=mock_nats_client_session):
        yield mock_nats_client_session


@pytest.fixture
def mock_redis_client():
    """Mock Redis client for testing."""
    with patch("redis.Redis") as mock_redis:
        mock_client = Mock()
        mock_redis.return_value = mock_client
        mock_client.get.return_value = None
        mock_client.set.return_value = True
        mock_client.delete.return_value = 1
        yield mock_client


@pytest.fixture
def sample_signal_data():
    """Sample signal data for testing."""
    return {
        "signal_id": "test_signal_123",
        "symbol": "BTCUSDT",
        "action": "BUY",
        "confidence": 0.85,
        "strategy": "momentum_breakout",
        "timestamp": "2024-01-01T12:00:00Z",
        "metadata": {
            "price": 50000.0,
            "volume": 1.5,
            "stop_loss": 48000.0,
            "take_profit": 55000.0,
        },
    }


@pytest.fixture
def sample_order_data():
    """Sample order data for testing."""
    return {
        "order_id": "test_order_456",
        "symbol": "BTCUSDT",
        "side": "BUY",
        "type": "LIMIT",
        "quantity": 0.001,
        "price": 50000.0,
        "time_in_force": "GTC",
        "status": "NEW",
    }


@pytest.fixture
def mock_binance_client():
    """Mock Binance client for testing."""
    with patch("tradeengine.exchange.binance.BinanceFuturesClient") as mock_client:
        mock_instance = Mock()
        mock_client.return_value = mock_instance
        mock_instance.create_order.return_value = {
            "orderId": 123456,
            "status": "NEW",
            "symbol": "BTCUSDT",
        }
        mock_instance.get_account_info.return_value = {
            "totalWalletBalance": "10000.0",
            "availableBalance": "5000.0",
        }
        yield mock_instance


@pytest.fixture
def mock_environment_variables():
    """Mock environment variables for testing."""
    test_vars = {
        "NATS_URL": "nats://localhost:4222",
        "ENVIRONMENT": "test",
        "LOG_LEVEL": "DEBUG",
    }

    with patch.dict(os.environ, test_vars):
        yield test_vars


# Skip TestClient-based test files in CI due to starlette/httpx incompatibility
_CI_SKIP_FILES = [
    "test_api.py",
    "test_api_config_routes_comprehensive.py",
    "test_api_config_validation.py",
    "test_api_filter_routes.py",
    "test_cio_state.py",
    "test_trading_config_rollback.py",
    "test_span_attributes.py",
    "test_healthz_envelopes.py",
]


def pytest_collection_modifyitems(config, items):
    """Skip TestClient-based tests when running in CI."""
    if os.environ.get("CI") or os.environ.get("GITHUB_ACTIONS"):
        skip_marker = pytest.mark.skip(reason="TestClient tests disabled in CI")
        for item in items:
            if any(f in item.nodeid for f in _CI_SKIP_FILES):
                item.add_marker(skip_marker)
