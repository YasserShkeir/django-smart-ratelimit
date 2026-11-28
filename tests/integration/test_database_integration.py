"""Integration tests for DatabaseBackend.

These tests verify the database backend works correctly in real-world
scenarios with actual database connections.

Tests cover:
- Fixed window and sliding window algorithms
- Token bucket algorithm
- Decorator integration
- Middleware integration
- SQLite (runs by default)
- PostgreSQL (requires Docker or external database)
- MySQL (requires Docker or external database)
"""

import os

import pytest

from django.test import RequestFactory

# Check database availability
POSTGRES_AVAILABLE = os.environ.get("DATABASE_URL", "").startswith("postgres")
MYSQL_AVAILABLE = os.environ.get("DATABASE_URL", "").startswith("mysql")


@pytest.fixture
def database_backend():
    """Create a DatabaseBackend for testing."""
    from django_smart_ratelimit.backends.database import DatabaseBackend

    backend = DatabaseBackend(
        algorithm="fixed_window",
        enable_background_cleanup=False,
        enable_circuit_breaker=False,
    )
    yield backend
    backend.clear_all()
    backend.shutdown()


@pytest.fixture
def sliding_backend():
    """Create a DatabaseBackend with sliding window algorithm."""
    from django_smart_ratelimit.backends.database import DatabaseBackend

    backend = DatabaseBackend(
        algorithm="sliding_window",
        enable_background_cleanup=False,
        enable_circuit_breaker=False,
    )
    yield backend
    backend.clear_all()
    backend.shutdown()


@pytest.fixture
def request_factory():
    """Create a request factory for testing."""
    return RequestFactory()


@pytest.mark.skipif(not POSTGRES_AVAILABLE, reason="PostgreSQL not configured")
@pytest.mark.django_db(transaction=True)
class TestPostgreSQLIntegration:
    """Integration tests specific to PostgreSQL.

    These tests require PostgreSQL to be available and configured
    via the DATABASE_URL environment variable.
    """

    def test_postgres_concurrent_access(self, database_backend):
        """Test concurrent access with PostgreSQL row locking."""
        import threading

        key = "postgres:concurrent:1"
        results = []
        lock = threading.Lock()

        def increment():
            for _ in range(10):
                count = database_backend.incr(key, 60)
                with lock:
                    results.append(count)

        threads = [threading.Thread(target=increment) for _ in range(5)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()

        # With proper locking, we should have exactly 50 increments
        assert database_backend.get_count(key, 60) == 50

    def test_postgres_select_for_update(self, database_backend):
        """Test that SELECT FOR UPDATE works correctly."""
        key = "postgres:lock:1"

        # Multiple rapid requests should not lose counts
        for _ in range(100):
            database_backend.incr(key, 60)

        assert database_backend.get_count(key, 60) == 100
