"""Tests for the django-modern-rest (dmr) throttle integration."""

import asyncio
import copy
import dataclasses
import json
import sys
from unittest.mock import patch

import pytest

from django.core.exceptions import ImproperlyConfigured
from django.test import AsyncRequestFactory, RequestFactory, override_settings

dmr = pytest.importorskip("dmr", reason="django-modern-rest not installed")

from dmr import Controller, modify  # noqa: E402
from dmr.plugins.msgspec import MsgspecSerializer  # noqa: E402
from dmr.throttling import Rate  # noqa: E402
from dmr.throttling.cache_keys import BaseThrottleCacheKey  # noqa: E402
from dmr.throttling.headers import RateLimitIETFDraft, RetryAfter  # noqa: E402

from django_smart_ratelimit.backends import clear_backend_cache  # noqa: E402
from django_smart_ratelimit.backends.memory import MemoryBackend  # noqa: E402
from django_smart_ratelimit.integrations.dmr import (  # noqa: E402
    SmartAsyncThrottle,
    SmartSyncThrottle,
)


@pytest.fixture(autouse=True)
def memory_backend():
    """Every test starts on an empty memory backend."""
    with override_settings(
        RATELIMIT_BACKEND="memory",
        RATELIMIT_ALGORITHM="sliding_window",
        RATELIMIT_ENABLE=True,
        RATELIMIT_FAIL_OPEN=False,
    ):
        clear_backend_cache()
        yield
    clear_backend_cache()


def sync_controller(*throttles):
    class SyncItems(Controller[MsgspecSerializer]):
        throttling = throttles

        def get(self) -> str:
            return "ok"

    return SyncItems.as_view()


def async_controller(*throttles):
    class AsyncItems(Controller[MsgspecSerializer]):
        throttling = throttles

        async def get(self) -> str:
            return "ok"

    return AsyncItems.as_view()


def call(view, n, ip="203.0.113.1"):
    factory = RequestFactory()
    return [view(factory.get("/items/", REMOTE_ADDR=ip)) for _ in range(n)]


def acall(view, n, ip="203.0.113.1"):
    factory = AsyncRequestFactory()

    async def run():
        return [await view(factory.get("/items/", REMOTE_ADDR=ip)) for _ in range(n)]

    return asyncio.run(run())


def codes(responses):
    return [r.status_code for r in responses]


@dataclasses.dataclass(frozen=True, kw_only=True)
class NoKey(BaseThrottleCacheKey):
    """A cache key that opts the request out of throttling."""

    runs_before_auth: bool = True
    name: str = "NoKey"

    def __call__(self, endpoint, controller):
        return None


# -- counting -----------------------------------------------------------------


def test_sync_window_limits_and_sets_headers():
    view = sync_controller(SmartSyncThrottle(3, Rate.minute))
    responses = call(view, 5)
    assert codes(responses) == [200, 200, 200, 429, 429]

    denied = responses[3]
    assert denied["X-RateLimit-Limit"] == "3"
    assert denied["X-RateLimit-Remaining"] == "0"
    assert 0 <= int(denied["Retry-After"]) <= 60
    assert denied["Retry-After"] == denied["X-RateLimit-Reset"]
    body = json.loads(denied.content)
    assert body["detail"][0]["type"] == "ratelimit"


def test_async_window_limits():
    view = async_controller(SmartAsyncThrottle(2, Rate.minute))
    responses = acall(view, 4)
    assert codes(responses) == [200, 200, 429, 429]
    assert responses[2]["X-RateLimit-Limit"] == "2"


def test_clients_are_counted_separately():
    view = sync_controller(SmartSyncThrottle(1, Rate.minute))
    assert codes(call(view, 2, ip="203.0.113.1")) == [200, 429]
    assert codes(call(view, 1, ip="203.0.113.2")) == [200]


def test_cost_counts_each_call_more_than_once():
    view = sync_controller(SmartSyncThrottle(4, Rate.minute, cost=2))
    assert codes(call(view, 3)) == [200, 200, 429]


