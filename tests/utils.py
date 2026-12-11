"""
Test utilities for reducing duplicate code in rate limiting tests.

This module provides common test patterns, mock backends, and utilities
that are used across multiple test files.
"""

import time
from typing import Any, Dict, List, Optional, Tuple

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

        # This is a placeholder for backend-specific recovery testing
        # Subclasses should implement specific recovery scenarios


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


def lazy_db_user(pk=7):
    """A ``request.user`` that, like AuthenticationMiddleware's, loads lazily.

    Loading it raises ``SynchronousOnlyOperation`` on the event loop, as a
    session or user lookup in the database does under ASGI.
    """
    from types import SimpleNamespace

    from django.utils.asyncio import async_unsafe
    from django.utils.functional import SimpleLazyObject

    @async_unsafe
    def load():
        return SimpleNamespace(is_authenticated=True, id=pk, pk=pk)

    return SimpleLazyObject(load)
