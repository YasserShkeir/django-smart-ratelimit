"""@rate_limit(charge_if=...): requests that turn out not to count."""

import asyncio
import uuid

import pytest

from django.core.exceptions import ImproperlyConfigured
from django.http import HttpResponse
from django.test import RequestFactory

from django_smart_ratelimit import rate_limit, ratelimit
from django_smart_ratelimit.backends import clear_backend_cache

pytestmark = pytest.mark.django_db(transaction=True)

ALGORITHMS = [
    "sliding_window",
    "fixed_window",
    "sliding_window_counter",
    "token_bucket",
    "gcra",
]


@pytest.fixture(autouse=True)
def memory(settings):
    settings.RATELIMIT_BACKEND = "memory"
    clear_backend_cache()
    yield
    clear_backend_cache()


def succeeded(request, response):
    return response.status_code < 400


def build(is_async, algorithm="sliding_window", charge_if=succeeded, **options):
    """A view limited to two requests; returns ``call(status) -> response``."""
    name = f"charge-{uuid.uuid4().hex}"
    limit = rate_limit(
        key=lambda request, *args: name,
        rate="2/h",
        algorithm=algorithm,
        charge_if=charge_if,
        **options,
    )

    def respond(request):
        status = int(request.GET["status"])
        if status == 500:
            raise ValueError("view failed")
        return HttpResponse(status=status)

    if is_async:

        @limit
        async def aview(request):
            return respond(request)

        return lambda status: asyncio.run(
            aview(RequestFactory().get("/", {"status": status}))
        )

    view = limit(respond)
    return lambda status: view(RequestFactory().get("/", {"status": status}))


@pytest.mark.parametrize("is_async", [False, True])
@pytest.mark.parametrize("algorithm", ALGORITHMS)
def test_only_successes_count(algorithm, is_async, settings):
    if algorithm not in ("token_bucket", "gcra"):
        settings.RATELIMIT_ALGORITHM = algorithm
        clear_backend_cache()
    call = build(is_async, algorithm)
    for _ in range(4):
        assert call(404).status_code == 404
    for _ in range(3):
        with pytest.raises(ValueError):
            call(500)
    assert call(200).status_code == 200
    assert call(200).status_code == 200
    assert call(200).status_code == 429
    # A refused request took nothing, so it gives nothing back.
    assert call(404).status_code == 429
    assert call(200).status_code == 429


@pytest.mark.parametrize("is_async", [False, True])
def test_only_failures_count(is_async):
    """The login case: correct passwords are free."""
    call = build(
        is_async, charge_if=lambda request, response: response.status_code == 403
    )
    for _ in range(5):
        assert call(200).status_code == 200
    assert call(403).status_code == 403
    assert call(403).status_code == 403
    assert call(200).status_code == 429


@pytest.mark.parametrize("is_async", [False, True])
@pytest.mark.parametrize("options", [{"block": False}, {"shadow": True}])
def test_a_request_served_over_the_limit_refunds_nothing(options, is_async):
    call = build(is_async, **options)
    seen = []
    for status in (200, 200, 404, 404, 404):
        response = call(status)
        seen.append(response.headers["X-RateLimit-Remaining"])
    assert seen == ["1", "0", "0", "0", "0"]


@pytest.mark.parametrize("is_async", [False, True])
def test_a_failing_charge_if_keeps_the_charge(is_async, caplog):
    def broken(request, response):
        raise RuntimeError("no idea")

    call = build(is_async, charge_if=broken)
    assert call(404).status_code == 404
    assert call(404).status_code == 404
    assert call(404).status_code == 429
    assert "Could not settle the rate limit charge" in caplog.text


@pytest.mark.parametrize("is_async", [False, True])
def test_cost_is_refunded_whole(is_async):
    call = build(is_async, cost=2)
    assert call(404).status_code == 404
    assert call(200).status_code == 200
    assert call(200).status_code == 429


def test_the_alias_takes_it():
    view = ratelimit(
        key=lambda request, *args: f"alias-{id(view)}", rate="1/h", charge_if=succeeded
    )(lambda request: HttpResponse(status=404))
    for _ in range(3):
        assert view(RequestFactory().get("/")).status_code == 404


def test_a_cancelled_request_stays_charged():
    started = []
    name = uuid.uuid4().hex

    @rate_limit(key=lambda request, *args: name, rate="1/h", charge_if=succeeded)
    async def slow(request):
        started.append(1)
        await asyncio.sleep(30)

    async def run():
        task = asyncio.create_task(slow(RequestFactory().get("/")))
        while not started:
            await asyncio.sleep(0.01)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        return await slow(RequestFactory().get("/"))

    assert asyncio.run(run()).status_code == 429


def test_an_async_charge_if_is_refused_when_the_view_is_decorated():
    async def later(request, response):
        return False

    with pytest.raises(ImproperlyConfigured, match="charge_if"):
        rate_limit(key="ip", rate="1/h", charge_if=later)(lambda request: None)


def test_refund_on_the_multi_backend(settings):
    settings.RATELIMIT_MULTI_BACKENDS = [{"name": "one", "type": "memory"}]
    clear_backend_cache()
    call = build(False)
    for _ in range(4):
        assert call(404).status_code == 404
    assert [call(200).status_code for _ in range(3)] == [200, 200, 429]
