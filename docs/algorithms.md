# Algorithms

## Algorithm Comparison

| Algorithm          | Characteristics                  | Best For                   |
| ------------------ | -------------------------------- | -------------------------- |
| **sliding_window** | Exact, stores every request      | Consistent traffic control |
| **sliding_window_counter** | Close estimate from two counters | High limits, many keys |
| **fixed_window**   | Simple, predictable behavior     | Basic rate limiting needs  |
| **token_bucket**   | Allows traffic bursts            | APIs with variable load    |
| **gcra**           | The token bucket's decisions, stored as one timestamp | Bursts, with less storage |
| **leaky_bucket**   | Constant drain rate, smooths out | Steady downstream pacing   |

`sliding_window` is the default. It is used when no `algorithm` is passed to the
decorator and `RATELIMIT_ALGORITHM` is unset.

## Selecting an Algorithm with the Algorithm Enum

You can pass the algorithm as a plain string or use the `Algorithm` enum for IDE
autocomplete and type safety. The enum is a `StrEnum`, so its members are
interchangeable with the string values everywhere an algorithm is accepted.

```python
from django_smart_ratelimit.enums import Algorithm

# These two are equivalent:
@rate_limit(key="ip", rate="10/m", algorithm="sliding_window")
@rate_limit(key="ip", rate="10/m", algorithm=Algorithm.SLIDING_WINDOW)
def my_view(request):
    ...

# Also works in settings.py:
RATELIMIT_ALGORITHM = Algorithm.TOKEN_BUCKET
```

| Enum member               | String value       |
| ------------------------- | ------------------ |
| `Algorithm.SLIDING_WINDOW` | `"sliding_window"` |
| `Algorithm.FIXED_WINDOW`   | `"fixed_window"`   |
| `Algorithm.TOKEN_BUCKET`   | `"token_bucket"`   |
| `Algorithm.LEAKY_BUCKET`   | `"leaky_bucket"`   |
| `Algorithm.GCRA`           | `"gcra"`           |
| `Algorithm.SLIDING_WINDOW_COUNTER` | `"sliding_window_counter"` |

## Token Bucket Algorithm

The token bucket algorithm allows for burst traffic handling:

```python
from django_smart_ratelimit.enums import Algorithm

@rate_limit(
    key='user',
    rate='100/h',  # Base rate
    algorithm=Algorithm.TOKEN_BUCKET,  # or algorithm='token_bucket'
    algorithm_config={
        'bucket_size': 200,  # Allow bursts up to 200 requests
        'refill_rate': 2.0,  # Refill tokens at 2 per second
    }
)
def api_with_bursts(request):
    return JsonResponse({'data': 'handled'})
```

**Common use cases:**

- Mobile app synchronization after offline periods
- Batch file processing
- API retry mechanisms

### Token Bucket Response Headers

Token-bucket responses carry two time-valued headers that answer different
questions — don't use one where you mean the other:

| Header | Meaning |
| --- | --- |
| `X-RateLimit-Reset` | The next **period boundary**, on the clock-aligned grid. Stable across successive requests, so clients and caches see the same value throughout a period. |
| `Retry-After` | On a `429`, the **actual seconds to wait** before the rejected request would be served — `tokens_needed / refill_rate`, rounded up. Sent whenever the request is rejected, including when the bucket still holds tokens but fewer than the request costs. |

If the bucket never refills (`refill_rate=0`), there is no meaningful refill
wait, so `Retry-After` falls back to the rate's period.

### Which backends run it

| Backend | Token bucket |
| --- | --- |
| memory, Redis, Redis Cluster, `async_redis`, database | atomic, in the backend |
| MongoDB | atomic, one update per request (MongoDB 4.2 or later) |
| multi | on its first healthy backend that has one |
| a custom backend with `get()` and `set()` but no `token_bucket_check` | a generic bucket kept with `get()` / `set()`: one process at a time, not atomic across processes |
| Memcached, a multi backend none of whose backends has one | none |

Where there is no bucket (and on a MongoDB server older than 4.2, which refuses
the update), `@rate_limit` logs it and counts the request in windows of `rate`:
`bucket_size` and `refill_rate` are not used.

## GCRA

The generic cell rate algorithm admits and refuses exactly the requests a token
bucket would, but keeps a single timestamp per key: when the client will have
earned back everything it used. On Redis that is one string instead of a hash,
and a refused request writes nothing.

```python
@rate_limit(
    key='user',
    rate='100/h',
    algorithm=Algorithm.GCRA,  # or algorithm='gcra'
    algorithm_config={'burst': 20},  # requests that may arrive at once
)
def api(request):
    return JsonResponse({'data': 'handled'})
```

Without `burst`, a client may use the whole limit at once, as with the token
bucket. The response headers are the token bucket's. Only Redis and Redis
Cluster have the one-value form; the other backends run `gcra` on their token
bucket, with the same decisions.

## Sliding Window Algorithm

The sliding window algorithm provides smooth, consistent rate limiting:

```python
@rate_limit(
    key='ip',
    rate='60/m',
    algorithm=Algorithm.SLIDING_WINDOW,  # or algorithm='sliding_window'
)
def consistent_api(request):
    return JsonResponse({'status': 'ok'})
```

**Characteristics:**

- Evaluates requests over a sliding time window
- Prevents burst traffic at window boundaries
- Uses weighted calculation for smooth transitions

