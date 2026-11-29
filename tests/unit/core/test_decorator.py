"""
Comprehensive Rate Limiting Decorator Test Suite.

This module provides complete test coverage for the @rate_limit decorator
and all its features without duplication. It uses subTests to efficiently
cover all combinations of decorator parameters.
"""

from unittest.mock import Mock, patch

import pytest

from django.contrib.auth.models import AnonymousUser
from django.core.exceptions import ImproperlyConfigured
from django.http import HttpResponse
from django.test import RequestFactory

from django_smart_ratelimit import generate_key, parse_rate, rate_limit
from tests.utils import BaseBackendTestCase, create_test_user

# Check if redis is available
try:
    import redis as redis_module  # noqa: F401

    HAS_REDIS = True
except ImportError:
    HAS_REDIS = False


@pytest.mark.parametrize(
    "rate, expected",
    [
        ("10/s", (10, 1)),
        ("100/m", (100, 60)),
        ("1000/h", (1000, 3600)),
        ("10000/d", (10000, 86400)),
        ("1/s", (1, 1)),
        ("5000/h", (5000, 3600)),
    ],
)
def test_parse_rate_valid(rate, expected):
    assert parse_rate(rate) == expected


@pytest.mark.parametrize("rate", ["10", "10/x", "abc/m", "10/m/s", ""])
def test_parse_rate_invalid_raises(rate):
    with pytest.raises(ImproperlyConfigured):
        parse_rate(rate)


@pytest.mark.parametrize("key", ["test_key", "api:v1", "", "key with spaces"])
def test_generate_key_returns_literal_keys_unchanged(key):
    assert generate_key(key, RequestFactory().get("/")) == key


class RateLimitDecoratorCoreTests(BaseBackendTestCase):
    """
    Core decorator functionality tests.

    Comprehensive and unique tests covering all rate limit decorator features
    including rate parsing, key generation, blocking behavior, algorithm selection,
    and backend integration.
    """

    def setUp(self):
        """Set up test fixtures."""
        super().setUp()
        self.factory = RequestFactory()
        self.user = create_test_user()

    def test_generate_key_callable_authenticated_user(self):
        """Test key generation with callable keys for authenticated users."""
        request = self.factory.get("/")
        request.user = self.user

        def user_key_func(req):
            return f"user:{req.user.id}" if req.user.is_authenticated else "anon"

        result = generate_key(user_key_func, request)
        self.assertEqual(result, f"user:{self.user.id}")

    def test_generate_key_callable_anonymous_user(self):
        """Test key generation with callable keys for anonymous users."""
        request = self.factory.get("/")
        request.user = AnonymousUser()

        def user_key_func(req):
            return f"user:{req.user.id}" if req.user.is_authenticated else "anon"

        result = generate_key(user_key_func, request)
        self.assertEqual(result, "anon")

    def test_generate_key_callable_with_ip_fallback(self):
        """Test key generation with IP fallback logic."""
        request = self.factory.get("/", REMOTE_ADDR="192.168.1.1")
        request.user = AnonymousUser()

        def ip_fallback_key(req):
            if req.user.is_authenticated:
                return f"user:{req.user.id}"
            return f"ip:{req.META.get('REMOTE_ADDR', 'unknown')}"

        result = generate_key(ip_fallback_key, request)
        self.assertEqual(result, "ip:192.168.1.1")

    # =========================================================================
    # DECORATOR BEHAVIOR TESTS - CORE FUNCTIONALITY
    # =========================================================================

    # Check status code is 429, which is what matters
    # Different Django versions may use different HttpResponseTooManyRequests classes

    # =========================================================================
    # REQUEST DETECTION TESTS
    # =========================================================================

    @patch("django_smart_ratelimit.decorator.get_backend")
    def test_decorator_no_request_object_skips_limiting(self, mock_get_backend):
        """Test decorator skips rate limiting when no request object found."""
        mock_backend = Mock()
        mock_get_backend.return_value = mock_backend

        @rate_limit(key="test", rate="10/m")
        def test_function(data):
            return f"Processed: {data}"

        result = test_function("test_data")

        # Should execute normally without rate limiting
        self.assertEqual(result, "Processed: test_data")
        mock_backend.incr.assert_not_called()

    @patch("django_smart_ratelimit.decorator.get_backend")
    def test_decorator_drf_viewset_signature(self, mock_get_backend):
        """Test decorator with DRF ViewSet-style method signature."""
        mock_backend = Mock()
        mock_backend.incr.return_value = 3
        mock_backend.increment.return_value = (3, 7)
        mock_get_backend.return_value = mock_backend

        class TestViewSet:
            @rate_limit(key="ip", rate="10/m")
            def retrieve(self, request, *args, **kwargs):
                return HttpResponse("ViewSet Success")

        viewset = TestViewSet()
        request = self.factory.get("/", REMOTE_ADDR="192.168.1.1")

        response = viewset.retrieve(request, pk=1)

        # Verify request was found and processed
        self.assertEqual(response.status_code, 200)
        mock_backend.increment.assert_called_once()
        # Verify IP key was generated correctly
        args, _ = mock_backend.increment.call_args
        self.assertIn("ip:192.168.1.1", args[0])

    # =========================================================================
    # BACKEND SELECTION TESTS
    # =========================================================================

    # =========================================================================
    # SKIP_IF CONDITION TESTS
    # =========================================================================

    @patch("django_smart_ratelimit.decorator.get_backend")
    def test_decorator_skip_if_exception_continues_with_limiting(
        self, mock_get_backend
    ):
        """Test decorator continues with rate limiting if skip_if raises exception."""
        mock_backend = Mock()
        mock_backend.incr.return_value = 1
        mock_backend.increment.return_value = (1, 9)
        mock_get_backend.return_value = mock_backend

        def failing_skip_if(request):
            raise ValueError("Skip function failed")

        @rate_limit(key="test", rate="10/m", skip_if=failing_skip_if)
        def test_view(request):
            return HttpResponse("Success")

        request = self.factory.get("/")

        response = test_view(request)

        # Should continue with rate limiting despite skip_if failure
        self.assertEqual(response.status_code, 200)
        mock_backend.increment.assert_called_once()

    # =========================================================================
    # ALGORITHM SELECTION TESTS
    # =========================================================================

    @patch("django_smart_ratelimit.decorator.get_backend")
    def test_decorator_token_bucket_with_config(self, mock_get_backend):
        """Test decorator with token bucket algorithm and custom config."""
        mock_backend = Mock()
        mock_backend.incr.return_value = 1
        mock_backend.increment.return_value = (1, 9)
        mock_backend.config = {}
        mock_get_backend.return_value = mock_backend

        algorithm_config = {"bucket_size": 20, "refill_rate": 2.0}

        @rate_limit(
            key="test",
            rate="10/m",
            algorithm="token_bucket",
            algorithm_config=algorithm_config,
        )
        def test_view(request):
            return HttpResponse("Success")

        request = self.factory.get("/")
        response = test_view(request)

        self.assertEqual(response.status_code, 200)
        self.assertEqual(mock_backend.config["algorithm"], "token_bucket")

    # =========================================================================
    # COMPREHENSIVE COMBINATION TESTS
    # =========================================================================


