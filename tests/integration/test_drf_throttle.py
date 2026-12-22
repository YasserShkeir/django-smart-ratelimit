"""
Tests for django-smart-ratelimit DRF throttle adapter.

Tests the SmartRateLimitThrottle and related classes that integrate
django-smart-ratelimit with Django REST Framework's throttling system.
"""

import unittest
from unittest.mock import Mock, patch

import pytest

from django.contrib.auth import get_user_model
from django.test import RequestFactory, override_settings

try:
    from rest_framework.response import Response
    from rest_framework.test import APIClient, APITestCase
    from rest_framework.views import APIView

    DRF_AVAILABLE = True
except ImportError:
    DRF_AVAILABLE = False

    # Fallbacks so this module can still be COLLECTED without DRF installed.
    # Every test is skipped via ``pytestmark`` below, but the class bodies are
    # still evaluated at import time, so the base class name must resolve.
    from django.test import TestCase as APITestCase

    APIClient = APIView = Response = object  # type: ignore[assignment,misc]


pytestmark = pytest.mark.skipif(
    not DRF_AVAILABLE, reason="Django REST Framework not installed"
)


@unittest.skipUnless(DRF_AVAILABLE, "DRF not available")
@override_settings(
    INSTALLED_APPS=[
        "django.contrib.auth",
        "django.contrib.contenttypes",
        "django.contrib.sessions",
        "django.contrib.messages",
        "django_smart_ratelimit",
        "rest_framework",
    ],
    REST_FRAMEWORK={
        "DEFAULT_THROTTLE_RATES": {
            "user": "5/minute",
            "anon": "3/minute",
            "custom": "10/minute",
        }
    },
    RATELIMIT_BACKEND="django_smart_ratelimit.backends.memory.MemoryBackend",
)
class SmartRateLimitThrottleTestCase(APITestCase):
    """Test SmartRateLimitThrottle basic functionality."""

    def setUp(self):
        """Set up test fixtures."""
        # Reset backend cache + state so each test sees a fresh MemoryBackend.
        from django_smart_ratelimit.backends import (
            clear_backend_cache,
            get_backend,
        )

        clear_backend_cache()
        backend = get_backend()
        if hasattr(backend, "clear_all"):
            backend.clear_all()

        self.factory = RequestFactory()
        User = get_user_model()
        self.user = User.objects.create_user(
            username="testuser", email="test@example.com", password="testpass"
        )
        self.client = APIClient()

    def tearDown(self):
        """Tear down — reset backend state for isolation."""
        from django_smart_ratelimit.backends import (
            clear_backend_cache,
            get_backend,
        )

        try:
            backend = get_backend()
            if hasattr(backend, "clear_all"):
                backend.clear_all()
        except Exception:
            pass
        clear_backend_cache()

    def test_throttle_unavailable_without_drf(self):
        """Test that throttle raises ImportError when DRF not installed."""
        with patch("django_smart_ratelimit.integrations.drf.BaseThrottle", None):
            from django_smart_ratelimit.integrations.drf import (
                SmartRateLimitThrottle,
            )

            with pytest.raises(ImportError, match="django-rest-framework"):
                SmartRateLimitThrottle()

    def test_rates_drf_accepts_are_enforced(self):
        """DRF reads only a period's first letter ("3/days", "3/minutes").

        parse_rate rejected those, and the throttle treated the rate as missing
        and let every request through.
        """
        from django_smart_ratelimit.integrations.drf import SmartRateLimitThrottle

        for i, rate in enumerate(("3/days", "3/minutes", "3/mins", "3/hr", "3/s")):

            class Throttle(SmartRateLimitThrottle):
                pass

            Throttle.rate = rate
            throttle = Throttle()
            request = self.factory.get("/", REMOTE_ADDR=f"198.51.100.{i}")
            allowed = [throttle.allow_request(request, Mock()) for _ in range(4)]
            assert allowed == [True, True, True, False], rate

    def test_leaky_bucket_throttle_on_the_memory_backend(self):
        """algorithm="leaky_bucket" on the memory backend limits as configured.

        Its generic path read MemoryBackend.get()'s internal entry dict and
        raised on every request after the first, which the throttle treated
        as a backend error: every request was then denied (or, with
        fail-open, allowed).
        """
        from django_smart_ratelimit.integrations.drf import SmartRateLimitThrottle

        class LeakyThrottle(SmartRateLimitThrottle):
            rate = "3/m"
            algorithm = "leaky_bucket"
            algorithm_config = {"leak_rate": 0}

        throttle = LeakyThrottle()
        request = self.factory.get("/", REMOTE_ADDR="198.51.100.77")
        allowed = [throttle.allow_request(request, Mock()) for _ in range(4)]
        assert allowed == [True, True, True, False]

    def test_custom_key_func(self):
        """Test throttle with custom key_func."""
        from django_smart_ratelimit.integrations.drf import (
            SmartRateLimitThrottle,
        )

        def custom_key(request, view):
            """Use a custom header as key."""
            return request.META.get("HTTP_X_CUSTOM_KEY", "default")

        class CustomKeyThrottle(SmartRateLimitThrottle):
            scope = "custom"
            rate = "3/minute"
            key_func = custom_key

        request = self.factory.get("/api/test/")
        request.META["HTTP_X_CUSTOM_KEY"] = "special-key"
        view = Mock()

        throttle = CustomKeyThrottle()
        assert throttle.allow_request(request, view) is True

        # Verify it used custom key
        key = custom_key(request, view)
        assert key == "special-key"

    def test_scoped_throttle_missing_scope_attribute(self):
        """Test ScopedRateLimitThrottle handles missing throttle_scope."""
        from django_smart_ratelimit.integrations.drf import (
            ScopedRateLimitThrottle,
        )

        throttle = ScopedRateLimitThrottle()
        request = self.factory.get("/api/test/")
        request.user = self.user

        # View without throttle_scope
        view = Mock(spec=[])

        # Should allow request and log warning
        with patch("django_smart_ratelimit.integrations.drf.logger") as mock_logger:
            result = throttle.allow_request(request, view)
            assert result is True
            mock_logger.warning.assert_called()

    def test_throttle_success_and_failure(self):
        """Test throttle_success and throttle_failure methods."""
        from django_smart_ratelimit.integrations.drf import (
            SmartRateLimitThrottle,
        )

        throttle = SmartRateLimitThrottle()

        assert throttle.throttle_success() is True
        assert throttle.throttle_failure() is False

    def test_backend_error_fail_open(self):
        """Test throttle allows request when backend fails with fail_open."""
        from django_smart_ratelimit.integrations.drf import (
            SmartRateLimitThrottle,
        )

        throttle = SmartRateLimitThrottle()
        throttle.scope = "user"
        request = self.factory.get("/api/test/")
        request.user = self.user
        view = Mock()

        # Mock backend to raise error but with fail_open=True
        with patch(
            "django_smart_ratelimit.integrations.drf.get_backend"
        ) as mock_get_backend:
            mock_backend = Mock()
            mock_backend.fail_open = True
            mock_backend.incr.side_effect = Exception("Backend down")
            mock_get_backend.return_value = mock_backend

            # Should allow request
            result = throttle.allow_request(request, view)
            assert result is True

    def test_no_rate_configured(self):
        """Test throttle when no rate is configured."""
        from django_smart_ratelimit.integrations.drf import (
            SmartRateLimitThrottle,
        )

        class NoRateThrottle(SmartRateLimitThrottle):
            scope = "nonexistent_scope"

        throttle = NoRateThrottle()
        request = self.factory.get("/api/test/")
        request.user = self.user
        view = Mock()

        # Should allow request (can't throttle without rate)
        result = throttle.allow_request(request, view)
        assert result is True

    def test_get_cost_callable(self):
        """Test get_cost with callable."""
        from django_smart_ratelimit.integrations.drf import (
            SmartRateLimitThrottle,
        )

        def cost_func(request, view):
            return 5

        class CustomCostThrottle(SmartRateLimitThrottle):
            cost = cost_func

        throttle = CustomCostThrottle()
        request = self.factory.get("/api/test/")
        view = Mock()

        cost = throttle.get_cost(request, view)
        assert cost == 5

    def test_cost_passed_once_to_cost_aware_backend(self):
        """A backend whose incr accepts cost is called once with the cost."""
        from django_smart_ratelimit.integrations import drf as drf_module
        from django_smart_ratelimit.integrations.drf import (
            SmartRateLimitThrottle,
        )

        calls = []

        class CostAwareBackend:
            fail_open = True

            def incr(self, key, period, cost=1):
                calls.append((key, period, cost))
                return cost

            def get_reset_time(self, key):
                return None

        class CostThrottle(SmartRateLimitThrottle):
            scope = "custom"
            rate = "10/minute"
            cost = 3

        throttle = CostThrottle()
        request = self.factory.get("/api/test/")
        request.user = self.user
        view = Mock()

        with patch.object(drf_module, "get_backend", return_value=CostAwareBackend()):
            assert throttle.allow_request(request, view) is True

        # incr should be called exactly once, with the full cost.
        assert calls == [(calls[0][0], 60, 3)]

    def test_cost_loops_for_non_cost_backend(self):
        """A backend whose incr lacks cost is called once per token."""
        from django_smart_ratelimit.integrations import drf as drf_module
        from django_smart_ratelimit.integrations.drf import (
            SmartRateLimitThrottle,
        )

        calls = []

        class NoCostBackend:
            fail_open = True

            def incr(self, key, period):
                calls.append((key, period))
                return len(calls)

            def get_reset_time(self, key):
                return None

        class CostThrottle(SmartRateLimitThrottle):
            scope = "custom"
            rate = "10/minute"
            cost = 3

        throttle = CostThrottle()
        request = self.factory.get("/api/test/")
        request.user = self.user
        view = Mock()

        with patch.object(drf_module, "get_backend", return_value=NoCostBackend()):
            assert throttle.allow_request(request, view) is True

        # incr should be called once per token (cost == 3).
        assert len(calls) == 3

    def test_typeerror_from_cost_backend_not_misclassified(self):
        """A TypeError raised inside a cost-aware incr is not silently retried.

        Regression: previously the code caught TypeError from the incr call
        itself and fell back to single-token increments. A TypeError raised
        from *inside* a cost-supporting backend would be misclassified as
        "no cost support" and the backend re-called. It must instead propagate
        to the outer handler (here surfaced via fail_open).
        """
        from django_smart_ratelimit.integrations import drf as drf_module
        from django_smart_ratelimit.integrations.drf import (
            SmartRateLimitThrottle,
        )

        calls = []

        class BuggyCostBackend:
            fail_open = True

            def incr(self, key, period, cost=1):
                calls.append((key, period, cost))
                raise TypeError("internal bug, not a signature mismatch")

            def get_reset_time(self, key):
                return None

        class CostThrottle(SmartRateLimitThrottle):
            scope = "custom"
            rate = "10/minute"
            cost = 3

        throttle = CostThrottle()
        request = self.factory.get("/api/test/")
        request.user = self.user
        view = Mock()

        with patch.object(drf_module, "get_backend", return_value=BuggyCostBackend()):
            # fail_open=True -> request allowed, but the TypeError must NOT
            # trigger a fallback re-call of incr without cost.
            assert throttle.allow_request(request, view) is True

        # incr called exactly once (with cost); no fallback loop attempted.
        assert calls == [(calls[0][0], 60, 3)]

    def test_cost_below_one_cannot_pass_a_reached_limit(self):
        """A cost of 0 or less counts as 1, on every algorithm."""
        from django_smart_ratelimit.integrations.drf import SmartRateLimitThrottle

        for algorithm in (
            "sliding_window",
            "fixed_window",
            "token_bucket",
            "leaky_bucket",
        ):

            class FromRequest(SmartRateLimitThrottle):
                rate = "2/h"
                scope = f"cost-{algorithm}"

                def get_cache_key(self, request, view):
                    return self.scope

                def get_cost(self, request, view):
                    return int(request.GET["n"])

            FromRequest.algorithm = algorithm
            allowed = [
                FromRequest().allow_request(
                    self.factory.get("/api/test/", {"n": n}), Mock()
                )
                for n in (0, -1, 0, -1, -5, 1)
            ]
            with self.subTest(algorithm=algorithm):
                assert allowed == [True, True, False, False, False, False]

    def test_multiple_throttles_on_request(self):
        """Test multiple throttles on same request (different scopes)."""
        from django_smart_ratelimit.integrations.drf import (
            AnonRateLimitThrottle,
            UserRateLimitThrottle,
        )

        request = self.factory.get("/api/test/")
        request.user = self.user
        request.META["REMOTE_ADDR"] = "10.0.0.1"
        view = Mock()

        # Both should start independently
        user_throttle = UserRateLimitThrottle()
        anon_throttle = AnonRateLimitThrottle()

        assert user_throttle.allow_request(request, view) is True
        assert anon_throttle.allow_request(request, view) is True

        # Keys should be different
        user_key = user_throttle.get_cache_key(request, view)
        anon_key = anon_throttle.get_cache_key(request, view)
        assert user_key != anon_key
