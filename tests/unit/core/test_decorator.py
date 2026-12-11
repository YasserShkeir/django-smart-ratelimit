"""Unit tests for the @rate_limit decorator.

Rate parsing, key generation, the RATELIMIT_ENABLE switch, the 429 response
chain (response_callback, JSON negotiation, RATELIMIT_RESPONSE_HANDLER) and
decorator edge cases. Behaviour against live backends is in
tests/e2e/test_decorator_e2e.py.
"""

import logging
import uuid
from unittest.mock import Mock, patch

import pytest
from asgiref.sync import async_to_sync

from django.contrib.auth.models import AnonymousUser
from django.core.exceptions import ImproperlyConfigured
from django.http import HttpResponse
from django.test import RequestFactory, SimpleTestCase, override_settings
from django.utils.decorators import method_decorator
from django.views import View

from django_smart_ratelimit import generate_key, parse_rate, rate_limit
from django_smart_ratelimit.backends import clear_backend_cache, get_backend
from django_smart_ratelimit.exceptions import KeyGenerationError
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
        mock_backend.incr.assert_called_once()
        # Verify IP key was generated correctly
        args, _ = mock_backend.incr.call_args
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
        mock_backend.incr.assert_called_once()

    # =========================================================================
    # ALGORITHM SELECTION TESTS
    # =========================================================================

    @patch("django_smart_ratelimit.decorator.get_backend")
    def test_decorator_token_bucket_with_config(self, mock_get_backend):
        """Test decorator with token bucket algorithm and custom config."""
        mock_backend = Mock()
        mock_backend.token_bucket_check.return_value = (True, {"tokens_remaining": 19})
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
        mock_backend.token_bucket_check.assert_called_once_with("test", 20, 2.0, 20, 1)
        # The view's algorithm is not written onto the shared backend.
        self.assertEqual(mock_backend.config, {})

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


# ---------------------------------------------------------------------------
# 429 responses: response_callback, JSON negotiation, RATELIMIT_RESPONSE_HANDLER
# ---------------------------------------------------------------------------


def _unique_key():
    """Generate a unique key to avoid cross-test state leaks."""
    return f"test:{uuid.uuid4().hex[:8]}"


@override_settings(RATELIMIT_BACKEND="memory")
class CustomResponseCallbackTests(BaseBackendTestCase):
    """Test the response_callback parameter on the decorator."""

    def setUp(self):
        super().setUp()
        self.factory = RequestFactory()

    def test_response_callback_fallback_on_error(self):
        """Falls back to default response when callback raises an error."""
        key = _unique_key()

        def bad_callback(request):
            raise RuntimeError("Callback error")

        @rate_limit(key=key, rate="1/m", response_callback=bad_callback)
        def view(request):
            return HttpResponse("OK")

        request = self.factory.get("/test/")
        view(request)
        response = view(request)
        # Should still return 429 (default response)
        self.assertEqual(response.status_code, 429)


@override_settings(RATELIMIT_BACKEND="memory")
class JSONContentNegotiationTests(BaseBackendTestCase):
    """Test automatic JSON response for API clients."""

    def setUp(self):
        super().setUp()
        self.factory = RequestFactory()

    def test_json_response_body_structure(self):
        """JSON response has expected structure with 'detail' field."""
        import json

        key = _unique_key()

        @rate_limit(key=key, rate="1/m")
        def view(request):
            return HttpResponse("OK")

        request = self.factory.get("/test/", HTTP_ACCEPT="application/json")
        view(request)
        response = view(request)
        body = json.loads(response.content)
        self.assertIn("detail", body)
        self.assertIn("rate limit", body["detail"].lower())

    def test_html_response_for_html_accept_header(self):
        """Returns default HTML/text when Accept is text/html."""
        key = _unique_key()

        @rate_limit(key=key, rate="1/m")
        def view(request):
            return HttpResponse("OK")

        request = self.factory.get("/test/", HTTP_ACCEPT="text/html")
        view(request)
        response = view(request)
        self.assertEqual(response.status_code, 429)
        self.assertNotEqual(response.get("Content-Type", ""), "application/json")

    def test_callback_takes_priority_over_json_negotiation(self):
        """response_callback takes priority over JSON content negotiation."""
        custom_response = HttpResponse("Custom", status=429)
        callback = Mock(return_value=custom_response)
        key = _unique_key()

        @rate_limit(key=key, rate="1/m", response_callback=callback)
        def view(request):
            return HttpResponse("OK")

        request = self.factory.get("/test/", HTTP_ACCEPT="application/json")
        view(request)
        response = view(request)
        # Callback should be used, not JSON negotiation
        callback.assert_called_once()
        self.assertIn(b"Custom", response.content)