def test_token_bucket_allows_a_burst():
    throttle = SmartSyncThrottle(
        1, Rate.minute, algorithm="token_bucket", algorithm_config={"bucket_size": 4}
    )
    responses = call(sync_controller(throttle), 5)
    assert codes(responses) == [200, 200, 200, 200, 429]
    assert int(responses[4]["Retry-After"]) >= 1


def test_async_token_bucket_allows_a_burst():
    throttle = SmartAsyncThrottle(
        1, Rate.minute, algorithm="token_bucket", algorithm_config={"bucket_size": 3}
    )
    assert codes(acall(async_controller(throttle), 4)) == [200, 200, 200, 429]


@pytest.mark.django_db
def test_leaky_bucket_denies_when_full():
    # The database backend has a native leaky bucket.
    throttle = SmartSyncThrottle(
        2, Rate.minute, algorithm="leaky_bucket", backend="database"
    )
    assert codes(call(sync_controller(throttle), 3)) == [200, 200, 429]


def test_throttles_on_one_endpoint_keep_separate_counters():
    # Same limit and window, different algorithm: they must not share a key.
    window = SmartSyncThrottle(2, Rate.minute)
    bucket = SmartSyncThrottle(2, Rate.minute, algorithm="token_bucket")
    assert codes(call(sync_controller(window, bucket), 3)) == [200, 200, 429]


def test_endpoint_level_throttle_overrides_controller():
    class Items(Controller[MsgspecSerializer]):
        throttling = (SmartSyncThrottle(100, Rate.minute),)

        @modify(throttling=[SmartSyncThrottle(1, Rate.minute)])
        def get(self) -> str:
            return "ok"

    assert codes(call(Items.as_view(), 2)) == [200, 429]


def test_cache_key_returning_none_skips_the_check():
    view = sync_controller(SmartSyncThrottle(1, Rate.minute, cache_key=NoKey()))
    assert codes(call(view, 3)) == [200, 200, 200]


@override_settings(RATELIMIT_ENABLE=False)
def test_ratelimit_enable_false_turns_it_off():
    view = sync_controller(SmartSyncThrottle(1, Rate.minute))
    assert codes(call(view, 3)) == [200, 200, 200]
    async_view = async_controller(SmartAsyncThrottle(1, Rate.minute))
    assert codes(acall(async_view, 3)) == [200, 200, 200]


def test_explicit_backend_instance_is_used():
    backend = MemoryBackend()
    view = sync_controller(SmartSyncThrottle(1, Rate.minute, backend=backend))
    with patch.object(backend, "hit", wraps=backend.hit) as hit:
        assert codes(call(view, 2)) == [200, 429]
    assert hit.call_count == 2
    assert hit.call_args.args[0].startswith("dmr:sliding_window:RemoteAddr::")


# -- backend failures ---------------------------------------------------------


def _broken_hit(*args, **kwargs):
    raise ConnectionError("backend down")


@pytest.mark.parametrize("fail_open, expected", [(True, 200), (False, 429)])
def test_backend_error_follows_fail_open(fail_open, expected):
    backend = MemoryBackend()
    backend.fail_open = fail_open
    view = sync_controller(SmartSyncThrottle(5, Rate.minute, backend=backend))
    with patch.object(backend, "hit", _broken_hit):
        assert codes(call(view, 1)) == [expected]


@pytest.mark.parametrize("fail_open, expected", [(True, 200), (False, 429)])
def test_async_backend_error_follows_fail_open(fail_open, expected):
    backend = MemoryBackend()
    backend.fail_open = fail_open

    async def broken_ahit(*args, **kwargs):
        raise ConnectionError("backend down")

    view = async_controller(SmartAsyncThrottle(5, Rate.minute, backend=backend))
    with patch.object(backend, "ahit", broken_ahit):
        assert codes(acall(view, 1)) == [expected]


