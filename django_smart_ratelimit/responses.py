"""Ready-made responses for ``RATELIMIT_RESPONSE_HANDLER`` and ``response_callback``."""

from typing import Any, Optional

from django.http import JsonResponse


def problem_details(request: Optional[Any] = None) -> JsonResponse:  # noqa: U100
    """
    Build a 429 with an RFC 9457 ``application/problem+json`` body.

    Usage::

        RATELIMIT_RESPONSE_HANDLER = (
            "django_smart_ratelimit.responses.problem_details"
        )

    or, for one view, ``response_callback=problem_details``. The limiter adds
    its headers to the response, as it does to the default one.

    ``type`` is ``about:blank``, which RFC 9457 defines as "the status code says
    it all": the same handler also answers for quotas, concurrency limits and
    deny lists.
    """
    return JsonResponse(
        {
            "type": "about:blank",
            "title": "Too Many Requests",
            "status": 429,
            "detail": "Request limit exceeded. Please try again later.",
        },
        status=429,
        content_type="application/problem+json",
    )
