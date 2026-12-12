"""Tests for analytics: recorded events, aggregations and alerting.

Covers RateLimitEvent recording (middleware), the analytics aggregations, the
staff-gated dashboard view, the CSV export, and event cleanup.
"""

from datetime import timedelta

import pytest

from django.contrib import admin
from django.contrib.auth.models import User
from django.core import mail
from django.http import HttpResponse
from django.test import RequestFactory, override_settings
from django.urls import include, path
from django.utils import timezone

import django_smart_ratelimit.admin  # noqa: F401
from django_smart_ratelimit import analytics
from django_smart_ratelimit.analytics import (
    find_alertable_offenders,
    get_offender_detail,
    send_offender_alerts,
)
from django_smart_ratelimit.backends import clear_backend_cache
from django_smart_ratelimit.middleware import RateLimitMiddleware
from django_smart_ratelimit.models import RateLimitEvent
from django_smart_ratelimit.views import (
    RateLimitDashboardView,
    offender_detail_view,
    offenders_csv_view,
)

pytestmark = pytest.mark.django_db


def _req(path="/api/x", ip="203.0.113.5"):
    request = RequestFactory().get(path)
    request.META["REMOTE_ADDR"] = ip
    return request


def _seed(n_allowed=2, n_blocked=3, key="k", days_ago=0):
    when = timezone.now() - timedelta(days=days_ago)
    for i in range(n_allowed + n_blocked):
        ev = RateLimitEvent.objects.create(
            key=key,
            path="/api/",
            method="GET",
            allowed=(i < n_allowed),
            count=i + 1,
            limit=n_allowed,
        )
        if days_ago:
            RateLimitEvent.objects.filter(pk=ev.pk).update(timestamp=when)


# ---------------------------------------------------------------------------
# Event recording
# ---------------------------------------------------------------------------


@override_settings(
    RATELIMIT_LOG_EVENTS=True,
    RATELIMIT_MIDDLEWARE={"BACKEND": "memory", "DEFAULT_RATE": "2/m"},
)
def test_middleware_records_events():
    clear_backend_cache()
    codes = [
        RateLimitMiddleware(lambda r: HttpResponse("ok"))(_req()).status_code
        for _ in range(5)
    ]
    assert codes == [200, 200, 429, 429, 429]
    assert RateLimitEvent.objects.count() == 5
    assert RateLimitEvent.objects.filter(allowed=False).count() == 3
    clear_backend_cache()


@override_settings(
    RATELIMIT_LOG_EVENTS=False,
    RATELIMIT_MIDDLEWARE={"BACKEND": "memory", "DEFAULT_RATE": "2/m"},
)
def test_no_events_when_disabled():
    clear_backend_cache()
    for _ in range(3):
        RateLimitMiddleware(lambda r: HttpResponse("ok"))(_req())
    assert RateLimitEvent.objects.count() == 0
    clear_backend_cache()


# ---------------------------------------------------------------------------
# Analytics aggregations
# ---------------------------------------------------------------------------


def test_traffic_summary():
    _seed(n_allowed=2, n_blocked=3)
    summary = analytics.get_traffic_summary(days=1)
    assert summary["total"] == 5
    assert summary["blocked"] == 3
    assert summary["allowed"] == 2
    assert abs(summary["block_rate"] - 0.6) < 1e-9


def test_top_offenders_orders_by_blocked():
    _seed(n_allowed=0, n_blocked=5, key="bad")
    _seed(n_allowed=0, n_blocked=2, key="meh")
    offenders = analytics.get_top_offenders(days=1)
    assert offenders[0] == {"key": "bad", "blocked_count": 5}
    assert offenders[1] == {"key": "meh", "blocked_count": 2}


def test_rule_hit_counts():
    RateLimitEvent.objects.create(
        key="k",
        rule_name="api",
        path="/a",
        method="GET",
        allowed=True,
        count=1,
        limit=5,
    )
    RateLimitEvent.objects.create(
        key="k",
        rule_name="api",
        path="/a",
        method="GET",
        allowed=False,
        count=6,
        limit=5,
    )
    rows = analytics.get_rule_hit_counts(days=1)
    assert rows[0]["rule_name"] == "api"
    assert rows[0]["hits"] == 2
    assert rows[0]["blocked"] == 1


def test_offenders_csv():
    _seed(n_allowed=0, n_blocked=4, key="bad")
    csv_text = analytics.offenders_csv(days=1)
    assert "key,blocked_count" in csv_text
    assert "bad,4" in csv_text


def test_window_excludes_old_events():
    _seed(n_allowed=0, n_blocked=3, key="recent", days_ago=0)
    _seed(n_allowed=0, n_blocked=9, key="old", days_ago=40)
    summary = analytics.get_traffic_summary(days=7)
    assert summary["blocked"] == 3  # the 40-day-old events are outside the window


# ---------------------------------------------------------------------------
# Dashboard + CSV views
# ---------------------------------------------------------------------------


def test_dashboard_staff_only():
    _seed()
    staff = User.objects.create(username="admin", is_staff=True)
    regular = User.objects.create(username="joe", is_staff=False)

    request = RequestFactory().get("/dashboard/?days=7")
    request.user = staff
    assert RateLimitDashboardView.as_view()(request).status_code == 200

    request2 = RequestFactory().get("/dashboard/")
    request2.user = regular
    assert RateLimitDashboardView.as_view()(request2).status_code == 403


# The dashboard template links to the CSV export by its namespaced URL name.
urlpatterns = [path("ratelimit/", include("django_smart_ratelimit.urls"))]