def test_misconfigured_backend_raises_instead_of_allowing():
    view = sync_controller(SmartSyncThrottle(5, Rate.minute, backend="no.such.Backend"))
    with override_settings(RATELIMIT_FAIL_OPEN=True):
        with pytest.raises(ImproperlyConfigured):
            call(view, 1)


# -- configuration ------------------------------------------------------------


@pytest.mark.parametrize(
    "kwargs",
    [
        {"algorithm": "gcra"},
        {"cost": 0},
        {"cost": True},
    ],
)
def test_bad_arguments_are_refused(kwargs):
    with pytest.raises(ValueError):
        SmartSyncThrottle(5, Rate.minute, **kwargs)


def test_zero_limit_is_refused():
    with pytest.raises(ValueError):
        SmartAsyncThrottle(0, Rate.minute)


def test_window_algorithm_must_match_the_setting():
    with pytest.raises(ImproperlyConfigured, match="RATELIMIT_ALGORITHM"):
        sync_controller(SmartSyncThrottle(5, Rate.minute, algorithm="fixed_window"))
    # The configured one is fine.
    sync_controller(SmartSyncThrottle(5, Rate.minute, algorithm="sliding_window"))


def test_replace_keeps_the_class_and_other_arguments():
    throttle = SmartSyncThrottle(
        5, Rate.minute, algorithm="token_bucket", algorithm_config={"bucket_size": 9}
    )
    copy = throttle.replace(max_requests=7)
    assert type(copy) is SmartSyncThrottle
    assert copy.max_requests == 7
    assert copy.duration_in_seconds == 60
    assert copy.algorithm == "token_bucket"
    assert copy.algorithm_config == {"bucket_size": 9}
    with pytest.raises(TypeError):
        throttle.replace(bucket=3)


def test_report_usage_does_not_count():
    throttle = SmartSyncThrottle(5, Rate.minute)

    seen = {}

    class Items(Controller[MsgspecSerializer]):
        throttling = (throttle,)

        def get(self) -> str:
            endpoint = self.api_endpoints["GET"]
            seen.update(throttle.report_usage(endpoint, self))
            return "ok"

    call(Items.as_view(), 2)
    # Two requests counted; reading the usage twice did not count.
    assert seen["X-RateLimit-Remaining"] == "3"


def test_429_is_in_the_openapi_responses():
    class Items(Controller[MsgspecSerializer]):
        throttling = (SmartSyncThrottle(5, Rate.minute),)

        def get(self) -> str:
            return "ok"

    responses = Items.api_endpoints["GET"].metadata.responses
    assert 429 in {int(code) for code in responses}


def test_allowed_requests_skip_the_reset_lookup():
    # The reset time is only needed for a 429's headers.
    backend = MemoryBackend()
    view = sync_controller(SmartSyncThrottle(2, Rate.minute, backend=backend))
    with patch.object(
        backend, "get_reset_time", wraps=backend.get_reset_time
    ) as reset_time:
        assert codes(call(view, 2)) == [200, 200]
        assert reset_time.call_count == 0
        assert codes(call(view, 1)) == [429]
        assert reset_time.call_count == 1


def test_ietf_headers_list_every_throttle_on_a_429():
    headers = [RateLimitIETFDraft(), RetryAfter()]
    view = sync_controller(
        SmartSyncThrottle(1, Rate.minute, response_headers=headers),
        SmartSyncThrottle(50, Rate.hour, response_headers=headers),
    )
    denied = call(view, 2)[1]
    assert denied.status_code == 429
    assert "q=1;w=60" in denied["RateLimit-Policy"]
    assert "q=50;w=3600" in denied["RateLimit-Policy"]


@pytest.mark.skipif(sys.version_info < (3, 13), reason="copy.replace is 3.13+")
def test_copy_replace():
    throttle = SmartAsyncThrottle(5, Rate.minute, cost=2)
    changed = copy.replace(throttle, max_requests=9)
    assert type(changed) is SmartAsyncThrottle
    assert (changed.max_requests, changed.cost) == (9, 2)