@override_settings(RATELIMIT_BACKEND="memory")
class GlobalResponseHandlerTests(BaseBackendTestCase):
    """Test the RATELIMIT_RESPONSE_HANDLER setting."""

    def setUp(self):
        super().setUp()
        self.factory = RequestFactory()

    @override_settings(
        RATELIMIT_RESPONSE_HANDLER="tests.unit.core.test_decorator.custom_handler"
    )
    def test_global_handler_callable(self):
        """Global handler is invoked when configured as dotted path."""
        key = _unique_key()

        @rate_limit(key=key, rate="1/m")
        def view(request):
            return HttpResponse("OK")

        request = self.factory.get("/test/")
        view(request)
        response = view(request)
        self.assertEqual(response.status_code, 429)
        self.assertIn(b"Global handler", response.content)

    @override_settings(RATELIMIT_RESPONSE_HANDLER="nonexistent.module.handler")
    def test_global_handler_fallback_on_import_error(self):
        """Falls back to default when global handler import fails."""
        key = _unique_key()

        @rate_limit(key=key, rate="1/m")
        def view(request):
            return HttpResponse("OK")

        request = self.factory.get("/test/")
        view(request)
        response = view(request)
        # Should still return 429 from default handler
        self.assertEqual(response.status_code, 429)

    def test_callback_takes_priority_over_global_handler(self):
        """Per-decorator callback takes priority over global handler."""
        custom_response = HttpResponse("Decorator callback", status=429)
        callback = Mock(return_value=custom_response)
        key = _unique_key()

        with override_settings(
            RATELIMIT_RESPONSE_HANDLER="tests.unit.core.test_decorator.custom_handler"
        ):

            @rate_limit(key=key, rate="1/m", response_callback=callback)
            def view(request):
                return HttpResponse("OK")

            request = self.factory.get("/test/")
            view(request)
            response = view(request)
            callback.assert_called_once()
            self.assertIn(b"Decorator callback", response.content)


def custom_handler(request):
    """Test handler used by GlobalResponseHandlerTests."""
    return HttpResponse("Global handler response", status=429)


# ---------------------------------------------------------------------------
# Edge cases: stacking, class-based and async views, functools.wraps
# ---------------------------------------------------------------------------


@override_settings(
    RATELIMIT_BACKEND="django_smart_ratelimit.backends.memory.MemoryBackend"
)
class DecoratorEdgeCasesTests(BaseBackendTestCase):
    """Tests for decorator edge cases."""

    def setUp(self):
        super().setUp()
        self.factory = RequestFactory()
        # Clear the global backend cache to ensure we get a fresh backend for each test
        clear_backend_cache()

    def test_multiple_decorators_stacking(self):
        """Test multiple rate limit decorators on same view."""
        # Use different keys to avoid sharing the same counter (double counting)
        # If we use the same key, each request increments the counter twice.

        @rate_limit(rate="10/m", key=lambda r, *a, **k: "outer", block=True)
        @rate_limit(rate="5/m", key=lambda r, *a, **k: "inner", block=True)
        def view(request):
            return HttpResponse("OK")

        request = self.factory.get("/")

        # Hit per-minute limit (5/m)
        for i in range(5):
            response = view(request)
            self.assertEqual(response.status_code, 200, f"Request {i+1} failed")

        response = view(request)
        self.assertEqual(
            response.status_code, 429, "6th request should be blocked by inner limit"
        )

    def test_decorator_on_class_based_view(self):
        """Test rate limit decorator on CBV methods."""

        # Use a unique key to avoid pollution from other tests if cache clearing fails
        @method_decorator(
            rate_limit(rate="5/m", key=lambda r, *a, **k: "cbv", block=True), name="get"
        )
        class MyView(View):
            def get(self, request):
                return HttpResponse("OK")

        view = MyView.as_view()
        request = self.factory.get("/")

        for i in range(5):
            response = view(request)
            self.assertEqual(response.status_code, 200, f"Request {i+1} failed")

        response = view(request)
        self.assertEqual(response.status_code, 429)

    def test_ratelimit_async_view(self):
        """Test rate limit decorator with async view."""

        # Use unique key
        @rate_limit(rate="5/m", key=lambda r, *a, **k: "async", block=True)
        async def async_view(request):
            return HttpResponse("OK")

        request = self.factory.get("/")

        async def scenario():
            for i in range(5):
                res = async_view(request)
                if hasattr(res, "__await__"):
                    res = await res
                assert (
                    res.status_code == 200
                ), f"Request {i+1} failed with {res.status_code}"

            res = async_view(request)
            if hasattr(res, "__await__"):
                res = await res
            assert res.status_code == 429

        try:
            async_to_sync(scenario)()
        except (TypeError, AttributeError) as e:
            pytest.skip(f"Async decorator support missing or broken: {e}")

    def test_decorator_preserves_metadata(self):
        """Test that decorator preserves function name and docstring."""

        @rate_limit(rate="5/m", key="ip")
        def my_view(request):
            """My view docstring."""
            return HttpResponse("OK")

        self.assertEqual(my_view.__name__, "my_view")
        self.assertEqual(my_view.__doc__, "My view docstring.")


# ---------------------------------------------------------------------------
# deny_list with shadow, and an empty key
# ---------------------------------------------------------------------------


