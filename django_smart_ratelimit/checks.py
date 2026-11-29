"""Django system checks for django-smart-ratelimit."""

from typing import Any, List

from django.conf import settings
from django.core.checks import CheckMessage, Tags, Warning, register


# A deployment check: it runs only under ``manage.py check --deploy``, so CI
# that runs ``check --fail-level WARNING`` does not start failing.
@register(Tags.security, deploy=True)
def check_forwarded_header_trust(
    app_configs: Any = None, **kwargs: Any
) -> List[CheckMessage]:
    """Warn when forwarded client-IP headers are trusted by default.

    With neither ``RATELIMIT_TRUSTED_PROXIES`` nor
    ``RATELIMIT_TRUST_FORWARDED_HEADERS`` set, the client IP comes from
    ``X-Forwarded-For`` (and similar headers) whoever sent them. A client can
    then send a new address on every request to get a fresh IP bucket, or name
    an address on an allow list. The default is unchanged; setting either
    option silences this warning. Reported by ``manage.py check --deploy``.
    """
    if getattr(settings, "RATELIMIT_TRUSTED_PROXIES", None):
        return []
    if hasattr(settings, "RATELIMIT_TRUST_FORWARDED_HEADERS"):
        return []
    return [
        Warning(
            "RATELIMIT_TRUST_FORWARDED_HEADERS is not set, so client IPs are "
            "taken from X-Forwarded-For and similar headers sent by anyone. A "
            "client can change its IP-keyed rate-limit bucket, or match an IP "
            "allow list, by sending these headers.",
            hint=(
                "Behind a proxy, set RATELIMIT_TRUSTED_PROXIES to its "
                "addresses. With no proxy, set RATELIMIT_TRUST_FORWARDED_HEADERS "
                "= False. To keep the current behaviour, set it to True."
            ),
            id="django_smart_ratelimit.W001",
        )
    ]
