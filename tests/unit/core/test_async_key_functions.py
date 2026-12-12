"""Key functions defined with ``async def``.

``generate_key`` called the key function and used what came back, a coroutine,
whose repr differs per request: every request got a fresh counter (nothing was
ever limited) and Python warned that the coroutine was never awaited. Async
code paths now await the key on the event loop; synchronous ones raise
``KeyGenerationError``.
"""

import asyncio
import functools
import gc
import threading
import warnings

import pytest

from django.core.exceptions import ImproperlyConfigured
from django.http import HttpResponse
from django.test import RequestFactory, override_settings

from django_smart_ratelimit import aratelimit, rate_limit
from django_smart_ratelimit.backends import clear_backend_cache
from django_smart_ratelimit.concurrency import concurrency_limit
from django_smart_ratelimit.exceptions import KeyGenerationError
from django_smart_ratelimit.key_functions import generate_key
from django_smart_ratelimit.middleware import RateLimitMiddleware
from django_smart_ratelimit.quota import quota

MEMORY = "django_smart_ratelimit.backends.memory.MemoryBackend"

# Threads the async key functions below ran in.
key_threads = []


async def client_key(request, *args, **kwargs):
    """Key on the X-Client header, after yielding to the event loop."""
    key_threads.append(threading.get_ident())
    await asyncio.sleep(0)
    return "client:" + request.META.get("HTTP_X_CLIENT", "anon")


def _request(client="a"):
    request = RequestFactory().get("/")
    request.META["HTTP_X_CLIENT"] = client
    return request


@pytest.fixture(autouse=True)
def _memory_backend():
    key_threads.clear()
    with override_settings(RATELIMIT_BACKEND=MEMORY):
        clear_backend_cache()
        yield
        clear_backend_cache()


@pytest.fixture
def unawaited_warnings():
    """Collect the warnings raised during the test (never-awaited coroutines)."""
    with warnings.catch_warnings(record=True) as caught:
        warnings.simplefilter("always")
        yield caught
        gc.collect()


def _runtime_warnings(caught):
    return [str(w.message) for w in caught if issubclass(w.category, RuntimeWarning)]


@pytest.mark.parametrize(
    "decorate",
    [
        functools.partial(rate_limit, key=client_key, rate="2/m"),
        functools.partial(aratelimit, key=client_key, rate="2/m"),
    ],
    ids=["rate_limit", "aratelimit"],
)
async def test_async_key_limits_concurrent_requests(decorate, unawaited_warnings):
    @decorate()
    async def view(_request):
        return HttpResponse("ok")

    responses = await asyncio.gather(*(view(_request()) for _ in range(6)))

    assert sorted(r.status_code for r in responses) == [200, 200] + [429] * 4
    # Another client has its own counter.
    assert (await view(_request("b"))).status_code == 200
    # The key ran on the event loop's thread, never in a worker thread.
    assert set(key_threads) == {threading.get_ident()}
    assert _runtime_warnings(unawaited_warnings) == []


async def test_async_key_needs_no_worker_thread():
    """A string rate with an async key resolves on the event loop, no thread hop."""
    from unittest import mock

    from asgiref.sync import sync_to_async as real_sync_to_async

    from django_smart_ratelimit import decorator as decorator_module

    @rate_limit(key=client_key, rate="5/m")
    async def view(_request):
        return HttpResponse("ok")

    spy = mock.Mock(side_effect=real_sync_to_async)
    with mock.patch.object(decorator_module, "sync_to_async", spy):
        assert (await view(_request())).status_code == 200
    assert not spy.called


async def test_async_key_returning_nothing_is_an_empty_key():
    async def no_key(request, *args, **kwargs):
        return None

    @rate_limit(key=no_key, rate="5/m")
    async def view(_request):
        return HttpResponse("ok")

    with pytest.raises(KeyGenerationError, match="returned empty key"):
        await view(_request())


