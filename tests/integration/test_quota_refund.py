"""refund_quota(), @quota(charge_if=...) and Retry-After on an over-quota 429."""

import asyncio
from datetime import timedelta

import pytest

from django.http import HttpResponse
from django.test import RequestFactory
from django.utils import timezone

from django_smart_ratelimit import (
    consume_quota,
    get_quota_usage,
    quota,
    refund_quota,
)
from django_smart_ratelimit.models import Quota

pytestmark = pytest.mark.django_db(transaction=True)


def _used(key, scope=""):
    return get_quota_usage(key, scope)["used"]


def _success(request, response):
    return response.status_code < 400


def test_refund_gives_units_back_and_stops_at_zero():
    consume_quota("r", 10, "month", cost=6)
    assert refund_quota("r", 4)["remaining"] == 8
    assert refund_quota("r", 0)["used"] == 2
    assert refund_quota("r", 50)["used"] == 0
    assert refund_quota("unknown") is None
    with pytest.raises(ValueError):
        refund_quota("r", -1)


def test_refund_is_per_scope():
    consume_quota("s", 10, "month", scope="a", cost=3)
    consume_quota("s", 10, "month", scope="b", cost=3)
    refund_quota("s", 3, scope="a")
    assert (_used("s", "a"), _used("s", "b")) == (0, 3)


def test_late_refund_does_not_touch_the_next_period():
    _, info = consume_quota("late", 10, "day", cost=5)
    Quota.objects.filter(key="late").update(
        reset_at=info["reset_at"] + timedelta(days=1), used=7
    )
    assert refund_quota("late", 5, reset_at=info["reset_at"]) is None
    assert _used("late") == 7

    Quota.objects.filter(key="late").update(
        reset_at=timezone.now() - timedelta(seconds=1)
    )
    assert refund_quota("late", 5) is None
    assert Quota.objects.get(key="late").used == 7


@pytest.mark.parametrize("is_async", [False, True])
def test_charge_if(is_async):
    outcome = {"status": 200}

    def body(request):
        if outcome["status"] is None:
            raise RuntimeError("boom")
        return HttpResponse(status=outcome["status"])

    async def abody(request):
        return body(request)

    key = f"ci-{is_async}"
    view = quota(key=key, limit=4, cost=2, charge_if=_success)(
        abody if is_async else body
    )

    def call():
        request = RequestFactory().get("/")
        return asyncio.run(view(request)) if is_async else view(request)

    assert call().status_code == 200
    assert _used(f"quota:{key}") == 2
    outcome["status"] = 502
    assert call().status_code == 502
    assert _used(f"quota:{key}") == 2
    outcome["status"] = None
    with pytest.raises(RuntimeError):
        call()
    assert _used(f"quota:{key}") == 2

    outcome["status"] = 200
    call()
    blocked = call()
    assert blocked.status_code == 429
    # A rejected request was not charged, so nothing is refunded.
    assert _used(f"quota:{key}") == 4
    assert int(blocked.headers["Retry-After"]) > 0


def test_cost_below_one_is_refunded_as_charged():
    view = quota(key="low", limit=5, cost=lambda r: 0, charge_if=lambda r, s: False)(
        lambda request: HttpResponse()
    )
    view(RequestFactory().get("/"))
    assert _used("quota:low") == 0


def test_a_failing_charge_if_keeps_the_response_and_the_charge():
    def broken(request, response):
        raise KeyError("x")

    view = quota(key="broken", limit=5, charge_if=broken)(
        lambda request: HttpResponse("fine")
    )
    assert view(RequestFactory().get("/")).content == b"fine"
    assert _used("quota:broken") == 1


def test_non_blocking_over_quota_request_is_not_refunded():
    view = quota(key="nb", limit=1, block=False, charge_if=_success)(
        lambda request: HttpResponse(status=500 if request.GET else 200)
    )
    view(RequestFactory().get("/"))
    assert view(RequestFactory().get("/?fail=1")).status_code == 500
    assert _used("quota:nb") == 1
