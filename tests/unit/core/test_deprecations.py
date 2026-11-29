"""Deprecated public names: still importable, warn when used, never at import.

Each deprecated name keeps working until 5.0. Its own tests elsewhere check
that it still behaves; these tests pin the deprecation contract itself.
"""

import importlib
import pkgutil
import subprocess
import sys
import warnings

import pytest

from django.test import RequestFactory

import django_smart_ratelimit
from django_smart_ratelimit import messages
from django_smart_ratelimit.backends.memory import MemoryBackend

REMOVAL = "will be removed in django-smart-ratelimit 5.0"

# (dotted module, attribute path). Called with no arguments: the warning fires
# before the deprecated code runs, so a TypeError from missing arguments
# afterwards does not matter here.
CALLABLES = [
    ("django_smart_ratelimit.performance", "RateLimitCache"),
    ("django_smart_ratelimit.performance", "PerformanceMonitor"),
    ("django_smart_ratelimit.performance", "BatchRateLimitProcessor"),
    ("django_smart_ratelimit.performance", "RateLimitOptimizer"),
    ("django_smart_ratelimit.performance", "RateLimitMetrics"),
    ("django_smart_ratelimit.performance", "timed"),
    ("django_smart_ratelimit.performance", "get_memory_usage"),
    ("django_smart_ratelimit.logging", "set_request_context"),
    ("django_smart_ratelimit.logging", "get_request_context"),
    ("django_smart_ratelimit.logging", "clear_request_context"),
    ("django_smart_ratelimit.logging", "RateLimitLogEvent"),
    ("django_smart_ratelimit.logging", "log_rate_limit_check"),
    ("django_smart_ratelimit.logging", "log_backend_event"),
    ("django_smart_ratelimit.logging", "log_circuit_breaker_event"),
    ("django_smart_ratelimit.logging", "log_adaptive_event"),
    ("django_smart_ratelimit.logging", "StructuredLoggingMiddleware"),
    ("django_smart_ratelimit.plugins", "discover_plugins"),
    ("django_smart_ratelimit.plugins", "get_all_backends"),
    ("django_smart_ratelimit.configuration", "RateLimitConfigManager"),
    ("django_smart_ratelimit.configuration", "DynamicRateLimitConfig"),
    ("django_smart_ratelimit.configuration", "RateLimitConditions.is_staff"),
    ("django_smart_ratelimit.configuration", "get_rate_limit_config"),
    ("django_smart_ratelimit.configuration", "register_rate_limit_config"),
    ("django_smart_ratelimit.configuration", "create_dynamic_config"),
    ("django_smart_ratelimit.configuration", "create_api_config_with_tiers"),
    ("django_smart_ratelimit.auth_utils", "get_user_info"),
    ("django_smart_ratelimit.auth_utils", "get_client_info"),
    ("django_smart_ratelimit.auth_utils", "has_permission"),
    ("django_smart_ratelimit.auth_utils", "is_staff_user"),
    ("django_smart_ratelimit.auth_utils", "is_superuser"),
    ("django_smart_ratelimit.auth_utils", "get_user_role"),
    ("django_smart_ratelimit.backends.utils", "test_backend_connection"),
    ("django_smart_ratelimit.backends.utils", "get_backend_metrics"),
    ("django_smart_ratelimit.backends.utils", "get_sliding_window_start"),
    ("django_smart_ratelimit.backends.utils", "create_lua_script_hash"),
    ("django_smart_ratelimit.backends.utils", "validate_lua_script_args"),
    ("django_smart_ratelimit.backends.utils", "format_lua_args"),
    ("django_smart_ratelimit.backends.utils", "log_operation_result"),
    ("django_smart_ratelimit.backends.utils", "cleanup_memory_data"),
    ("django_smart_ratelimit.backends.utils", "BackendOperationMixin"),
    (
        "django_smart_ratelimit.backends.utils",
        "TokenBucketHelper.calculate_tokens_and_metadata",
    ),
    ("django_smart_ratelimit.backends.multi", "BackendHealthChecker"),
    ("django_smart_ratelimit.decorator", "ratelimit_batch"),
    ("django_smart_ratelimit.utils", "should_skip_common_browser_requests"),
    ("django_smart_ratelimit.views", "ratelimit_metrics_view"),
]

