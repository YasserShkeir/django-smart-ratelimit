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
from dmr.test.throttling import assert_throttling  # noqa: E402
from dmr.throttling import Rate  # noqa: E402
from dmr.throttling.cache_keys import BaseThrottleCacheKey  # noqa: E402
from dmr.throttling.headers import RateLimitIETFDraft, RetryAfter  # noqa: E402

from django_smart_ratelimit.backends import clear_backend_cache  # noqa: E402
from django_smart_ratelimit.backends.memory import MemoryBackend  # noqa: E402
from django_smart_ratelimit.integrations import dmr as smart_dmr  # noqa: E402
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
    assert hit.call_args.args[0].startswith("dmr:window:")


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
    view = async_controller(SmartAsyncThrottle(5, Rate.minute, backend=backend))
    # The memory backend has no native ahit, so the async throttle calls hit()
    # in a worker thread.
    with patch.object(backend, "hit", _broken_hit):
        assert codes(acall(view, 1)) == [expected]


class NativeAsyncMemory(MemoryBackend):
    """A backend with its own ahit, like the async Redis backend."""

    async def ahit(self, key, period, limit, cost=1):
        return self.hit(key, period, limit, cost)


def test_async_native_ahit_is_awaited_without_a_thread():
    hops = []
    real = smart_dmr.sync_to_async

    def counting(func, *args, **kwargs):
        hops.append(func.__name__)
        return real(func, *args, **kwargs)

    view = async_controller(
        SmartAsyncThrottle(1, Rate.minute, backend=NativeAsyncMemory())
    )
    with patch.object(smart_dmr, "sync_to_async", counting):
        assert codes(acall(view, 2)) == [200, 429]
    # No thread for the count; one, on the 429 only, for the reset time.
    assert hops == ["_window_reset"]


def test_unknown_backend_fails_when_the_controller_is_built():
    with pytest.raises(ImproperlyConfigured, match="unknown backend"):
        sync_controller(SmartSyncThrottle(5, Rate.minute, backend="no.such.Backend"))


@pytest.mark.parametrize("fail_open, expected", [(True, 200), (False, 429)])
def test_redis_down_at_startup_follows_fail_open(fail_open, expected):
    # RedisBackend reports a failed first connection as ImproperlyConfigured;
    # at request time that is a backend failure like any other, not a 500.
    pytest.importorskip("redis")
    with override_settings(
        RATELIMIT_BACKEND="redis",
        RATELIMIT_REDIS={"host": "127.0.0.1", "port": 1},
        RATELIMIT_FAIL_OPEN=fail_open,
    ):
        clear_backend_cache()
        view = sync_controller(SmartSyncThrottle(5, Rate.minute))
        assert codes(call(view, 1)) == [expected]


# -- configuration ------------------------------------------------------------


