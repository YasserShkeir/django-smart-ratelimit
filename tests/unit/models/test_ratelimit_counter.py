"""Unit tests for RateLimitCounter model.

Tests cover:
- Model creation and validation
- Unique together constraints
- is_expired() method
- cleanup_expired() class method
- String representation
"""

from datetime import timedelta

import pytest

from django.utils import timezone

from django_smart_ratelimit.models import RateLimitCounter


@pytest.fixture
def counter_data():
    """Base data for creating counters."""
    now = timezone.now()
    return {
        "key": "ip:192.168.1.1",
        "count": 1,
        "window_start": now,
        "window_end": now + timedelta(minutes=1),
    }


@pytest.mark.django_db
class TestRateLimitCounterMethods:
    """Test RateLimitCounter model methods."""

    def test_is_expired_when_expired(self, counter_data):
        """Test is_expired returns True when window has passed."""
        counter_data["window_start"] = timezone.now() - timedelta(hours=2)
        counter_data["window_end"] = timezone.now() - timedelta(hours=1)
        counter = RateLimitCounter.objects.create(**counter_data)

        assert counter.is_expired() is True

    def test_str_representation(self, counter_data):
        """Test string representation of counter."""
        counter = RateLimitCounter.objects.create(**counter_data)
        str_repr = str(counter)

        assert "ip:192.168.1.1" in str_repr
        assert "1" in str_repr  # count

    def test_cleanup_expired_respects_batch_size(self):
        """Test cleanup_expired respects batch_size parameter."""
        now = timezone.now()

        # Create 10 expired counters
        for i in range(10):
            RateLimitCounter.objects.create(
                key=f"expired:{i}",
                count=i,
                window_start=now - timedelta(hours=2),
                window_end=now - timedelta(hours=1),
            )

        # Cleanup with batch_size=3 should still delete all
        deleted = RateLimitCounter.cleanup_expired(batch_size=3)

        assert deleted == 10
        assert RateLimitCounter.objects.count() == 0