async def test_async_key_on_async_concurrency_limit():
    release = asyncio.Event()

    @concurrency_limit(key=client_key, max_concurrent=1)
    async def view(_request):
        await release.wait()
        return HttpResponse("ok")

    first = asyncio.ensure_future(view(_request()))
    await asyncio.sleep(0.05)  # the first request now holds the slot
    try:
        second = await asyncio.wait_for(view(_request()), timeout=2)
    finally:
        release.set()
    assert (await first).status_code == 200
    assert second.status_code == 429


@pytest.mark.django_db(transaction=True)
async def test_async_key_on_async_quota():
    @quota(key=client_key, limit=2, period="day")
    async def view(_request):
        return HttpResponse("ok")

    codes = [(await view(_request("quota"))).status_code for _ in range(3)]
    assert codes == [200, 200, 429]


async def _ok(_request):
    return HttpResponse("ok")


_ASYNC_KEY_MIDDLEWARE = {
    "DEFAULT_RATE": "2/m",
    "KEY_FUNCTION": f"{__name__}.client_key",
}


@override_settings(RATELIMIT_MIDDLEWARE=_ASYNC_KEY_MIDDLEWARE)
async def test_async_key_function_on_async_middleware():
    middleware = RateLimitMiddleware(_ok)
    assert middleware.async_mode

    codes = [(await middleware(_request("mw"))).status_code for _ in range(3)]
    assert codes == [200, 200, 429]
    assert set(key_threads) == {threading.get_ident()}


# ---------------------------------------------------------------------------
# Synchronous code paths cannot await: a clear error, and no warning.
# ---------------------------------------------------------------------------


def test_async_key_on_sync_view_is_refused_when_decorated(unawaited_warnings):
    """At startup, not as an error on every request: it never limited anything."""
    with pytest.raises(ImproperlyConfigured, match="client_key is defined with"):

        @rate_limit(key=client_key, rate="2/m")
        def view(_request):
            return HttpResponse("ok")

    gc.collect()
    assert _runtime_warnings(unawaited_warnings) == []


@pytest.mark.parametrize("decorator", ["concurrency_limit", "quota"])
def test_async_key_on_sync_concurrency_limit_and_quota_is_refused(decorator):
    decorate = (
        concurrency_limit(key=client_key, max_concurrent=1)
        if decorator == "concurrency_limit"
        else quota(key=client_key, limit=2)
    )

    with pytest.raises(ImproperlyConfigured, match=f"@{decorator}"):

        @decorate
        def view(_request):
            return HttpResponse("ok")


@override_settings(RATELIMIT_MIDDLEWARE=_ASYNC_KEY_MIDDLEWARE)
def test_async_key_function_on_sync_middleware_is_refused_when_loaded(
    unawaited_warnings,
):
    with pytest.raises(ImproperlyConfigured, match="KEY_FUNCTION"):
        RateLimitMiddleware(lambda request: HttpResponse("ok"))
    gc.collect()
    assert _runtime_warnings(unawaited_warnings) == []


def test_async_key_func_on_drf_throttle_raises():
    pytest.importorskip("rest_framework")
    from django_smart_ratelimit.integrations.drf import SmartRateLimitThrottle

    class Throttle(SmartRateLimitThrottle):
        rate = "2/m"
        key_func = client_key

    with pytest.raises(KeyGenerationError):
        Throttle().allow_request(_request(), view=None)


def test_generate_key_rejects_an_awaitable_from_a_sync_callable():
    """A plain callable that returns a coroutine is caught too."""
    with pytest.raises(KeyGenerationError):
        generate_key(lambda request: client_key(request), _request())


class _AsyncCallable:
    async def __call__(self, request, *args, **kwargs):
        return "k"


@pytest.mark.parametrize(
    "key, expected",
    [
        (client_key, True),
        (functools.partial(client_key), True),
        (_AsyncCallable(), True),
        (lambda request: "k", False),
        ("ip", False),
        (None, False),
    ],
    ids=["async-def", "partial", "async-call", "sync", "string", "none"],
)
def test_is_async_key(key, expected):
    from django_smart_ratelimit.key_functions import _is_async_key

    assert _is_async_key(key) is expected