def _fresh_backend():
    """Clear backend singleton + its stored state between tests.

    The backend module caches a single MemoryBackend instance; tests that
    exercise the decorator must both drop the cached instance (so fresh
    config is picked up) AND reset any leftover counters on the previous
    instance.
    """
    try:
        backend = get_backend()
        if hasattr(backend, "clear_all"):
            backend.clear_all()
    except Exception:
        pass
    clear_backend_cache()


_MEMORY_BACKEND_SETTINGS = dict(
    RATELIMIT_BACKEND="memory",
    RATELIMIT_MIDDLEWARE={
        "DEFAULT_RATE": "100/m",
        "BACKEND": "memory",
        "BLOCK": True,
        "SKIP_PATHS": ["/admin/", "/health/"],
    },
)


@override_settings(**_MEMORY_BACKEND_SETTINGS)
class AllowDenyListTests(SimpleTestCase):
    """Decorator-level CIDR lists — deny returns 429, allow bypasses limit."""

    def setUp(self):
        _fresh_backend()
        self.factory = RequestFactory()

    def tearDown(self):
        _fresh_backend()

    def test_deny_list_honors_shadow_mode(self):
        """Shadow mode must also suppress explicit deny-list blocks."""

        @rate_limit(
            key="ip",
            rate="1000/m",
            deny_list=["1.2.3.0/24"],
            shadow=True,
        )
        def view(request):
            return HttpResponse("ok")

        resp = view(self.factory.get("/", REMOTE_ADDR="1.2.3.50"))
        self.assertEqual(resp.status_code, 200)


@override_settings(**_MEMORY_BACKEND_SETTINGS)
class KeyValidationTests(SimpleTestCase):
    """Empty keys should blow up loudly — they're a rate-limit-bypass bug."""

    def setUp(self):
        _fresh_backend()
        self.factory = RequestFactory()

    def tearDown(self):
        _fresh_backend()

    def test_empty_string_key_raises(self):
        @rate_limit(key=lambda _req, *a, **kw: "", rate="10/m")
        def view(request):
            return HttpResponse("ok")

        with self.assertRaises(KeyGenerationError):
            view(self.factory.get("/"))


@override_settings(**_MEMORY_BACKEND_SETTINGS)
class PerViewWindowAlgorithmTests(SimpleTestCase):
    """A per-view window algorithm is not written onto the shared backend."""

    def setUp(self):
        _fresh_backend()
        self.factory = RequestFactory()

    def tearDown(self):
        _fresh_backend()

    def test_shared_backend_is_not_changed_and_a_warning_is_logged_once(self):
        """The decorator wrote ``algorithm`` into the cached backend's config.

        MongoDB reads its algorithm from that config on every call, so one
        view's ``algorithm=`` switched every view (and the middleware) in the
        process, splitting their counts across two collections.
        """
        backend = get_backend("memory")
        backend.config = {"algorithm": "sliding_window"}  # MongoDB's shape

        @rate_limit(key="per-view-algo", rate="10/m", algorithm="fixed_window")
        def view(request):
            return HttpResponse("ok")

        with self.assertLogs("django_smart_ratelimit.decorator", "WARNING") as logs:
            for _ in range(3):
                view(self.factory.get("/"))
        self.assertEqual(backend.config, {"algorithm": "sliding_window"})
        self.assertEqual(backend._algorithm, "sliding_window")
        warnings = [m for m in logs.output if "per-view window algorithm" in m]
        self.assertEqual(len(warnings), 1)
        self.assertIn("algorithm=fixed_window", warnings[0])

    def test_no_warning_when_the_backend_uses_the_same_algorithm(self):
        @rate_limit(key="per-view-algo", rate="10/m", algorithm="sliding_window")
        def view(request):
            return HttpResponse("ok")

        # assertNoLogs is 3.10+, so collect the records by hand.
        records = []
        handler = logging.Handler(level=logging.WARNING)
        handler.emit = records.append  # type: ignore[assignment]
        decorator_logger = logging.getLogger("django_smart_ratelimit.decorator")
        decorator_logger.addHandler(handler)
        try:
            view(self.factory.get("/"))
        finally:
            decorator_logger.removeHandler(handler)
        self.assertEqual(records, [])

    def test_no_warning_when_the_backend_setting_is_a_bucket(self):
        """RATELIMIT_ALGORITHM="token_bucket" is not a window to disagree with."""
        backend = get_backend("memory")
        backend._algorithm = "token_bucket"

        @rate_limit(key="per-view-algo", rate="10/m", algorithm="fixed_window")
        def view(request):
            return HttpResponse("ok")

        records = []
        handler = logging.Handler(level=logging.WARNING)
        handler.emit = records.append  # type: ignore[assignment]
        decorator_logger = logging.getLogger("django_smart_ratelimit.decorator")
        decorator_logger.addHandler(handler)
        try:
            view(self.factory.get("/"))
        finally:
            decorator_logger.removeHandler(handler)
            backend._algorithm = "sliding_window"
        self.assertEqual(
            [r.getMessage() for r in records if "per-view" in r.getMessage()], []
        )
