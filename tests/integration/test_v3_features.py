"""
End-to-end integration tests for v3 decorator features.

Covers the interactions between the decorator, the pipeline, and the memory
backend — the paths a real application would exercise.
"""

import unittest

from django.http import HttpResponse
from django.test import RequestFactory, SimpleTestCase, override_settings

from django_smart_ratelimit import rate_limit
from django_smart_ratelimit.backends import clear_backend_cache, get_backend
from django_smart_ratelimit.exceptions import KeyGenerationError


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


# All v3 integration tests run against the in-process MemoryBackend. The repo's
# default test settings point at Redis, which isn't available in CI; forcing
# memory here keeps these tests hermetic.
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


if __name__ == "__main__":
    unittest.main()