BACKEND_METHODS = [
    "incr_with_circuit_breaker",
    "reset_with_circuit_breaker",
    "get_count_with_circuit_breaker",
    "get_reset_time_with_circuit_breaker",
    "token_bucket_check_with_circuit_breaker",
    "is_circuit_breaker_enabled",
    "get_backend_health_status",
]

MODULE_ATTRIBUTES = [
    ("django_smart_ratelimit.performance", "rate_limit_cache"),
    ("django_smart_ratelimit.performance", "performance_monitor"),
    ("django_smart_ratelimit.performance", "batch_processor"),
    ("django_smart_ratelimit.performance", "optimizer"),
    ("django_smart_ratelimit.configuration", "config_manager"),
    ("django_smart_ratelimit.messages", "ERROR_CONFIGURATION_INVALID"),
    ("django_smart_ratelimit.messages", "ERROR_KEY_GENERATION_FAILED"),
    ("django_smart_ratelimit.messages", "LOG_BACKEND_ERROR"),
    ("django_smart_ratelimit.messages", "LOG_CIRCUIT_OPEN"),
    ("django_smart_ratelimit.messages", "LOG_FAILOVER"),
]


def _resolve(module, path):
    obj = importlib.import_module(module)
    for part in path.split("."):
        obj = getattr(obj, part)
    return obj


@pytest.mark.parametrize("module, path", CALLABLES)
def test_deprecated_callable_warns_on_use(module, path):
    target = _resolve(module, path)
    with pytest.warns(DeprecationWarning, match=REMOVAL) as record:
        try:
            target()
        except Exception:  # noqa: S110 - only the warning matters here
            pass
    assert path.split(".")[-1] in str(record[0].message)


@pytest.mark.parametrize("method", BACKEND_METHODS)
def test_deprecated_backend_method_warns_on_use(method):
    backend = MemoryBackend(enable_background_cleanup=False)
    try:
        with pytest.warns(DeprecationWarning, match=REMOVAL):
            try:
                getattr(backend, method)()
            except Exception:  # noqa: S110 - only the warning matters here
                pass
    finally:
        backend.shutdown()


@pytest.mark.parametrize("module, name", MODULE_ATTRIBUTES)
def test_deprecated_module_attribute_warns_on_access(module, name):
    mod = importlib.import_module(module)
    with pytest.warns(DeprecationWarning, match=REMOVAL):
        getattr(mod, name)


def test_importing_every_module_emits_no_deprecation_warning():
    """Deprecations fire on use only.

    Importing the package, which its pytest plugin does in every downstream
    test run, must stay silent.
    """
    modules = [
        m.name
        for m in pkgutil.walk_packages(
            django_smart_ratelimit.__path__, prefix="django_smart_ratelimit."
        )
        if ".migrations" not in m.name
    ]
    code = (
        "import django; django.setup()\n"
        "import importlib\n"
        f"for name in {modules!r}:\n"
        "    try:\n"
        "        importlib.import_module(name)\n"
        "    except ImportError:\n"
        "        pass  # optional dependency missing\n"
        "from django_smart_ratelimit import *  # noqa: F401,F403\n"
    )
    result = subprocess.run(
        [sys.executable, "-W", "error::DeprecationWarning", "-c", code],
        capture_output=True,
        text=True,
        env={**__import__("os").environ, "DJANGO_SETTINGS_MODULE": "tests.settings"},
    )
    assert result.returncode == 0, result.stderr[-2000:]


