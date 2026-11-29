"""System check W001 (audit R8) and requests whose user is None (audit R11)."""

from types import SimpleNamespace

import pytest

from django.test import RequestFactory, override_settings

from django_smart_ratelimit.checks import check_forwarded_header_trust


def test_warns_when_forwarded_header_trust_is_left_unset(settings):
    """Any client could pick its IP bucket with X-Forwarded-For, silently."""
    for name in ("RATELIMIT_TRUST_FORWARDED_HEADERS", "RATELIMIT_TRUSTED_PROXIES"):
        if hasattr(settings, name):
            delattr(settings, name)
    messages = check_forwarded_header_trust()
    assert [m.id for m in messages] == ["django_smart_ratelimit.W001"]


@pytest.mark.parametrize(
    "configured",
    [
        {"RATELIMIT_TRUST_FORWARDED_HEADERS": True},
        {"RATELIMIT_TRUST_FORWARDED_HEADERS": False},
        {"RATELIMIT_TRUSTED_PROXIES": ["10.0.0.0/8"]},
    ],
)
def test_no_warning_once_trust_is_configured(configured):
    """Setting either option, to any value, silences the warning."""
    with override_settings(**configured):
        assert check_forwarded_header_trust() == []


def test_the_check_runs_only_under_check_deploy():
    """A deploy check: plain manage.py check (and --fail-level WARNING CI)
    does not run it; manage.py check --deploy does.
    """
    from django.core.checks import registry

    checks = registry.registry
    assert check_forwarded_header_trust not in checks.get_checks()
    assert check_forwarded_header_trust in checks.get_checks(
        include_deployment_checks=True
    )


def _request_with_no_user():
    request = RequestFactory().get("/", REMOTE_ADDR="192.0.2.90")
    request.user = None  # DRF with UNAUTHENTICATED_USER = None
    return request


@pytest.mark.parametrize(
    "path",
    [
        "django_smart_ratelimit.key_functions.get_user_key",
        "django_smart_ratelimit.key_functions.user_or_ip_key",
        "django_smart_ratelimit.key_functions.get_tenant_key",
        "django_smart_ratelimit.key_functions.composite_key",
        "django_smart_ratelimit.middleware.user_key_function",
        "django_smart_ratelimit.auth_utils.is_authenticated_user",
    ],
)
def test_key_functions_accept_a_none_user(path):
    """These raised AttributeError on request.user.is_authenticated."""
    from django.utils.module_loading import import_string

    import_string(path)(_request_with_no_user())


def test_drf_user_throttle_accepts_a_none_user():
    """The DRF UserRateLimitThrottle crashed the same way."""
    pytest.importorskip("rest_framework")
    from django_smart_ratelimit.integrations.drf import UserRateLimitThrottle

    key = UserRateLimitThrottle().get_cache_key(_request_with_no_user(), view=None)
    assert "192.0.2.90" in key


def test_context_user_id_accepts_a_none_user():
    """RateLimitContext.user_id crashed the same way."""
    from django_smart_ratelimit.context import RateLimitContext

    assert RateLimitContext(request=_request_with_no_user()).user_id is None


def test_template_key_accepts_a_none_user():
    """A "user:{user.id}" key template crashed the same way."""
    from django_smart_ratelimit.key_functions import generate_key

    assert "192.0.2.90" in generate_key("user:{user.id}", _request_with_no_user())


def test_duck_typed_request_without_get_host_still_reads_host():
    """Non-Django request objects keep the old Host-header subdomain lookup."""
    from django_smart_ratelimit import tenants

    request = SimpleNamespace(headers={"Host": "acme.example.com"}, META={})
    assert tenants.extract_tenant(request) == "acme"
