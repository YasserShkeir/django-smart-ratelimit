"""Unit tests for DatabaseBackend.

Tests cover:
- Basic increment operations (fixed window and sliding window)
- check_rate_limit() method
- get_count() method
- reset() method
- Token bucket algorithm support
- Concurrent access (thread safety)
- Connection failure handling
- Circuit breaker integration
- Cleanup functionality
- Health checks
"""

from datetime import timedelta
from unittest.mock import patch

import pytest

from django.db import DatabaseError
from django.utils import timezone

from django_smart_ratelimit.backends.database import DatabaseBackend
from django_smart_ratelimit.models import (
    RateLimitCounter,
    RateLimitEntry,
    RateLimitTokenBucket,
)


@pytest.fixture
def backend():
    """Create a database backend instance for testing."""
    backend = DatabaseBackend(
        algorithm="fixed_window",
        fail_open=False,
        cleanup_interval=300,
        batch_cleanup_size=1000,
        enable_background_cleanup=False,  # Disable for tests
        enable_circuit_breaker=False,  # Disable for basic tests
    )
    yield backend
    backend.shutdown()


@pytest.fixture
def sliding_backend():
    """Create a database backend with sliding window algorithm."""
    backend = DatabaseBackend(
        algorithm="sliding_window",
        fail_open=False,
        enable_background_cleanup=False,
        enable_circuit_breaker=False,
    )
    yield backend
    backend.shutdown()


@pytest.fixture
def fail_open_backend():
    """Create a database backend with fail_open enabled."""
    backend = DatabaseBackend(
        algorithm="fixed_window",
        fail_open=True,
        enable_background_cleanup=False,
        enable_circuit_breaker=False,
    )
    yield backend
    backend.shutdown()


@pytest.mark.django_db
class TestDatabaseBackendReset:
    """Test DatabaseBackend reset method."""

    def test_reset_clears_sliding_window(self, sliding_backend):
        """Test reset clears sliding window entries."""
        key = "test:reset:sliding"

        sliding_backend.incr(key, 60)
        sliding_backend.incr(key, 60)

        sliding_backend.reset(key)

        assert sliding_backend.get_count(key, 60) == 0


@pytest.mark.django_db
class TestDatabaseBackendGetResetTime:
    """Test DatabaseBackend get_reset_time method."""

    def test_get_reset_time_sliding_window(self, sliding_backend):
        """Test get_reset_time for sliding window."""
        key = "test:resettime:sliding"

        sliding_backend.incr(key, 60)
        reset_time = sliding_backend.get_reset_time(key)

        assert reset_time is not None
        assert reset_time > int(timezone.now().timestamp())


@pytest.mark.django_db
class TestDatabaseBackendTokenBucket:
    """Test DatabaseBackend token bucket operations."""

    def test_token_bucket_zero_bucket_size(self, backend):
        """Test token bucket with zero bucket size always rejects."""
        key = "test:bucket:zero"

        allowed, metadata = backend.token_bucket_check(key, 0, 10.0, 0, 1)

        assert allowed is False
        assert metadata["bucket_size"] == 0

    def test_token_bucket_info(self, backend):
        """Test token_bucket_info returns correct state."""
        key = "test:bucket:info"

        # Create bucket
        backend.token_bucket_check(key, 100, 10.0, 100, 20)

        info = backend.token_bucket_info(key, 100, 10.0)

        assert info["bucket_size"] == 100
        assert info["refill_rate"] == 10.0
        # Should have about 80 tokens
        assert 75 <= info["tokens_remaining"] <= 85

    def test_token_bucket_info_nonexistent(self, backend):
        """Test token_bucket_info for nonexistent bucket."""
        key = "test:bucket:info:nonexistent"

        info = backend.token_bucket_info(key, 100, 10.0)

        assert info["tokens_remaining"] == 100  # Full bucket
        assert info["bucket_size"] == 100


@pytest.mark.django_db
class TestDatabaseBackendFailOpen:
    """Test DatabaseBackend fail_open behavior."""

    def test_explicit_fail_open_false_beats_the_global_setting(self):
        """fail_open=False is kept when RATELIMIT_FAIL_OPEN is True.

        ``fail_open if fail_open else settings.fail_open`` read an explicit
        False as "unset".
        """
        from django.test import override_settings

        with override_settings(RATELIMIT_FAIL_OPEN=True):
            closed = DatabaseBackend(fail_open=False, enable_background_cleanup=False)
            default = DatabaseBackend(enable_background_cleanup=False)
        assert closed.fail_open is False
        assert default.fail_open is True

    def test_fail_open_on_error(self, fail_open_backend):
        """Test fail_open allows request on database error."""
        key = "test:failopen:error"

        with patch.object(
            fail_open_backend, "_incr_fixed_window", side_effect=DatabaseError("test")
        ):
            count = fail_open_backend.incr(key, 60)
            # In fail_open mode, should return 0 (allow)
            assert count == 0


@pytest.mark.django_db
class TestDatabaseBackendCleanup:
    """Test DatabaseBackend cleanup functionality."""

    def test_cleanup_expired_entries(self, backend):
        """Test cleanup removes expired entries."""
        now = timezone.now()

        # Create expired entries
        for i in range(5):
            RateLimitEntry.objects.create(
                key=f"expired:entry:{i}",
                timestamp=now - timedelta(hours=2),
                expires_at=now - timedelta(hours=1),
            )

        # Create active entry
        RateLimitEntry.objects.create(
            key="active:entry:1",
            timestamp=now,
            expires_at=now + timedelta(hours=1),
        )

        deleted = backend.cleanup_expired()

        assert deleted["entries"] >= 5
        assert RateLimitEntry.objects.filter(key="active:entry:1").exists()

    def test_clear_all(self, backend):
        """Test clear_all removes all data."""
        # Create some data
        backend.incr("test:clear:1", 60)
        backend.incr("test:clear:2", 60)
        backend.token_bucket_check("test:clear:bucket", 100, 10.0, 100, 1)

        backend.clear_all()

        assert RateLimitCounter.objects.count() == 0
        assert RateLimitEntry.objects.count() == 0
        assert RateLimitTokenBucket.objects.count() == 0


@pytest.mark.django_db
class TestDatabaseBackendStats:
    """Test DatabaseBackend statistics and health check."""

    def test_get_stats(self, backend):
        """Test get_stats returns correct statistics."""
        # Create some data
        backend.incr("test:stats:1", 60)
        backend.incr("test:stats:2", 60)
        backend.token_bucket_check("test:stats:bucket", 100, 10.0, 100, 1)

        stats = backend.get_stats()

        assert stats["active_counters"] >= 2
        assert stats["token_buckets"] >= 1
        assert stats["algorithm"] == "fixed_window"
        assert "database_vendor" in stats

    def test_health_check_healthy(self, backend):
        """Test health_check returns healthy status."""
        health = backend.health_check()

        assert health["status"] == "healthy"
        assert health["response_time"] >= 0
        assert "database_vendor" in health

    def test_health_check_unhealthy(self, backend):
        """Test health_check returns unhealthy on error."""
        with patch(
            "django_smart_ratelimit.models.RateLimitCounter.objects.exists",
            side_effect=DatabaseError("test"),
        ):
            health = backend.health_check()

            assert health["status"] == "unhealthy"
            assert "error" in health
