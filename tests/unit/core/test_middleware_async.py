from unittest.mock import Mock, patch

import pytest
from asgiref.sync import iscoroutinefunction, sync_to_async

import django
from django.http import HttpResponse
from django.test import AsyncClient, RequestFactory, override_settings
from django.urls import path
from django.views import View

from django_smart_ratelimit.backends import clear_backend_cache
from django_smart_ratelimit.config import reset_settings
from django_smart_ratelimit.middleware import RateLimitMiddleware


# Async view/get_response simulation
async def async_get_response(request):
    return HttpResponse("Async Response")


@pytest.fixture(autouse=True)
def cleanup_settings():
    reset_settings()
    yield
    reset_settings()


@pytest.mark.asyncio
class TestAsyncMiddleware:

    @override_settings(
        RATELIMIT_MIDDLEWARE={
            "DEFAULT_RATE": "100/m",
            "BACKEND": "memory",
            "BLOCK": True,
            "KEY_FUNCTION": "django_smart_ratelimit.middleware.default_key_function",
            # Empty list/dict to ensure no defaults interfere
            "SKIP_PATHS": [],
            "RATE_LIMITS": {},
        }
    )
    async def test_async_middleware_basic_flow(self):
        """Test that middleware handles async requests correctly."""
        # Ensure settings are loaded fresh
        reset_settings()

        factory = RequestFactory()
        request = factory.get("/test-async/", HTTP_USER_AGENT="Mozilla/5.0")

        # Initialize with async get_response
        middleware = RateLimitMiddleware(async_get_response)

        # Check if async mode detected
        assert middleware.async_mode

        # Execute
        response = await middleware(request)

        assert response.status_code == 200
        assert response.content == b"Async Response"
        assert getattr(request, "_ratelimit_middleware_processed", True)

    @override_settings(
        RATELIMIT_MIDDLEWARE={
            "DEFAULT_RATE": "100/m",
            "BACKEND": "memory",
            "BLOCK": True,
            "KEY_FUNCTION": "django_smart_ratelimit.middleware.default_key_function",
            "SKIP_PATHS": [],
            "RATE_LIMITS": {},
        }
    )
    async def test_async_middleware_blocking(self):
        """Test that middleware blocks requests when limit exceeded in async mode."""
        # Ensure settings are loaded fresh
        reset_settings()

        factory = RequestFactory()
        request = factory.get("/test-limit/")

        middleware = RateLimitMiddleware(async_get_response)

        # 100/m -> Limit is 100. return_value=101 causes block.
        # Since using MemoryBackend, we mock 'incr' (sync)
        mock_incr = Mock(return_value=101)

        # We patch the method 'incr' on the backend object
        with patch.object(middleware.backend, "incr", side_effect=mock_incr):
            # Check what happens inside
            response = await middleware(request)

            # verify call
            mock_incr.assert_called_once()

            assert (
                response.status_code == 429
            ), f"Should return 429 but got {response.status_code}"
            # Check headers
            assert "Retry-After" in response.headers


# --- #117: the middleware inside a real async (ASGI) middleware chain --------
#
# The tests above call the middleware directly. Django instead inspects each
# middleware instance to decide whether to await it, so an instance that is not
# marked as a coroutine function is wrapped as sync and the outer middleware
# receives an un-awaited coroutine. Only a request through Django's own async
# handler exercises that.


class _AsyncClassView(View):
    async def get(self, request):
        return HttpResponse("async class view")


async def _async_function_view(request):
    return HttpResponse("async function view")


urlpatterns = [
    path("async-cbv/", _AsyncClassView.as_view()),
    path("async-fbv/", _async_function_view),
]

_CHAIN_SETTINGS = {
    "ROOT_URLCONF": __name__,
    "MIDDLEWARE": [
        # An outer middleware that must receive a real response from ours.
        "django.middleware.common.CommonMiddleware",
        "django_smart_ratelimit.middleware.RateLimitMiddleware",
    ],
    "RATELIMIT_MIDDLEWARE": {
        "DEFAULT_RATE": "2/m",
        "BACKEND": "memory",
        "BLOCK": True,
        "SKIP_PATHS": [],
        "RATE_LIMITS": {},
    },
}


def test_instance_is_marked_as_coroutine_function_only_in_async_mode():
    with override_settings(**_CHAIN_SETTINGS):
        reset_settings()
        assert iscoroutinefunction(RateLimitMiddleware(async_get_response))
        assert not iscoroutinefunction(RateLimitMiddleware(lambda request: None))


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "url",
    [
        pytest.param(
            "/async-cbv/",
            marks=pytest.mark.skipif(
                django.VERSION < (4, 1),
                reason="async class-based views need Django 4.1+",
            ),
        ),
        "/async-fbv/",
    ],
)
async def test_async_views_through_async_handler(url):
    with override_settings(**_CHAIN_SETTINGS):
        reset_settings()
        clear_backend_cache()  # fresh memory store per case
        client = AsyncClient()

        first = await client.get(url)
        assert first.status_code == 200
        assert first.headers["X-RateLimit-Limit"] == "2"

        await client.get(url)
        blocked = await client.get(url)
        assert blocked.status_code == 429


# Once the async path is reachable, ORM work it does must not run on the event
# loop: a user key function evaluates the lazy ``request.user`` (session + user
# lookups) and analytics writes a RateLimitEvent row.
_ORM_CHAIN_SETTINGS = {
    **_CHAIN_SETTINGS,
    "MIDDLEWARE": [
        "django.contrib.sessions.middleware.SessionMiddleware",
        "django.contrib.auth.middleware.AuthenticationMiddleware",
        "django_smart_ratelimit.middleware.RateLimitMiddleware",
    ],
    "RATELIMIT_MIDDLEWARE": {
        **_CHAIN_SETTINGS["RATELIMIT_MIDDLEWARE"],
        "KEY_FUNCTION": "django_smart_ratelimit.middleware.user_key_function",
    },
    "RATELIMIT_LOG_EVENTS": True,
}


@pytest.mark.asyncio
@pytest.mark.django_db(transaction=True)
async def test_async_path_runs_orm_work_off_the_event_loop():
    from django.contrib.auth import get_user_model

    from django_smart_ratelimit.models import RateLimitEvent

    with override_settings(**_ORM_CHAIN_SETTINGS):
        reset_settings()
        clear_backend_cache()
        client = AsyncClient()
        user = await sync_to_async(get_user_model().objects.create_user)(
            username="async-117", password="x"
        )
        await sync_to_async(client.force_login)(user)

        response = await client.get("/async-fbv/")
        assert response.status_code == 200

        events = await sync_to_async(list)(RateLimitEvent.objects.all())
        assert [e.key for e in events] == [f"middleware:user:{user.pk}"]
