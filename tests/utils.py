"""
Test utilities for reducing duplicate code in rate limiting tests.

This module provides common test patterns, mock backends, and utilities
that are used across multiple test files.
"""

import time
from typing import Any, Dict, List, Optional, Tuple
from unittest.mock import patch

from django.test import TestCase

from django_smart_ratelimit import BaseBackend, MemoryBackend


class MockBackend(BaseBackend):
    """
    Mock backend for testing that provides consistent behavior.

    This eliminates the need to duplicate mock backend code across test files.
    """

    def __init__(
        self,
        fail_health_check: bool = False,
        fail_operations: bool = False,
        fail_only_specific_operations: Optional[List[str]] = None,
        **_kwargs,
    ):
        """Initialize mock backend with failure options."""
        self.fail_health_check = fail_health_check
        self.fail_operations = fail_operations
        self.fail_only_specific_operations = fail_only_specific_operations or []
        self.operation_calls = []
        self.storage = {}

    def _should_fail_operation(self, operation: str) -> bool:
        """Check if operation should fail based on configuration."""
        if self.fail_operations:
            return True
        return operation in self.fail_only_specific_operations

    def incr(self, key: str, period: int) -> int:
        """Mock incr method."""
        self.operation_calls.append(("incr", key, period))
        if self._should_fail_operation("incr"):
            raise Exception("Mock backend operation failed")

        current = self.storage.get(key, 0)
        self.storage[key] = current + 1
        return current + 1

    def get_count(self, key: str, period: int = 60) -> int:
        """Mock get_count method."""
        self.operation_calls.append(("get_count", key))
        if self._should_fail_operation("get_count"):
            raise Exception("Mock backend operation failed")
        # Return 1 for test compatibility if no storage exists
        return self.storage.get(key, 1)

    def get_reset_time(self, key: str) -> Optional[int]:
        """Mock get_reset_time method."""
        self.operation_calls.append(("get_reset_time", key))
        if self._should_fail_operation("get_reset_time"):
            raise Exception("Mock backend operation failed")
        return int(time.time()) + 3600

    def reset(self, key: str) -> None:
        """Mock reset method."""
        self.operation_calls.append(("reset", key))
        if self._should_fail_operation("reset"):
            # Don't fail health check calls
            if "__health_check_" in key:
                return
            raise Exception("Mock backend operation failed")
        self.storage.pop(key, None)

    def increment(self, key: str, window_seconds: int, limit: int) -> Tuple[int, int]:
        """Mock increment method."""
        self.operation_calls.append(("increment", key, window_seconds, limit))
        if self._should_fail_operation("increment"):
            raise Exception("Mock backend operation failed")

        count = self.incr(key, window_seconds)
        remaining = max(0, limit - count)
        return count, remaining

    def cleanup_expired(self) -> int:
        """Mock cleanup_expired method."""
        self.operation_calls.append(("cleanup_expired",))
        if self._should_fail_operation("cleanup_expired"):
            raise Exception("Mock backend operation failed")
        return 10

    def health(self) -> Dict[str, Any]:
        """Mock health method (alias for health_check)."""
        return self.health_check()

    def health_check(self) -> Dict[str, Any]:
        """Mock health check method."""
        if self.fail_health_check:
            return {"healthy": False, "error": "Mock health check failed"}
        return {"healthy": True, "backend": "mock"}


class BaseBackendTestCase(TestCase):
    """
    Base test case for backend tests with common setup and utilities.

    This reduces setup code duplication across backend test classes.
    """

    def setUp(self):
        """Set up test fixtures."""
        self.backend = self.get_backend()
        self.test_key = "test_key"
        self.test_period = 60
        self.test_limit = 10

    def tearDown(self):
        """Clean up after tests."""
        if hasattr(self.backend, "clear_all"):
            self.backend.clear_all()

        # Stop background threads
        if hasattr(self.backend, "shutdown"):
            self.backend.shutdown()

    def get_backend(self):
        """Override this method to return the backend to test."""
        return MemoryBackend()

    def assert_increment_behavior(self, key: str, period: int, expected_count: int):
        """Assert that incrementing a key results in expected count."""
        count = self.backend.incr(key, period)
        self.assertEqual(count, expected_count)

    def assert_get_count(self, key: str, expected_count: int):
        """Assert that getting count returns expected value."""
        count = self.backend.get_count(key)
        self.assertEqual(count, expected_count)

    def assert_reset_behavior(self, key: str):
        """Assert that resetting a key works correctly."""
        # First increment to create some data
        self.backend.incr(key, self.test_period)

        # Verify data exists
        count_before = self.backend.get_count(key)
        self.assertGreater(count_before, 0)

        # Reset
        self.backend.reset(key)

        # Verify reset
        count_after = self.backend.get_count(key)
        self.assertEqual(count_after, 0)

    def assert_get_reset_time(self, key: str, should_exist: bool = True):
        """Assert that get_reset_time returns expected result."""
        reset_time = self.backend.get_reset_time(key)

        if should_exist:
            self.assertIsNotNone(reset_time)
            self.assertIsInstance(reset_time, int)
            self.assertGreater(reset_time, int(time.time()))
        else:
            self.assertIsNone(reset_time)

    def create_test_data(self, key: str, count: int = 1):
        """Create test data by incrementing a key."""
        for _ in range(count):
            self.backend.incr(key, self.test_period)


