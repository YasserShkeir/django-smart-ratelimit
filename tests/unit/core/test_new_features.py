"""
Tests for new features: enums, custom response handlers, and custom time windows.

Covers issues:
- #44: StrEnum for algorithms and keys
- #45: Custom HttpResponse / render(template)
- #16: JSON response decorator parameter
- #7 / #22: Custom time windows
"""

import uuid
from unittest.mock import Mock

from django.http import HttpResponse
from django.test import RequestFactory, override_settings

from django_smart_ratelimit import rate_limit
from tests.utils import BaseBackendTestCase


def _unique_key():
    """Generate a unique key to avoid cross-test state leaks."""
    return f"test:{uuid.uuid4().hex[:8]}"


# =============================================================================
# Issue #44: StrEnum for algorithms and keys
# =============================================================================


# =============================================================================
# Issue #45 / #16: Custom response handlers and JSON responses
# =============================================================================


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
        RATELIMIT_RESPONSE_HANDLER="tests.unit.core.test_new_features.custom_handler"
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
            RATELIMIT_RESPONSE_HANDLER="tests.unit.core.test_new_features.custom_handler"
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


# =============================================================================
# Issue #7 / #22: Custom time windows
# =============================================================================


# =============================================================================
# Issue #46: Async safety (documentation test)
# =============================================================================


# =============================================================================
# Import / Export tests
# =============================================================================
