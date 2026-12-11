# django-modern-rest

[django-modern-rest](https://github.com/wemake-services/django-modern-rest)
(`dmr`) has its own throttling: a fixed window or a leaky bucket, stored in
Django's cache or in Redis. `SmartSyncThrottle` and `SmartAsyncThrottle` keep
dmr's throttling interface and count with this library instead, so a dmr
endpoint can use:

- the sliding window, fixed window, token bucket and leaky bucket algorithms;
- the Redis, database, MongoDB, Memcached and memory backends, and the multi
  backend with failover;
- `RATELIMIT_FAIL_OPEN`, `RATELIMIT_ENABLE` and the Prometheus middleware.

dmr's own parts stay as they are: its cache keys (`RemoteAddr`, `UserPk`,
`JwtToken` or your own), its response headers, the 429 error body and the 429
response in the OpenAPI schema.

## Installation

```bash
pip install "django-smart-ratelimit[dmr]"
```

This needs Python 3.11+, Django 5.0+ and django-modern-rest 0.17+. The `dmr`
extra is not part of `all`.

## Usage

Use `SmartSyncThrottle` on sync endpoints and `SmartAsyncThrottle` on async
ones, exactly where you would put dmr's `SyncThrottle` and `AsyncThrottle`.

```python
from dmr import Controller, modify
from dmr.plugins.pydantic import PydanticSerializer
from dmr.throttling import Rate
from dmr.throttling.cache_keys import UserPk

from django_smart_ratelimit.integrations.dmr import (
    SmartAsyncThrottle,
    SmartSyncThrottle,
)


class Orders(Controller[PydanticSerializer]):
    # Every method of this controller: 100 requests a minute per IP.
    throttling = (SmartSyncThrottle(100, Rate.minute),)

    def get(self) -> list[str]:
        ...

    # This method only: bursts of 20, refilled at 10 a minute.
    @modify(
        throttling=[
            SmartSyncThrottle(
                10,
                Rate.minute,
                algorithm="token_bucket",
                algorithm_config={"bucket_size": 20},
            )
        ]
    )
    def post(self) -> str:
        ...


class Feed(Controller[PydanticSerializer]):
    throttling = (SmartAsyncThrottle(30, Rate.minute, cache_key=UserPk()),)

    async def get(self) -> list[str]:
        ...
```

As in dmr, a method's `throttling` replaces the controller's, which replaces
the project-wide setting; the levels are not merged. For a project-wide
default, wrap the pair in dmr's `SyncOrAsyncThrottle`:

```python
# settings.py
from dmr.settings import Settings
from dmr.throttling import Rate, SyncOrAsyncThrottle

from django_smart_ratelimit.integrations.dmr import (
    SmartAsyncThrottle,
    SmartSyncThrottle,
)

DMR_SETTINGS = {
    Settings.throttling: [
        SyncOrAsyncThrottle(
            SmartSyncThrottle(1000, Rate.hour),
            SmartAsyncThrottle(1000, Rate.hour),
        ),
    ],
}
```

## Arguments

| Argument | Default | Meaning |
| --- | --- | --- |
| `max_requests` | required | Requests allowed per window; for the bucket algorithms, the default bucket size and how much refills (or leaks) per window |
| `duration_in_seconds` | required | Window length in seconds, or a dmr `Rate` |
| `cache_key` | `RemoteAddr()` | dmr cache key: who is counted. When it returns `None`, the request is not checked |
| `response_headers` | `XRateLimit()`, `RetryAfter()` | dmr header providers for the 429 response |
| `algorithm` | `None` | `None` (the backend's window, `RATELIMIT_ALGORITHM`), `"token_bucket"` or `"leaky_bucket"` |
| `algorithm_config` | `None` | Bucket options, e.g. `{"bucket_size": 20}`; see [Algorithms](algorithms.md) |
| `backend` | `None` | `None` for the configured backend; a backend name or dotted path (`"redis"`, `"database"`, `"multi"`...); or a backend instance |
| `cost` | `1` | How many requests one call counts as |

The window algorithm belongs to the backend and is set by
`RATELIMIT_ALGORITHM`. Passing `algorithm="sliding_window"` or
`algorithm="fixed_window"` is allowed only when it matches that setting;
otherwise dmr raises `ImproperlyConfigured` when it builds the controller,
instead of counting with the other window without telling you.

`replace()` (and `copy.replace()` on Python 3.13+) accepts all of the
arguments above.

## What a 429 looks like

The response is dmr's, with the headers from `response_headers`:

```http
HTTP/1.1 429 Too Many Requests
X-RateLimit-Limit: 3
X-RateLimit-Remaining: 0
X-RateLimit-Reset: 60
Retry-After: 60

{"detail":[{"msg":"Too many requests","type":"ratelimit"}]}
```

`Retry-After` and `X-RateLimit-Reset` are the seconds until a request would be
allowed again: the end of the window for the window algorithms, the time to
refill or drain enough for the bucket algorithms. With `RateLimitIETFDraft()`
in `response_headers`, the 429 lists every throttle of the endpoint, as dmr's
own throttles do.

`report_usage(endpoint, controller)` (and dmr's `ThrottlingReport`) returns the
same headers for the current usage without counting a request.

## Keys

The storage key is `dmr:<algorithm>:<cache key name>::<hash>`, where the hash
is dmr's own: it covers the endpoint, the HTTP method, the identity from the
cache key, the limit and the window. Two consequences:

- every endpoint and method is counted separately, even under a project-wide
  throttle;
- changing a throttle's limit or window starts a new counter.

`RemoteAddr` reads `REMOTE_ADDR`. Behind a proxy, configure the proxy (or a
middleware) so that `REMOTE_ADDR` is the client's address, as dmr's docs
advise; `RATELIMIT_TRUSTED_PROXIES` applies to this library's own key
functions, not to dmr's cache keys.

## When the backend fails

- A backend error (Redis down, a database timeout) follows the backend's
  `fail_open`, which comes from `RATELIMIT_FAIL_OPEN`: allow the request and
  log a warning, or answer 429 and log an error.
- A configuration error, such as an unknown backend name, raises
  `ImproperlyConfigured` whatever `RATELIMIT_FAIL_OPEN` says.
- `RATELIMIT_ENABLE = False` turns the throttles off.

dmr passes its throttles an in-process lock for its non-atomic Django cache
backend. These throttles do not take it: the backends count atomically
themselves, as dmr's own Redis backend does.

## Not supported yet

The decorator's and the DRF throttles' shadow mode, CIDR allow/deny lists and
per-request cost functions are not part of these throttles. Open an issue if
you need one.

## See Also

- [Algorithms](algorithms.md)
- [Backends](backends.md)
- [DRF](drf.md)