class AlgorithmTestMixin:
    """
    Mixin for algorithm tests that provides common algorithm testing patterns.

    This eliminates duplicate algorithm testing code across test files.
    """

    def assert_algorithm_respects_limits(
        self, algorithm, backend, key: str, limit: int, period: int
    ):
        """Assert that algorithm respects rate limits."""
        # Should allow up to limit requests
        for i in range(limit):
            is_allowed, metadata = algorithm.is_allowed(backend, key, limit, period)
            self.assertTrue(is_allowed, f"Request {i+1} should be allowed")
            # Allow for floating point precision issues
            expected_remaining = limit - i - 1
            self.assertAlmostEqual(
                metadata["tokens_remaining"], expected_remaining, places=1
            )

        # Next request should be denied
        is_allowed, metadata = algorithm.is_allowed(backend, key, limit, period)
        self.assertFalse(is_allowed, "Request beyond limit should be denied")

    def assert_algorithm_metadata_format(self, metadata: Dict[str, Any]):
        """Assert that algorithm metadata has expected format."""
        required_fields = ["tokens_remaining", "tokens_requested", "bucket_size"]
        for field in required_fields:
            self.assertIn(field, metadata, f"Metadata missing field: {field}")
            self.assertIsInstance(metadata[field], (int, float))

    def assert_algorithm_refill_behavior(
        self, algorithm, backend, key: str, limit: int, period: int
    ):
        """Assert that algorithm refills tokens correctly."""
        # Consume all tokens
        for _ in range(limit):
            algorithm.is_allowed(backend, key, limit, period)

        # Should be denied
        is_allowed, _ = algorithm.is_allowed(backend, key, limit, period)
        self.assertFalse(is_allowed)

        # Mock time passage
        import time

        current_time = time.time()
        with patch("time.time") as mock_time:
            mock_time.return_value = current_time + period

            # Should be allowed again after refill
            is_allowed, metadata = algorithm.is_allowed(backend, key, limit, period)
            self.assertTrue(is_allowed, "Should be allowed after refill period")

        # This is a placeholder for backend-specific recovery testing
        # Subclasses should implement specific recovery scenarios


def generate_test_keys(count: int = 10, prefix: str = "test") -> List[str]:
    """Generate test keys for testing."""
    return [f"{prefix}:{i}" for i in range(count)]


def run_concurrent_operations(
    operation_func, num_threads: int = 5, operations_per_thread: int = 10
):
    """Run concurrent operations for testing thread safety."""
    import threading

    results = []
    errors = []

    def worker():
        try:
            for _ in range(operations_per_thread):
                result = operation_func()
                results.append(result)
        except Exception as e:
            errors.append(e)

    threads = []
    for _ in range(num_threads):
        thread = threading.Thread(target=worker)
        threads.append(thread)
        thread.start()

    for thread in threads:
        thread.join()

    return results, errors


def create_test_user(
    username="testuser", email="test@example.com", password="testpass123"
):
    """Create a test user with default credentials."""
    from django.contrib.auth.models import User

    return User.objects.create_user(
        username=username,
        email=email,
        password=password,
    )


def create_test_staff_user(
    username="staffuser", email="staff@example.com", password="testpass123"
):
    """Create a staff test user with default credentials."""
    from django.contrib.auth.models import User

    return User.objects.create_user(
        username=username,
        email=email,
        password=password,
        is_staff=True,
    )


def create_test_superuser(
    username="superuser", email="super@example.com", password="testpass123"
):
    """Create a superuser test user with default credentials."""
    from django.contrib.auth.models import User

    return User.objects.create_user(
        username=username,
        email=email,
        password=password,
        is_staff=True,
        is_superuser=True,
    )
