"""RateLimit / RateLimit-Policy headers, problem+json, and the global handler."""

import asyncio
import json
import re

import pytest

from django.http import HttpResponse, HttpResponseRedirect, JsonResponse
from django.test import RequestFactory, override_settings

from django_smart_ratelimit import aratelimit, problem_details, rate_limit
from django_smart_ratelimit.middleware import RateLimitMiddleware
from django_smart_ratelimit.utils import (
    add_rate_limit_headers,
    add_token_bucket_headers,
)

STANDARD = override_settings(RATELIMIT_STANDARD_HEADERS=True)
HANDLER = "django_smart_ratelimit.responses.problem_details"
ITEM = re.compile(r'^"default";a=(\d+);w=(\d+)$')


@pytest.fixture(autouse=True)
def _memory_backend():
    from django_smart_ratelimit.backends import clear_backend_cache

    clear_backend_cache()
    with override_settings(RATELIMIT_BACKEND="memory"):
        yield
    clear_backend_cache()


def _get(path="/", **extra):
    return RequestFactory().get(path, **extra)


def _parse(response):
    match = ITEM.match(response.headers["RateLimit"])
    assert match, response.headers["RateLimit"]
    return int(match[1]), int(match[2])


def _ok(request):
    return HttpResponse("ok")


async def _aok(request):
    return HttpResponse("ok")


def test_off_by_default():
    response = rate_limit(key="off", rate="2/m")(_ok)(_get())
    assert "X-RateLimit-Limit" in response.headers
    assert "RateLimit" not in response.headers
    assert "RateLimit-Policy" not in response.headers


@STANDARD
@pytest.mark.parametrize(
    "algorithm", ["sliding_window", "fixed_window", "token_bucket", "leaky_bucket"]
)
@pytest.mark.parametrize("is_async", [False, True])
def test_every_algorithm(algorithm, is_async):
    view = rate_limit(
        key=f"alg-{algorithm}-{is_async}", rate="2/m", algorithm=algorithm
    )(_aok if is_async else _ok)

    def call():
        return asyncio.run(view(_get())) if is_async else view(_get())

    first, _, blocked = call(), call(), call()
    for response in (first, blocked):
        assert response.headers["RateLimit-Policy"] == '"default";q=2;w=60'
    assert _parse(first)[0] == 1
    assert blocked.status_code == 429
    available, window = _parse(blocked)
    assert available == 0
    # The draft: Retry-After must not end before the effective window does.
    if "Retry-After" in blocked.headers:
        assert window <= int(blocked.headers["Retry-After"])


@STANDARD
def test_aratelimit_and_middleware():
    view = aratelimit(key="ara", rate="1/m")(_aok)
    asyncio.run(view(_get()))
    blocked = asyncio.run(view(_get()))
    assert blocked.status_code == 429
    assert blocked.headers["RateLimit-Policy"] == '"default";q=1;w=60'

    with override_settings(RATELIMIT_MIDDLEWARE={"DEFAULT_RATE": "1/m"}):
        middleware = RateLimitMiddleware(_ok)
        assert _parse(middleware(_get()))[0] == 0
        blocked = middleware(_get())
    assert blocked.status_code == 429
    assert blocked.headers["RateLimit-Policy"] == '"default";q=1;w=60'
    assert _parse(blocked) == (0, int(blocked.headers["Retry-After"]))


@STANDARD
def test_left_off_redirects_and_deny_lists():
    redirect = rate_limit(key="redir", rate="2/m")(
        lambda request: HttpResponseRedirect("/x")
    )(_get())
    assert "X-RateLimit-Limit" in redirect.headers
    assert "RateLimit" not in redirect.headers

    denied = rate_limit(key="deny", rate="2/m", deny_list=["127.0.0.1"])(_ok)(_get())
    assert denied.status_code == 429
    assert "RateLimit" not in denied.headers


@STANDARD
def test_policy_without_a_known_period_has_no_window():
    response = HttpResponse()
    add_rate_limit_headers(response, 10, 4, reset_time=0)
    assert response.headers["RateLimit-Policy"] == '"default";q=10'
    # A reset time in the past gives 0, never a negative number.
    assert response.headers["RateLimit"] == '"default";a=4;w=0'


@STANDARD
@pytest.mark.parametrize("bad", [None, float("inf"), "x"])
def test_unusable_bucket_metadata_falls_back_to_the_period(bad):
    response = HttpResponse()
    metadata = {"tokens_remaining": 3, "time_to_refill": bad}
    add_token_bucket_headers(response, metadata, 10, 60, rate_limited=False)
    assert response.headers["RateLimit"] == '"default";a=3;w=60'


@STANDARD
def test_empty_bucket_points_at_the_next_token():
    response = HttpResponse()
    metadata = {"tokens_remaining": 0.5, "refill_rate": 0.1, "time_to_refill": 95}
    add_token_bucket_headers(response, metadata, 6, 60, rate_limited=False)
    assert response.headers["RateLimit"] == '"default";a=0;w=5'


def _assert_problem(response):
    assert response.status_code == 429
    assert response.headers["Content-Type"] == "application/problem+json"
    body = json.loads(response.content)
    assert body["status"] == 429
    assert body["type"] == "about:blank"
    assert body["title"] == "Too Many Requests"


def test_problem_details_as_callback_keeps_the_headers():
    view = rate_limit(key="pd", rate="1/m", response_callback=problem_details)(_ok)
    view(_get())
    blocked = view(_get())
    _assert_problem(blocked)
    assert int(blocked.headers["Retry-After"]) > 0


@override_settings(
    RATELIMIT_RESPONSE_HANDLER=HANDLER,
    RATELIMIT_MIDDLEWARE={"DEFAULT_RATE": "1/m"},
)
def test_global_handler_answers_everywhere():
    """The middleware and @aratelimit used to ignore RATELIMIT_RESPONSE_HANDLER."""
    view = rate_limit(key="gh", rate="1/m")(_ok)
    view(_get())
    _assert_problem(view(_get()))

    aview = aratelimit(key="gha", rate="1/m")(_aok)
    asyncio.run(aview(_get()))
    _assert_problem(asyncio.run(aview(_get())))

    middleware = RateLimitMiddleware(_ok)
    middleware(_get())
    blocked = middleware(_get())
    _assert_problem(blocked)
    assert blocked.headers["X-RateLimit-Limit"] == "1"

    amiddleware = RateLimitMiddleware(_aok)
    other = {"REMOTE_ADDR": "10.1.1.1"}
    asyncio.run(amiddleware(_get(**other)))
    _assert_problem(asyncio.run(amiddleware(_get(**other))))


@override_settings(
    RATELIMIT_RESPONSE_HANDLER=HANDLER,
    RATELIMIT_MIDDLEWARE={"DEFAULT_RATE": "9/m", "DENY_LIST": ["127.0.0.1"]},
)
def test_global_handler_answers_a_middleware_deny():
    _assert_problem(RateLimitMiddleware(_ok)(_get()))


@override_settings(RATELIMIT_MIDDLEWARE={"DEFAULT_RATE": "1/m"})
def test_middleware_body_is_unchanged_without_a_handler():
    middleware = RateLimitMiddleware(_ok)
    middleware(_get(HTTP_ACCEPT="application/json"))
    blocked = middleware(_get(HTTP_ACCEPT="application/json"))
    assert not isinstance(blocked, JsonResponse)
    assert blocked.status_code == 429
