"""Unit tests for RateLimitTokenBucket model.

Tests cover:
- Model creation and validation
- Unique key constraint
- calculate_current_tokens() method
- consume() method
- time_until_tokens() method
- cleanup_stale() class method
- String representation
"""

from datetime import timedelta

import pytest

from django.utils import timezone

from django_smart_ratelimit.models import RateLimitTokenBucket

# The refill maths reads the wall clock. Comparing a live refill against a tight
# tolerance flaked on slow CI runners (50.588 tokens where 50 +/- 0.1 was
# expected), so every test in this module runs on one frozen instant.
_FROZEN_NOW = timezone.now()


@pytest.fixture(autouse=True)
def _freeze_now(monkeypatch):
    monkeypatch.setattr(timezone, "now", lambda: _FROZEN_NOW)


@pytest.fixture
def bucket_data():
    """Base data for creating token buckets."""
    return {
        "key": "api:client_123",
        "tokens": 100.0,
        "last_update": timezone.now(),
        "bucket_size": 100,
        "refill_rate": 10.0,  # 10 tokens per second
    }


@pytest.mark.django_db
class TestRateLimitTokenBucketTimeUntilTokens:
    """Test RateLimitTokenBucket.time_until_tokens() method."""

    def test_time_until_tokens_accounts_for_partial_refill(self, bucket_data):
        """Test that partial refill is accounted for."""
        bucket_data["tokens"] = 10.0
        bucket_data["refill_rate"] = 10.0
        bucket_data["last_update"] = timezone.now() - timedelta(seconds=2)
        bucket = RateLimitTokenBucket.objects.create(**bucket_data)

        # Current: 10 + (2 * 10) = 30
        # Need 50, deficit = 20
        # At 10 tokens/sec, need 2 more seconds
        wait_time = bucket.time_until_tokens(50)

        assert wait_time == pytest.approx(2.0)

    def test_time_until_tokens_zero_refill_rate(self, bucket_data):
        """Test that a zero refill rate does not raise ZeroDivisionError."""
        bucket_data["tokens"] = 0.0
        bucket_data["refill_rate"] = 0.0  # bucket never refills
        bucket_data["last_update"] = timezone.now()
        bucket = RateLimitTokenBucket.objects.create(**bucket_data)

        # With no refill, the requested tokens will never become available.
        wait_time = bucket.time_until_tokens(50)

        assert wait_time == float("inf")

    def test_time_until_tokens_zero_refill_rate_already_available(self, bucket_data):
        """Test zero refill rate still returns 0 when tokens are available."""
        bucket_data["tokens"] = 50.0
        bucket_data["refill_rate"] = 0.0
        bucket_data["last_update"] = timezone.now()
        bucket = RateLimitTokenBucket.objects.create(**bucket_data)

        wait_time = bucket.time_until_tokens(30)

        assert wait_time == 0.0


@pytest.mark.django_db
class TestRateLimitTokenBucketStr:
    """Test RateLimitTokenBucket string representation."""

    def test_str_representation(self, bucket_data):
        """Test string representation."""
        bucket_data["tokens"] = 75.5
        bucket_data["bucket_size"] = 100
        bucket = RateLimitTokenBucket.objects.create(**bucket_data)

        str_repr = str(bucket)

        assert "api:client_123" in str_repr
        assert "75.5" in str_repr
        assert "100" in str_repr


@pytest.mark.django_db
class TestRateLimitTokenBucketCleanup:
    """Test RateLimitTokenBucket.cleanup_stale() method."""

    def test_cleanup_stale_respects_days_parameter(self, bucket_data):
        """Test cleanup_stale respects the days parameter."""
        now = timezone.now()

        # Buckets updated 5 days ago
        for i in range(5):
            RateLimitTokenBucket.objects.create(
                key=f"bucket:{i}",
                tokens=100.0,
                last_update=now - timedelta(days=5),
                bucket_size=100,
                refill_rate=10.0,
            )

        # With days=7, these should NOT be deleted
        deleted = RateLimitTokenBucket.cleanup_stale(days=7)
        assert deleted == 0
        assert RateLimitTokenBucket.objects.count() == 5

        # With days=3, these SHOULD be deleted
        deleted = RateLimitTokenBucket.cleanup_stale(days=3)
        assert deleted == 5
        assert RateLimitTokenBucket.objects.count() == 0

    def test_cleanup_stale_with_batch_size(self):
        """Test cleanup_stale with batch_size parameter."""
        now = timezone.now()

        # Create 15 stale buckets
        for i in range(15):
            RateLimitTokenBucket.objects.create(
                key=f"stale:{i}",
                tokens=100.0,
                last_update=now - timedelta(days=30),
                bucket_size=100,
                refill_rate=10.0,
            )

        deleted = RateLimitTokenBucket.cleanup_stale(days=7, batch_size=5)

        assert deleted == 15
        assert RateLimitTokenBucket.objects.count() == 0


@pytest.mark.django_db
class TestRateLimitTokenBucketRealWorldScenarios:
    """Test realistic token bucket scenarios."""

    def test_burst_then_steady_rate(self):
        """Test burst capability followed by steady rate."""
        bucket = RateLimitTokenBucket.objects.create(
            key="api:user_burst",
            tokens=100.0,  # Full bucket
            last_update=timezone.now(),
            bucket_size=100,
            refill_rate=10.0,  # 10 per second
        )

        # Burst: consume 50 tokens at once
        assert bucket.consume(50) is True
        bucket.refresh_from_db()
        assert bucket.tokens == pytest.approx(50.0)

        # Try to consume another 60 - should fail (only ~50 available)
        # Note: No time has passed in test, so no refill
        assert bucket.consume(60) is False
