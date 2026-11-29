"""Unit tests for RateLimitEntry model.

Tests cover:
- Model creation and validation
- is_expired() method
- cleanup_expired() class method
- count_in_window() class method
- String representation
"""

from datetime import timedelta

import pytest

from django.utils import timezone

from django_smart_ratelimit.models import RateLimitEntry


@pytest.fixture
def entry_data():
    """Base data for creating entries."""
    now = timezone.now()
    return {
        "key": "user:42",
        "timestamp": now,
        "expires_at": now + timedelta(minutes=1),
    }


@pytest.mark.django_db
class TestRateLimitEntryMethods:
    """Test RateLimitEntry model methods."""

    def test_is_expired_when_expired(self, entry_data):
        """Test is_expired returns True when entry has expired."""
        entry_data["timestamp"] = timezone.now() - timedelta(hours=2)
        entry_data["expires_at"] = timezone.now() - timedelta(hours=1)
        entry = RateLimitEntry.objects.create(**entry_data)

        assert entry.is_expired() is True

    def test_str_representation(self, entry_data):
        """Test string representation of entry."""
        entry = RateLimitEntry.objects.create(**entry_data)
        str_repr = str(entry)

        assert "user:42" in str_repr

    def test_cleanup_expired_with_batch_size(self):
        """Test cleanup_expired with small batch size."""
        now = timezone.now()

        # Create 20 expired entries
        for i in range(20):
            RateLimitEntry.objects.create(
                key=f"expired:{i}",
                timestamp=now - timedelta(hours=2),
                expires_at=now - timedelta(hours=1),
            )

        deleted = RateLimitEntry.cleanup_expired(batch_size=5)

        assert deleted == 20
        assert RateLimitEntry.objects.count() == 0


@pytest.mark.django_db
class TestRateLimitEntrySlidingWindowScenarios:
    """Test realistic sliding window scenarios."""

    def test_sliding_window_rate_limiting(self):
        """Simulate a sliding window rate limit check."""
        now = timezone.now()
        key = "api:client_123"
        limit = 5
        window_seconds = 60

        # Add some requests
        for i in range(3):
            RateLimitEntry.objects.create(
                key=key,
                timestamp=now - timedelta(seconds=i * 10),
                expires_at=now + timedelta(seconds=window_seconds),
            )

        window_start = now - timedelta(seconds=window_seconds)
        current_count = RateLimitEntry.count_in_window(key, window_start)

        # Should allow more requests
        assert current_count < limit
        remaining = limit - current_count
        assert remaining == 2