## Sliding Window Counter Algorithm

`sliding_window` stores every request it admits, so its cost grows with the
limit. `sliding_window_counter` keeps two numbers per key: the requests of the
current clock-aligned window and of the one before it. The previous window
counts for the part of it that a window ending now still covers. A quarter of
the way into the minute, that is 75% of the previous minute.

```python
RATELIMIT_ALGORITHM = Algorithm.SLIDING_WINDOW_COUNTER  # memory and Redis

# Database backend
RATELIMIT_BACKEND_CONFIG = {"algorithm": "sliding_window_counter"}
```

**Characteristics:**

- The same small storage and work per request at any limit
- No double burst at a window boundary, unlike `fixed_window`
- An estimate: it assumes the previous window's requests were spread evenly, so
  it can refuse a little early or admit a little late when they were not

Memory, Redis, Redis Cluster, `async_redis` and the database run it. MongoDB
and Memcached do not.

## Fixed Window Algorithm

The fixed window algorithm uses discrete time periods:

```python
@rate_limit(
    key='user',
    rate='100/h',
    algorithm=Algorithm.FIXED_WINDOW,  # or algorithm='fixed_window'
)
def hourly_limited_api(request):
    return JsonResponse({'data': 'result'})
```

**Characteristics:**

- Simple counter that resets at window boundaries
- Lower memory and computational overhead
- May allow bursts at window edges (up to 2x rate if timed correctly)

The backend counts every view with one window algorithm. `RATELIMIT_ALGORITHM`
sets it for the memory and Redis backends. The database backend uses
`fixed_window` unless `RATELIMIT_BACKEND_CONFIG = {"algorithm": ...}` says
otherwise, MongoDB reads `RATELIMIT_MONGODB["algorithm"]` (default
`sliding_window`), and Memcached always uses `fixed_window`. Until 5.0,
an `algorithm` that names a window (`'fixed_window'`, `'sliding_window'` or
`'sliding_window_counter'`) on a view takes effect only when it
matches the backend's; otherwise the backend's is used and a warning is logged
once.

## Leaky Bucket Algorithm

The leaky bucket algorithm enforces a constant drain rate, smoothing bursts into a
steady stream:

```python
from django_smart_ratelimit.enums import Algorithm

@rate_limit(
    key='user',
    rate='100/h',
    algorithm=Algorithm.LEAKY_BUCKET,  # or algorithm='leaky_bucket'
)
def steady_pace_api(request):
    return JsonResponse({'data': 'result'})
```

**Backend requirement:** when used through the decorator, `leaky_bucket` requires a
backend with native leaky-bucket support. Only the **database** backend implements
this (via `leaky_bucket_check`). On any other backend (redis, memory, mongodb,
multi) the decorator logs a warning and falls back to standard window limiting, so
you do not get true leaky-bucket semantics there.

```
Timeline (leaky bucket, constant drain):
Bucket fills with requests, drains at a fixed rate
  in:  ▓▓▓▓     ▓▓        ▓▓▓▓▓
  out: ▓ ▓ ▓ ▓ ▓ ▓ ▓ ▓ ▓ ▓ ▓ ▓   (constant rate)
Overflow (bucket full) → request rejected
```

## Async Views and Algorithm Selection

As of v3.1.0, `@rate_limit` on an `async def` view honors `token_bucket` (and
`leaky_bucket` on a backend with native support, such as the database backend) —
the algorithm check runs off the event loop. On backends without native
leaky-bucket support, `leaky_bucket` logs a warning and falls back to window
counting. The standalone `@aratelimit` decorator performs window counting only.

## Window Alignment

`RATELIMIT_ALIGN_WINDOW_TO_CLOCK` chooses between clock-aligned and
first-request-aligned windows. What it changes depends on the algorithm and the
backend:

| | `fixed_window` | `sliding_window` |
|---|---|---|
| Redis, Memcached | follows the setting | counts the last `period` seconds; the setting changes only the reported reset time |
| Memory | windows start at a key's first request, whatever the setting | as above |
| Database, MongoDB | always clock-aligned, whatever the setting | as above |

### Clock-Aligned Windows (Default)

When `RATELIMIT_ALIGN_WINDOW_TO_CLOCK = True` (default):

- Windows align to clock boundaries (e.g., minutes start at :00 seconds)
- All users share the same window boundaries
- Predictable `X-RateLimit-Reset` header values

```
Timeline (60s window, clock-aligned):
12:00:00 ─────────────── 12:01:00 ─────────────── 12:02:00
   └── Window 1 ──────────┘   └── Window 2 ──────────┘
User A @ 12:00:30 → 30s left in window
User B @ 12:00:45 → 15s left in window (same window)
```

### First-Request-Aligned Windows

When `RATELIMIT_ALIGN_WINDOW_TO_CLOCK = False`:

- Each user's window starts from their first request
- Users have independent window boundaries
- Ensures every user gets their full quota

```
Timeline (60s window, first-request-aligned):
User A: 12:00:30 ─────────────── 12:01:30 ─────────────── 12:02:30
           └── Window 1 ──────────┘   └── Window 2 ──────────┘

User B: 12:00:45 ─────────────── 12:01:45 ─────────────── 12:02:45
           └── Window 1 ──────────┘   └── Window 2 ──────────┘
```

See the [Configuration](configuration.md#window-alignment-configuration) page for setup details.