class RateLimitDecoratorEnableSettingTests(BaseBackendTestCase):
    """Tests for RATELIMIT_ENABLE setting in decorator."""

    def setUp(self):
        """Set up test fixtures."""
        super().setUp()
        self.factory = RequestFactory()

    @patch("django_smart_ratelimit.decorator.get_backend")
    def test_decorator_disabled_when_ratelimit_enable_false(self, mock_get_backend):
        """Test that decorator is bypassed when RATELIMIT_ENABLE=False."""
        mock_backend = Mock()
        mock_backend.incr.return_value = 1
        mock_get_backend.return_value = mock_backend

        from django_smart_ratelimit.config import RateLimitSettings

        # Create settings with enabled=False
        disabled_settings = RateLimitSettings(enabled=False)

        @rate_limit(key="test", rate="10/m", settings=disabled_settings)
        def test_view(request):
            return HttpResponse("Success")

        request = self.factory.get("/")
        response = test_view(request)

        # Backend should NOT be called when rate limiting is disabled
        mock_backend.incr.assert_not_called()
        self.assertEqual(response.status_code, 200)

    @patch("django_smart_ratelimit.decorator.get_backend")
    def test_decorator_enabled_when_ratelimit_enable_true(self, mock_get_backend):
        """Test that decorator applies rate limiting when RATELIMIT_ENABLE=True."""
        mock_backend = Mock()
        mock_backend.incr.return_value = 1
        mock_backend.increment.return_value = (1, 9)  # (current_count, remaining)
        mock_get_backend.return_value = mock_backend

        from django_smart_ratelimit.config import RateLimitSettings

        # Create settings with enabled=True
        enabled_settings = RateLimitSettings(enabled=True)

        @rate_limit(key="test", rate="10/m", settings=enabled_settings)
        def test_view(request):
            return HttpResponse("Success")

        request = self.factory.get("/")
        response = test_view(request)

        # Backend should be called when rate limiting is enabled
        self.assertTrue(
            mock_backend.incr.called or mock_backend.increment.called,
            "Backend incr or increment should be called when enabled",
        )
        self.assertEqual(response.status_code, 200)

    @patch("django_smart_ratelimit.decorator.get_backend")
    def test_decorator_disabled_no_429_response(self, mock_get_backend):
        """Test that disabled decorator never returns 429 even for heavy load."""
        mock_backend = Mock()
        # Simulate limit exceeded
        mock_backend.incr.return_value = 1000
        mock_get_backend.return_value = mock_backend

        from django_smart_ratelimit.config import RateLimitSettings

        disabled_settings = RateLimitSettings(enabled=False)

        @rate_limit(key="test", rate="1/m", settings=disabled_settings)
        def test_view(request):
            return HttpResponse("Success")

        # Make many requests - all should succeed
        for _ in range(10):
            request = self.factory.get("/")
            response = test_view(request)
            self.assertEqual(response.status_code, 200)

        # Backend should never be called
        mock_backend.incr.assert_not_called()

    @patch("django_smart_ratelimit.decorator.get_backend")
    def test_decorator_with_django_settings_ratelimit_enable_false(
        self, mock_get_backend
    ):
        """Test decorator uses RATELIMIT_ENABLE from Django settings."""
        mock_backend = Mock()
        mock_backend.incr.return_value = 1
        mock_backend.increment.return_value = (1, 9)
        mock_get_backend.return_value = mock_backend

        from django.test import override_settings

        with override_settings(RATELIMIT_ENABLE=False):
            # Need to reset settings cache for the change to take effect
            from django_smart_ratelimit.config import reset_settings

            reset_settings()

            # Define the decorated view inside the override_settings block
            # so it picks up the disabled setting
            @rate_limit(key="test", rate="10/m")
            def test_view(request):
                return HttpResponse("Success")

            request = self.factory.get("/")
            response = test_view(request)

            # Backend should NOT be called when rate limiting is disabled
            mock_backend.incr.assert_not_called()
            mock_backend.increment.assert_not_called()
            self.assertEqual(response.status_code, 200)