def test_internal_use_does_not_warn():
    """Internal use of a deprecated name stays silent.

    MultiBackend builds a BackendHealthChecker; its users never touched that
    name and must not see a warning for it.
    """
    from django_smart_ratelimit.backends.multi import MultiBackend

    with warnings.catch_warnings():
        warnings.simplefilter("error", DeprecationWarning)
        backend = MultiBackend(
            backends=[
                {
                    "name": "memory",
                    "backend": "django_smart_ratelimit.backends.memory.MemoryBackend",
                }
            ],
            health_check_interval=0,
        )
        assert backend.incr("deprecation:internal", 60) == 1


def test_deprecated_middleware_warns_once_not_per_request():
    from django_smart_ratelimit.logging import StructuredLoggingMiddleware

    with pytest.warns(DeprecationWarning) as record:
        middleware = StructuredLoggingMiddleware(lambda request: "ok")
        for _ in range(3):
            assert middleware(RequestFactory().get("/")) == "ok"
    assert len(record) == 1


def test_deprecated_singleton_is_created_once():
    from django_smart_ratelimit import performance

    with pytest.warns(DeprecationWarning):
        first = performance.rate_limit_cache
    with pytest.warns(DeprecationWarning):
        assert performance.rate_limit_cache is first


def test_deprecated_names_keep_their_values_and_root_exports():
    with pytest.warns(DeprecationWarning):
        assert messages.LOG_FAILOVER == "Failing over from {primary} to {secondary}"
    # Supported constants are plain attributes.
    with warnings.catch_warnings():
        warnings.simplefilter("error", DeprecationWarning)
        assert messages.ERROR_RATE_LIMIT_EXCEEDED.startswith("Rate limit exceeded")
        from django_smart_ratelimit import (  # noqa: F401
            BackendHealthChecker,
            RateLimitCache,
            RateLimitConfigManager,
            get_client_info,
            get_user_info,
            has_permission,
        )


def test_deprecated_mixin_keeps_the_mro():
    """A deprecated mixin without an __init__ keeps the MRO.

    The next class's __init__ (here BaseBackend's) still runs.
    """
    from django_smart_ratelimit.backends.base import BaseBackend
    from django_smart_ratelimit.backends.utils import BackendOperationMixin

    class Backend(BackendOperationMixin, BaseBackend):
        def incr(self, key, period):
            return 1

        def get_count(self, key, period=60):
            return 0

        def get_reset_time(self, key):
            return None

        def reset(self, key):
            pass

    with pytest.warns(DeprecationWarning):
        backend = Backend()
    assert hasattr(backend, "fail_open")  # set by BaseBackend.__init__


def test_deprecated_class_still_works():
    from django_smart_ratelimit.performance import RateLimitMetrics

    with pytest.warns(DeprecationWarning):
        metrics = RateLimitMetrics()
    metrics.record_request("k", allowed=False, duration=0.5)
    assert metrics.get_stats("k")["denied_requests"] == 1


@pytest.mark.django_db
def test_deprecated_model_helpers_warn_and_still_work():
    from django.utils import timezone

    from django_smart_ratelimit.models import (
        RateLimitEntry,
        RateLimitLeakyBucket,
        RateLimitTokenBucket,
    )

    now = timezone.now()
    bucket = RateLimitTokenBucket.objects.create(
        key="deprecation:tokens",
        tokens=5,
        last_update=now,
        bucket_size=10,
        refill_rate=0,
    )
    leaky = RateLimitLeakyBucket.objects.create(
        key="deprecation:leaky",
        level=0,
        last_leak=now,
        bucket_capacity=3,
        leak_rate=0,
    )
    calls = [
        lambda: bucket.calculate_current_tokens(),
        lambda: bucket.consume(2),
        lambda: bucket.time_until_tokens(1),
        lambda: leaky.calculate_current_level(),
        lambda: leaky.add_request(1),
        lambda: leaky.time_until_space(1),
        lambda: RateLimitEntry.count_in_window("deprecation:entry", now),
    ]
    results = []
    for call in calls:
        with pytest.warns(DeprecationWarning, match=REMOVAL) as record:
            results.append(call())
        assert len(record) == 1  # internal helper calls do not warn again
    assert results[1] is True and results[4] is True
