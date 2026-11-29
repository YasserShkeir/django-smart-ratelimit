"""A client that waits ``Retry-After`` on a sliding window is let in (R13).

``Retry-After`` used to be the next clock boundary. On a sliding window that
can come before the oldest recorded request leaves the window, so a client
that obeyed it was rejected again. It is now when that request leaves.
"""

from contextlib import contextmanager
from datetime import datetime, timezone
from unittest import mock

import pytest

from django.http import HttpResponse
from django.test import override_settings

from django_smart_ratelimit import rate_limit

from .conftest import make_request, skip_without_mongo, skip_without_redis, use_backend

_SLIDING = [
    pytest.param("memory", id="memory"),
    pytest.param("database", id="database", marks=pytest.mark.django_db),
    pytest.param("redis", id="redis", marks=skip_without_redis),
    pytest.param("mongodb", id="mongodb", marks=skip_without_mongo),
]

# 50 s past a whole minute (1_700_000_040 is a multiple of 60), so the next
# clock boundary comes 10 s later, long before a 60 s window clears.
_START = 1_700_000_090.0


@contextmanager
def controlled_time(start):
    """One clock for the decorator, the header helpers and the backends."""
    state = {"now": start}

    def as_datetime():
        return datetime.fromtimestamp(state["now"], tz=timezone.utc)

    mongo_clock = "django_smart_ratelimit.backends.mongodb.get_current_datetime"
    with mock.patch("time.time", side_effect=lambda: state["now"]):
        with mock.patch("django.utils.timezone.now", side_effect=as_datetime):
            with mock.patch(mongo_clock, side_effect=as_datetime):
                yield state


@pytest.mark.parametrize("name", _SLIDING)
def test_client_that_waits_retry_after_is_let_in(name):
    """Blocked 5 s after its first request at 1/m, the client is told 56 s.

    It used to be told 5 s (the next clock boundary) and was rejected again.
    """

    @rate_limit(key="ip", rate="1/m", algorithm="sliding_window")
    def view(_request):
        return HttpResponse("ok")

    def call():
        return view(make_request(ip="198.51.100.120"))

    # The database backend defaults to fixed_window; choose sliding explicitly.
    config = {"algorithm": "sliding_window"} if name == "database" else {}
    with override_settings(RATELIMIT_BACKEND_CONFIG=config):
        with use_backend(name), controlled_time(_START) as clock:
            assert call().status_code == 200

            clock["now"] = _START + 5
            blocked = call()
            assert blocked.status_code == 429
            retry_after = int(blocked["Retry-After"])
            # The first request leaves the window at +60 s; rounded up.
            assert retry_after == 56
            assert int(blocked["X-RateLimit-Reset"]) == int(_START) + 61

            clock["now"] += retry_after
            assert call().status_code == 200
