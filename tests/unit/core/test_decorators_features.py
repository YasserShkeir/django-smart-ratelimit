from unittest.mock import Mock

import pytest

from django.core.exceptions import ImproperlyConfigured
from django.http import HttpResponse
from django.test import AsyncRequestFactory, RequestFactory, override_settings

from django_smart_ratelimit.backends import clear_backend_cache
from django_smart_ratelimit.decorator import aratelimit, ratelimit_batch
from tests.utils import lazy_db_user


@pytest.fixture(autouse=True)
def cleanup():
    clear_backend_cache()
    yield
    clear_backend_cache()


@override_settings(
    RATELIMIT_BACKEND="django_smart_ratelimit.backends.memory.MemoryBackend"
)
def test_ratelimit_batch():
    rf = RequestFactory()
    request = rf.get("/", REMOTE_ADDR="127.0.0.1")
    # Mock user for user key
    request.user = Mock()
    request.user.is_authenticated = True
    request.user.pk = 123

    @ratelimit_batch(
        [
            {"rate": "2/m", "key": "ip"},
            {"rate": "5/m", "key": lambda r, *a: f"user:123:{len(a)}"},
        ]
    )
    def my_view(request):
        return HttpResponse("OK")

    # 1. OK
    resp = my_view(request)
    assert resp.status_code == 200

    # 2. OK
    resp = my_view(request)
    assert resp.status_code == 200

    # 3. Blocked by 2/m (IP)
    resp = my_view(request)
    assert resp.status_code == 429


@pytest.mark.asyncio
@override_settings(
    RATELIMIT_BACKEND="django_smart_ratelimit.backends.memory.MemoryBackend"
)
async def test_aratelimit_memory_backend():
    """Test async decorator with default memory backend (via wrapper)."""
    rf = AsyncRequestFactory()
    request = rf.get("/", REMOTE_ADDR="127.0.0.1")

    @aratelimit(rate="1/m", key="ip", block=True)
    async def my_view(request):
        return HttpResponse("OK")

    # First request
    resp = await my_view(request)
    assert resp.status_code == 200

    # Second request
    resp = await my_view(request)
    assert resp.status_code == 429


@pytest.mark.asyncio
async def test_aratelimit_config():
    """Test async decorator configuration."""
    rf = AsyncRequestFactory()
    request = rf.post("/", REMOTE_ADDR="127.0.0.1")

    # Only applies to GET
    @aratelimit(rate="1/m", key="ip", method="GET")
    async def my_view(request):
        return HttpResponse("OK")

    # POST should be ignored (allowed)
    resp = await my_view(request)
    assert resp.status_code == 200

    # Second POST (still allowed)
    resp = await my_view(request)
    assert resp.status_code == 200


@override_settings(
    RATELIMIT_BACKEND="django_smart_ratelimit.backends.memory.MemoryBackend"
)
async def test_aratelimit_user_key_is_limited():
    """A user key resolves off the event loop and is enforced.

    It used to raise SynchronousOnlyOperation on the loop for any request
    whose user (or session) loads from the database, and aratelimit then
    served the request with no limit at all.
    """

    @aratelimit(key="user", rate="2/m")
    async def my_view(request):
        return HttpResponse("OK")

    codes = []
    for _ in range(3):
        request = AsyncRequestFactory().get("/")
        request.user = lazy_db_user()
        codes.append((await my_view(request)).status_code)
    assert codes == [200, 200, 429]


@override_settings(
    RATELIMIT_BACKEND="django_smart_ratelimit.backends.memory.MemoryBackend"
)
async def test_aratelimit_raises_when_key_or_rate_cannot_be_resolved():
    """A key or rate that cannot be resolved raises.

    aratelimit used to log it and serve the request with no limit.
    """

    def broken_key(request, *args, **kwargs):
        raise RuntimeError("no key")

    @aratelimit(key=broken_key, rate="2/m")
    async def keyed(request):
        return HttpResponse("OK")

    @aratelimit(key="ip", rate="2/minutes")
    async def bad_rate(request):
        return HttpResponse("OK")

    with pytest.raises(RuntimeError):
        await keyed(AsyncRequestFactory().get("/"))
    with pytest.raises(ImproperlyConfigured):
        await bad_rate(AsyncRequestFactory().get("/"))


@override_settings(
    RATELIMIT_BACKEND="django_smart_ratelimit.backends.memory.MemoryBackend"
)
async def test_aratelimit_empty_key_still_shares_one_counter():
    """An empty key is limited on one shared counter, as before 4.13.1."""

    @aratelimit(key=lambda request, *args, **kwargs: "", rate="2/m")
    async def view(request):
        return HttpResponse("OK")

    statuses = [
        (await view(AsyncRequestFactory().get("/"))).status_code for _ in range(3)
    ]
    assert statuses == [200, 200, 429]


@override_settings(
    RATELIMIT_BACKEND="django_smart_ratelimit.backends.memory.MemoryBackend",
    RATELIMIT_ENABLE=False,
)
async def test_aratelimit_honours_ratelimit_enable():
    """RATELIMIT_ENABLE=False turns aratelimit off, as it does @rate_limit."""

    @aratelimit(key="ip", rate="1/m")
    async def my_view(request):
        return HttpResponse("OK")

    codes = [
        (await my_view(AsyncRequestFactory().get("/"))).status_code for _ in range(3)
    ]
    assert codes == [200, 200, 200]


@override_settings(
    RATELIMIT_BACKEND="redis",
    RATELIMIT_REDIS={"host": "127.0.0.1", "port": 1, "socket_connect_timeout": 1},
    RATELIMIT_FAIL_OPEN=True,
)
async def test_aratelimit_fails_open_on_redis_outage_when_configured():
    """With RATELIMIT_FAIL_OPEN, a Redis outage lets aratelimit's requests through.

    The async Redis backend ignored the setting and always failed closed, so
    every request got a 429 while Redis was down.
    """
    pytest.importorskip("redis")

    @aratelimit(key="ip", rate="1/m")
    async def my_view(request):
        return HttpResponse("OK")

    codes = [
        (await my_view(AsyncRequestFactory().get("/"))).status_code for _ in range(2)
    ]
    assert codes == [200, 200]