@override_settings(ROOT_URLCONF=__name__)
def test_dashboard_form_is_labelled_and_submits_with_a_button():
    """The dropdown had no label and submitted the form on change."""
    _seed()
    request = RequestFactory().get("/dashboard/?days=7")
    request.user = User.objects.create(username="admin", is_staff=True)
    response = RateLimitDashboardView.as_view()(request)
    response.render()
    html = response.content.decode()

    assert '<label for="days">' in html
    assert '<select id="days" name="days">' in html
    assert '<button type="submit">' in html
    assert "onchange" not in html
    assert "<main>" in html


def test_offenders_csv_view():
    _seed(n_allowed=0, n_blocked=2, key="bad")
    staff = User.objects.create(username="admin", is_staff=True)
    request = RequestFactory().get("/offenders.csv?days=1")
    request.user = staff
    response = offenders_csv_view(request)
    assert response.status_code == 200
    assert response["Content-Type"] == "text/csv"
    assert b"bad,2" in response.content


# ---------------------------------------------------------------------------
# Cleanup + admin
# ---------------------------------------------------------------------------


def test_event_cleanup_old():
    _seed(n_allowed=1, n_blocked=1, key="recent", days_ago=0)
    _seed(n_allowed=2, n_blocked=2, key="old", days_ago=40)
    deleted = RateLimitEvent.cleanup_old(older_than_days=30)
    assert deleted == 4
    assert RateLimitEvent.objects.count() == 2


def test_event_admin_registered_read_only():
    assert admin.site.is_registered(RateLimitEvent)
    event_admin = admin.site._registry[RateLimitEvent]
    assert event_admin.has_add_permission(None) is False
    assert event_admin.has_change_permission(None) is False


# ---------------------------------------------------------------------------
# Offender detail and threshold alerting
# ---------------------------------------------------------------------------


def _staff_req(path="/x", **params):
    request = RequestFactory().get(path, params)
    # A real User instance is always is_authenticated == True (read-only property).
    request.user = User(username="staff", is_staff=True)
    return request


def _make_events(key, blocked, allowed=0, path="/api"):
    from django_smart_ratelimit.models import RateLimitEvent

    for _ in range(blocked):
        RateLimitEvent.objects.create(
            key=key, path=path, method="GET", allowed=False, count=11, limit=10
        )
    for _ in range(allowed):
        RateLimitEvent.objects.create(
            key=key, path=path, method="GET", allowed=True, count=1, limit=10
        )


@pytest.mark.django_db
def test_get_offender_detail():
    _make_events("ip:9.9.9.9", blocked=5, allowed=3, path="/login")
    detail = get_offender_detail("ip:9.9.9.9", days=7)
    assert detail["blocked"] == 5
    assert detail["allowed"] == 3
    assert detail["total"] == 8
    assert round(detail["block_rate"], 3) == round(5 / 8, 3)
    assert detail["by_path"][0]["path"] == "/login"
    assert detail["first_seen"] is not None
    assert len(detail["recent_events"]) == 8


@pytest.mark.django_db
def test_find_alertable_offenders_threshold():
    _make_events("ip:1.1.1.1", blocked=10)
    _make_events("ip:2.2.2.2", blocked=3)
    alertable = find_alertable_offenders(threshold=5, days=1)
    keys = {row["key"] for row in alertable}
    assert "ip:1.1.1.1" in keys
    assert "ip:2.2.2.2" not in keys


@pytest.mark.django_db
def test_send_offender_alerts_disabled_without_threshold():
    _make_events("ip:3.3.3.3", blocked=10)
    result = send_offender_alerts(threshold=None, days=1)
    assert result["enabled"] is False


@pytest.mark.django_db
@override_settings(
    EMAIL_BACKEND="django.core.mail.backends.locmem.EmailBackend",
    DEFAULT_FROM_EMAIL="alerts@example.com",
    RATELIMIT_ALERT_EMAILS=["ops@example.com"],
)
def test_send_offender_alerts_email():
    _make_events("ip:4.4.4.4", blocked=20)
    result = send_offender_alerts(threshold=5, days=1)
    assert result["enabled"] is True
    assert result["channels"]["email"]["sent"] is True
    assert len(mail.outbox) == 1
    assert "ip:4.4.4.4" in mail.outbox[0].body


@pytest.mark.django_db
def test_send_offender_alerts_webhook(monkeypatch):
    _make_events("ip:5.5.5.5", blocked=8)
    sent = {}

    def fake_urlopen(req, timeout=None):
        sent["url"] = req.full_url
        sent["body"] = req.data

        class _Resp:
            def __enter__(self):
                return self

            def __exit__(self, *a):
                return False

        return _Resp()

    monkeypatch.setattr("urllib.request.urlopen", fake_urlopen)
    result = send_offender_alerts(
        threshold=5, days=1, webhook_url="https://hooks.example.com/x"
    )
    assert result["channels"]["webhook"]["sent"] is True
    assert sent["url"] == "https://hooks.example.com/x"
    assert b"ip:5.5.5.5" in sent["body"]


@pytest.mark.django_db
def test_offender_detail_view_staff_only():
    _make_events("ip:6.6.6.6", blocked=4)
    # Authenticated but NOT staff -> 403
    non_staff = RequestFactory().get("/", {"key": "ip:6.6.6.6"})
    non_staff.user = User(username="plainuser")  # is_staff defaults to False
    assert offender_detail_view(non_staff).status_code == 403
    # Staff -> 200 JSON with the detail
    resp = offender_detail_view(_staff_req(key="ip:6.6.6.6"))
    assert resp.status_code == 200
    import json

    data = json.loads(resp.content)
    assert data["key"] == "ip:6.6.6.6"
    assert data["blocked"] == 4
    # Missing key -> 400
    assert offender_detail_view(_staff_req()).status_code == 400
