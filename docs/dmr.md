# django-modern-rest

[django-modern-rest](https://github.com/wemake-services/django-modern-rest)
(`dmr`) has its own throttling: a fixed window or a leaky bucket, stored in
Django's cache or in Redis. `SmartSyncThrottle` and `SmartAsyncThrottle` keep
dmr's throttling interface and count with this library instead, so a dmr
endpoint can use:

- this library's backends: Redis, database, MongoDB, Memcached, memory, and the
  multi backend with failover;
- the sliding or fixed window, and the token and leaky buckets on the backends
  that run them ([table below](#which-backend-runs-which-algorithm));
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
| `algorithm` | `None` | `None` to count with the backend's window, `"token_bucket"`, `"gcra"` or `"leaky_bucket"` |
| `algorithm_config` | `None` | Token bucket: `bucket_size`, `refill_rate`, `initial_tokens`, `allow_partial`. GCRA: `burst`. Leaky bucket: `bucket_capacity`, `leak_rate`, `initial_level`. See [Algorithms](algorithms.md) |
| `backend` | `None` | `None` for the configured backend; a backend name or dotted path (`"redis"`, `"database"`, `"multi"`...); or a backend instance |
| `cost` | `1` | How many requests one call counts as |

`replace()` (and `copy.replace()` on Python 3.13+) accepts all of the
arguments above. When it changes `max_requests` or `duration_in_seconds` and
`algorithm_config` is not given, the bucket sizes and rates in
`algorithm_config` are dropped, so the bucket follows the new limit. dmr's test
helpers (`assert_throttling`, `reduced_throttling`) rely on this.

## Which backend runs which algorithm

The window (sliding or fixed) belongs to the backend: `RATELIMIT_ALGORITHM`
sets it, and Memcached always counts with a fixed window. The bucket
algorithms need a backend that can store a bucket:

| Backend | Window | `token_bucket`, `gcra` | `leaky_bucket` |
| --- | --- | --- | --- |
| `memory` | yes | yes | yes |
| `redis`, `redis_cluster` | yes | yes | yes |
| `database` | yes | yes | yes |
| `async_redis` (for `SmartAsyncThrottle`) | yes | yes | no |
| `mongodb` | yes | yes (MongoDB 4.2+) | no |
| `memcached` | yes | no | no |
| `multi` | yes | when one of its backends does | no |

A throttle with a bucket algorithm on a backend that cannot run it raises
`ImproperlyConfigured` when dmr builds the controller, at startup, instead of
failing on every request. The multi backend runs `token_bucket` on its first
healthy backend that has one, so at least one of the backends it is configured
with (`RATELIMIT_MULTI_BACKENDS`) must be able to.

A MongoDB server older than 4.2 refuses the token bucket's update. The throttle
then counts in windows, as `@rate_limit` does, and the backend logs a warning.

`async_redis` is awaited directly by `SmartAsyncThrottle`, with no worker
thread. That backend cannot read a counter back, so with it `report_usage`
returns nothing and a 429's `Retry-After` is the whole window.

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
refill or drain enough for the bucket algorithms (which can be longer than the
window when the rate is slow). `X-RateLimit-Remaining` never exceeds
`max_requests`, even for a bucket configured larger. With
`RateLimitIETFDraft()` in `response_headers`, the 429 lists every throttle of
the endpoint, as dmr's own throttles do.

`report_usage(endpoint, controller)` (and dmr's `ThrottlingReport`) returns the
same headers for the current usage without counting a request.

## Keys

The storage key is `dmr:<window|token_bucket|gcra|leaky_bucket>:<options>:<dmr key>`.
dmr's key covers the endpoint, the HTTP method, the identity from the cache
key, the limit and the window; `<options>` is a short hash of the algorithm,
`cost` and `algorithm_config`. So:

- every endpoint and method is counted separately, even under a project-wide
  throttle;
- two throttles on one endpoint never share a counter;
- changing a throttle's limit, window, cost or bucket options starts a new
  counter.

`RemoteAddr` reads `REMOTE_ADDR`. Behind a proxy, configure the proxy (or a
middleware) so that `REMOTE_ADDR` is the client's address, as dmr's docs
advise; `RATELIMIT_TRUSTED_PROXIES` applies to this library's own key
functions, not to dmr's cache keys.

## When the backend fails

- The configuration is checked when dmr builds the controller, without
  connecting to anything: an unknown backend name, or a bucket algorithm the
  backend cannot run, raises `ImproperlyConfigured` at startup.
- At request time every backend error, including a Redis server that is down
  when the first request arrives, follows the backend's `fail_open` (from
  `RATELIMIT_FAIL_OPEN`): allow the request and log a warning, or answer 429
  and log an error.
- `RATELIMIT_ENABLE = False` turns the throttles off.

`SmartAsyncThrottle` never blocks the event loop: it awaits a backend with a
native async `ahit` (the async Redis backend) and runs anything else, including
building the backend the first time, in one worker thread per request.

dmr passes its throttles an in-process, per-endpoint lock for its non-atomic
Django cache backend. These throttles take it in one case only: a bucket
algorithm on a backend that does not run it natively (the leaky bucket on
`memory`), where the bucket is read and written back in two steps. Windows, and
buckets on Redis and the database, are counted atomically by the backend, across
processes.

## Not supported yet

The decorator's and the DRF throttles' shadow mode, CIDR allow/deny lists and
per-request cost functions are not part of these throttles. Open an issue if
you need one.

## See Also

- [Algorithms](algorithms.md)
- [Backends](backends.md)
- [DRF](drf.md)