@pytest.mark.parametrize(
    "kwargs",
    [
        {"algorithm": "no_such"},
        # The window belongs to the backend (RATELIMIT_ALGORITHM).
        {"algorithm": "sliding_window"},
        {"algorithm": "fixed_window"},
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


@pytest.mark.parametrize(
    "algorithm, backend",
    [
        ("token_bucket", "memcached"),
        ("leaky_bucket", "memcached"),
        ("leaky_bucket", "multi"),
        ("leaky_bucket", "mongodb"),
    ],
)
def test_bucket_on_a_backend_that_cannot_run_it_is_refused(algorithm, backend):
    with pytest.raises(ImproperlyConfigured, match="cannot run it"):
        sync_controller(
            SmartSyncThrottle(5, Rate.minute, algorithm=algorithm, backend=backend)
        )


@pytest.mark.parametrize(
    "algorithm, backend",
    [
        ("token_bucket", "memory"),
        ("token_bucket", "database"),
        ("token_bucket", "redis"),
        # It had no token bucket, so it was refused (4.14).
        ("token_bucket", "mongodb"),
        ("token_bucket", "async_redis"),
        ("gcra", "redis"),
        ("gcra", "database"),
        ("leaky_bucket", "database"),
        ("leaky_bucket", "redis"),
        ("leaky_bucket", "memory"),
    ],
)
def test_bucket_on_a_backend_that_runs_it_is_accepted(algorithm, backend):
    # Only the class is checked: nothing connects.
    sync_controller(
        SmartSyncThrottle(5, Rate.minute, algorithm=algorithm, backend=backend)
    )


_CHILD = {
    "memory": "django_smart_ratelimit.backends.memory.MemoryBackend",
    "redis": "django_smart_ratelimit.backends.redis_backend.RedisBackend",
    "mongodb": "django_smart_ratelimit.backends.mongodb.MongoDBBackend",
    "async_redis": "django_smart_ratelimit.backends.redis_backend.AsyncRedisBackend",
    # The multi backend accepts the aliases too.
    "memcached": "memcached",
    "unknown": "no.such.Backend",
}


@pytest.mark.parametrize(
    "children, accepted",
    [
        (["redis"], True),
        (["mongodb"], True),
        (["memcached", "memory"], True),  # the first child has no bucket
        (["memory", "memcached"], True),
        (["unknown", "redis"], True),
        (["memcached"], False),
        (["memcached", "async_redis"], True),
        (["memcached", "unknown"], False),
    ],
)
# None: the multi backend is the default once RATELIMIT_MULTI_BACKENDS is set.
@pytest.mark.parametrize("backend", ["multi", None])
def test_token_bucket_on_the_multi_backend_needs_a_child_that_runs_it(
    children, accepted, backend
):
    """The multi backend runs token_bucket on a child: one must have it.

    Its token_bucket_check made every multi backend look able to run it, so
    one whose children have no bucket would have failed every request.
    """
    configs = [{"name": c, "type": _CHILD[c]} for c in children]
    with override_settings(RATELIMIT_MULTI_BACKENDS=configs):
        throttle = SmartSyncThrottle(
            5, Rate.minute, algorithm="token_bucket", backend=backend
        )
        if accepted:
            sync_controller(throttle)
        else:
            with pytest.raises(ImproperlyConfigured, match="none of its backends"):
                sync_controller(throttle)


@pytest.mark.parametrize("children, accepted", [(["memory"], True), ([], False)])
def test_token_bucket_on_a_multi_backend_from_backend_config(children, accepted):
    """RATELIMIT_BACKEND naming the class reads RATELIMIT_BACKEND_CONFIG's list."""
    multi = "django_smart_ratelimit.backends.multi.MultiBackend"
    configs = [{"name": c, "type": _CHILD[c]} for c in children]
    with override_settings(
        RATELIMIT_BACKEND=multi,
        RATELIMIT_BACKEND_CONFIG={"backends": configs},
        RATELIMIT_MULTI_BACKENDS=[],
    ):
        throttle = SmartSyncThrottle(5, Rate.minute, algorithm="token_bucket")
        if accepted:
            sync_controller(throttle)
        else:
            with pytest.raises(ImproperlyConfigured, match="none of its backends"):
                sync_controller(throttle)


def test_token_bucket_on_a_multi_backend_instance_checks_its_children():
    from django_smart_ratelimit.backends.factory import BackendFactory
    from django_smart_ratelimit.backends.multi import MultiBackend
    from tests.utils import MockBackend

    def multi(*children):
        with patch.object(BackendFactory, "create_backend", side_effect=children):
            return MultiBackend(
                backends=[{"name": str(i), "type": "x"} for i in range(len(children))],
                health_check_interval=0,
            )

    with_bucket = multi(MockBackend(), MemoryBackend())
    without = multi(MockBackend())
    sync_controller(
        SmartSyncThrottle(5, Rate.minute, algorithm="token_bucket", backend=with_bucket)
    )
    with pytest.raises(ImproperlyConfigured, match="none of its backends"):
        sync_controller(
            SmartSyncThrottle(5, Rate.minute, algorithm="token_bucket", backend=without)
        )


class _BucketRefusedBackend(MemoryBackend):
    """Has a token bucket, but the server refuses it (MongoDB before 4.2)."""

    def token_bucket_check(self, *args, **kwargs):
        raise NotImplementedError("the server refused the update")

    # No get()/set(): the algorithm has no generic bucket to fall back to.
    get = smart_dmr.BaseBackend.get
    set = smart_dmr.BaseBackend.set


@pytest.mark.parametrize("fail_open", [True, False])
def test_bucket_refused_at_run_time_counts_in_windows(fail_open):
    """A bucket the backend refuses at run time is counted in windows.

    As @rate_limit does. It went to the backend-error path: every request
    allowed with fail-open, every request denied without.
    """
    with override_settings(RATELIMIT_FAIL_OPEN=fail_open):
        throttle_args = dict(
            algorithm="token_bucket",
            algorithm_config={"bucket_size": 5},
            backend=_BucketRefusedBackend(),
        )
        view = sync_controller(SmartSyncThrottle(2, Rate.minute, **throttle_args))
        assert codes(call(view, 3)) == [200, 200, 429]
        aview = async_controller(SmartAsyncThrottle(2, Rate.minute, **throttle_args))
        assert codes(acall(aview, 3, ip="203.0.113.2")) == [200, 200, 429]


def test_replace_resizes_the_bucket_with_the_limit():
    throttle = SmartSyncThrottle(
        5,
        Rate.minute,
        algorithm="token_bucket",
        algorithm_config={"bucket_size": 20, "allow_partial": True},
    )
    assert throttle.replace(max_requests=2).algorithm_config == {"allow_partial": True}
    # An explicit config, or a change that is not the limit, keeps it.
    assert throttle.replace(
        max_requests=2, algorithm_config={"bucket_size": 3}
    ).algorithm_config == {"bucket_size": 3}
    assert throttle.replace(cost=2).algorithm_config["bucket_size"] == 20


def test_dmr_assert_throttling_helper_works():
    class Items(Controller[MsgspecSerializer]):
        throttling = (
            SmartSyncThrottle(
                100,
                Rate.minute,
                algorithm="token_bucket",
                algorithm_config={"bucket_size": 20},
            ),
        )

        def get(self) -> str:
            return "ok"

    factory = RequestFactory()
    response, _ = assert_throttling(
        Items, lambda: factory.get("/items/", REMOTE_ADDR="203.0.113.9")
    )
    assert response.status_code == 429


def test_replace_keeps_the_class_and_other_arguments():
    throttle = SmartSyncThrottle(
        5, Rate.minute, algorithm="token_bucket", algorithm_config={"bucket_size": 9}
    )
    copy = throttle.replace(cost=3)
    assert type(copy) is SmartSyncThrottle
    assert (copy.max_requests, copy.duration_in_seconds, copy.cost) == (5, 60, 3)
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


def test_a_bucket_the_backend_refuses_counts_and_reports_in_windows():
    """A MongoDB server before 4.2 refuses the bucket at run time.

    The throttle counts in windows then, and its usage report shows the
    window count instead of a full bucket.
    """
    from django_smart_ratelimit.backends.base import BaseBackend

    class RefusesBucket(MemoryBackend):
        get = BaseBackend.get
        set = BaseBackend.set

        def token_bucket_check(self, *args, **kwargs):
            raise NotImplementedError("needs MongoDB 4.2+")

        def token_bucket_info(self, *args, **kwargs):
            raise NotImplementedError("needs MongoDB 4.2+")

    throttle = SmartSyncThrottle(
        5, Rate.minute, algorithm="token_bucket", backend=RefusesBucket()
    )
    seen = {}

    class Items(Controller[MsgspecSerializer]):
        throttling = (throttle,)

        def get(self) -> str:
            seen.update(throttle.report_usage(self.api_endpoints["GET"], self))
            return "ok"

    assert codes(call(Items.as_view(), 2, ip="203.0.113.61")) == [200, 200]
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


def test_throttles_differing_in_cost_or_config_keep_separate_counters():
    view = sync_controller(
        SmartSyncThrottle(4, Rate.minute), SmartSyncThrottle(4, Rate.minute, cost=2)
    )
    assert codes(call(view, 4)) == [200, 200, 429, 429]

    small = SmartSyncThrottle(
        1, Rate.minute, algorithm="token_bucket", algorithm_config={"bucket_size": 2}
    )
    large = SmartSyncThrottle(
        1, Rate.minute, algorithm="token_bucket", algorithm_config={"bucket_size": 5}
    )
    assert codes(call(sync_controller(small, large), 3, ip="203.0.113.7")) == [
        200,
        200,
        429,
    ]


def test_bucket_retry_after_is_not_cut_to_the_window():
    # One token every 200 s: the wait is longer than the 60 s window.
    throttle = SmartSyncThrottle(
        1,
        Rate.minute,
        algorithm="token_bucket",
        algorithm_config={"bucket_size": 1, "refill_rate": 0.005},
    )
    denied = call(sync_controller(throttle), 2)[1]
    assert denied.status_code == 429
    assert 190 <= int(denied["Retry-After"]) <= 200


def test_remaining_never_exceeds_the_limit():
    throttle = SmartSyncThrottle(
        10, Rate.minute, algorithm="token_bucket", algorithm_config={"bucket_size": 20}
    )
    seen = {}

    class Items(Controller[MsgspecSerializer]):
        throttling = (throttle,)

        def get(self) -> str:
            seen.update(throttle.report_usage(self.api_endpoints["GET"], self))
            return "ok"

    call(Items.as_view(), 1)
    assert seen["X-RateLimit-Limit"] == "10"
    assert seen["X-RateLimit-Remaining"] == "10"


def test_async_throttle_builds_the_backend_off_the_event_loop():
    built_on_loop = []
    real_get_backend = smart_dmr.get_backend

    def spy(name=None):
        try:
            asyncio.get_running_loop()
            built_on_loop.append(True)
        except RuntimeError:
            built_on_loop.append(False)
        return real_get_backend(name)

    clear_backend_cache()
    view = async_controller(SmartAsyncThrottle(5, Rate.minute))
    with patch.object(smart_dmr, "get_backend", spy):
        assert codes(acall(view, 3)) == [200, 200, 200]
    # Built once, in a worker thread; later requests use the cached backend.
    assert built_on_loop == [False]


def test_async_window_check_is_one_thread_hop():
    hops = []
    real = smart_dmr.sync_to_async

    def counting(func, *args, **kwargs):
        hops.append(getattr(func, "__name__", repr(func)))
        return real(func, *args, **kwargs)

    view = async_controller(SmartAsyncThrottle(1, Rate.minute))
    acall(view, 1)  # builds the backend
    hops.clear()
    with patch.object(smart_dmr, "sync_to_async", counting):
        assert codes(acall(view, 1)) == [429]
    assert hops == ["_window_check"]


class RecordingLock:
    """Stands in for dmr's per-endpoint lock and counts how often it is taken."""

    def __init__(self):
        self.taken = 0

    def __enter__(self):
        self.taken += 1

    def __exit__(self, *exc_info):
        return False


@pytest.mark.parametrize(
    "backend_cls, algorithm, locked",
    [
        (MemoryBackend, "leaky_bucket", True),  # runs on get()/set()
        (MemoryBackend, "token_bucket", False),  # native, atomic in the backend
        (MemoryBackend, None, False),  # window: hit() is atomic
    ],
)
def test_dmr_lock_is_taken_only_for_a_non_atomic_bucket(backend_cls, algorithm, locked):
    class Items(Controller[MsgspecSerializer]):
        throttling = (
            SmartSyncThrottle(
                2, Rate.minute, algorithm=algorithm, backend=backend_cls()
            ),
        )

        def get(self) -> str:
            return "ok"

    lock = RecordingLock()
    Items.api_endpoints["GET"]._sync_lock = lock
    assert codes(call(Items.as_view(), 3)) == [200, 200, 429]
    assert lock.taken == (3 if locked else 0)


def test_async_dmr_lock_is_taken_for_a_non_atomic_bucket():
    throttle = SmartAsyncThrottle(
        2, Rate.minute, algorithm="leaky_bucket", backend=MemoryBackend()
    )
    view = async_controller(throttle)
    with patch.object(throttle, "_bucket_guard", wraps=throttle._bucket_guard) as guard:
        assert codes(acall(view, 3)) == [200, 200, 429]
    assert guard.call_count == 3
