# Backends

## Selecting a Backend

Set `RATELIMIT_BACKEND` to either a short alias or a dotted class path.
When unset, the default is the in-memory backend.

```python
# settings.py

# Short alias (resolved via the built-in backend registry)
RATELIMIT_BACKEND = "redis"

# ...or an explicit dotted class path
RATELIMIT_BACKEND = "django_smart_ratelimit.backends.redis_backend.RedisBackend"
```

The recognized short aliases (from `backends/factory.py`, `BUILTIN_BACKENDS`) are:

| Alias         | Class path                                                       |
| ------------- | ---------------------------------------------------------------- |
| `memory`      | `django_smart_ratelimit.backends.memory.MemoryBackend`           |
| `redis`       | `django_smart_ratelimit.backends.redis_backend.RedisBackend`     |
| `async_redis` | `django_smart_ratelimit.backends.redis_backend.AsyncRedisBackend`|
| `redis_cluster` | `django_smart_ratelimit.backends.redis_backend.RedisClusterBackend` |
| `mongodb`     | `django_smart_ratelimit.backends.mongodb.MongoDBBackend`         |
| `multi`       | `django_smart_ratelimit.backends.multi.MultiBackend`             |
| `database`    | `django_smart_ratelimit.backends.database.DatabaseBackend`       |
| `memcached`   | `django_smart_ratelimit.backends.memcached.MemcachedBackend`     |

You can register your own backend under a custom alias with
`django_smart_ratelimit.backends.factory.register_backend(name, backend_class)`.

## Available Backends

### Redis Backend

**Alias**: `redis` &nbsp; **Class**: `django_smart_ratelimit.backends.redis_backend.RedisBackend`

The most robust backend for distributed systems. Uses Lua scripts for atomic operations.

- Pros: fast, distributed, atomic.
- Cons: external dependency. Install with `pip install django-smart-ratelimit[redis]`.

Connection options are read from `RATELIMIT_REDIS`, which accepts either
host/port/db keys or a single `url`:

```python
# settings.py
RATELIMIT_BACKEND = "redis"

RATELIMIT_REDIS = {
    "host": "localhost",
    "port": 6379,
    "db": 0,
}

# ...or, equivalently, a connection URL:
RATELIMIT_REDIS = {"url": "redis://localhost:6379/0"}
```

A Redis backend can also be given its own connection, as a multi backend
child's `options` or in `RATELIMIT_BACKEND_CONFIG`. Until 5.0 the only
connection setting it reads there is `url`: `host`, `port`, `db` and `password`
passed that way are ignored (the backend connects to `RATELIMIT_REDIS` and logs
a warning once). 5.0 will use them.

### Async Redis Backend

**Alias**: `async_redis` &nbsp; **Class**: `django_smart_ratelimit.backends.redis_backend.AsyncRedisBackend`

The asynchronous version of the Redis backend, designed for use with `async` views.
When `RATELIMIT_BACKEND = "redis"`, async views automatically use `AsyncRedisBackend`.

- Requirements: `redis-py` >= 4.2.0.
- Pros: non-blocking IO, high performance for async apps.

### Redis Cluster Backend

**Alias**: `redis_cluster` &nbsp; **Class**: `django_smart_ratelimit.backends.redis_backend.RedisClusterBackend`

Targets a [Redis Cluster](https://redis.io/docs/management/scaling/). The
rate-limiting Lua scripts are each single-key, so every operation hashes to one
slot and runs correctly on a cluster — only the client construction differs.
Configure it with a seed node, a list of `startup_nodes`, or a URL:

```python
# settings.py
RATELIMIT_BACKEND = "redis_cluster"
RATELIMIT_REDIS = {
    "startup_nodes": [
        {"host": "10.0.0.1", "port": 7000},
        {"host": "10.0.0.2", "port": 7000},
    ],
    # ...or a single seed node the cluster is discovered from:
    # "host": "10.0.0.1", "port": 7000,
    # ...or a URL:
    # "url": "redis://10.0.0.1:7000/0",
}
```

- Requirements: `redis-py` >= 4.1 (bundles `redis.cluster.RedisCluster`).
- Pros: horizontal scale and high availability across many nodes.
- Note: cluster mode has no logical databases, so a `db` in `RATELIMIT_REDIS` is
  ignored. Custom clients can be supplied by subclassing and overriding
  `init_client()`.

### MongoDB Backend

**Alias**: `mongodb` &nbsp; **Class**: `django_smart_ratelimit.backends.mongodb.MongoDBBackend`

Uses MongoDB Time-To-Live (TTL) collections.

- Pros: distributed, automatic cleanup via TTL.
- Cons: slower than Redis. Requires `pymongo` (`pip install django-smart-ratelimit[mongodb]`).

`token_bucket` runs as one atomic update per request, which needs MongoDB 4.2
or later. A server that refuses that update (an older MongoDB, or a
MongoDB-compatible service without update pipelines) makes the backend log a
warning and count `token_bucket` in windows, as before 4.15, whatever
`RATELIMIT_FAIL_OPEN` says; it tries the update again a minute later.

Connection options are read from `RATELIMIT_MONGODB`:

```python
# settings.py
RATELIMIT_BACKEND = "mongodb"

RATELIMIT_MONGODB = {
    "host": "localhost",
    "port": 27017,
    "database": "ratelimit",
}
```

#### An exact sliding window

By default the sliding window writes one document per request and then counts
them, so requests arriving at the same moment can miss each other and a few too
many get in. `atomic_sliding_window` keeps a key's window in one document and
updates it in one atomic step:

```python
RATELIMIT_MONGODB = {
    "host": "localhost",
    "atomic_sliding_window": True,
}
```

It needs MongoDB 4.2 or later, and no replica set. The document holds a
timestamp for each request in the window and is rewritten on every request, so
prefer the default for limits in the many thousands. Windows start empty when
you switch.

### Database Backend

**Alias**: `database` &nbsp; **Class**: `django_smart_ratelimit.backends.database.DatabaseBackend`

Stores rate limit state in your Django database. This is the only built-in
backend with native leaky-bucket support.

- Pros: no extra infrastructure, works with your existing database.
- Cons: higher per-request overhead than Redis.

### Memcached Backend

**Alias**: `memcached` &nbsp; **Class**: `django_smart_ratelimit.backends.memcached.MemcachedBackend`

Uses Memcached's atomic `add`/`incr` for **clock-aligned fixed-window** counting.
A good fit if you already run Memcached and want distributed limiting without
adding Redis. Requires the optional `pymemcache` dependency
(`pip install django-smart-ratelimit[memcached]`).

```python
# settings.py
RATELIMIT_BACKEND = "memcached"
RATELIMIT_MEMCACHED = {
    "HOST": "127.0.0.1",
    "PORT": 11211,
    # ...or several nodes (consistent-hashed via pymemcache.HashClient):
    # "SERVERS": ["10.0.0.1:11211", "10.0.0.2:11211"],
    "CONNECT_TIMEOUT": 1,
    "TIMEOUT": 1,
    # Optional: cap on pooled connections per server (default: unbounded).
    # The backend uses pymemcache's thread-safe pooled clients.
    # "MAX_POOL_SIZE": 32,
}
```

The backend uses pymemcache's thread-safe pooled clients. The pool is
unbounded by default, and in practice the server's thread count bounds it;
`MAX_POOL_SIZE` caps it, and a request beyond the cap fails (pymemcache raises
"Too many objects") and is handled by `RATELIMIT_FAIL_OPEN` like any other
backend error.

- Pros: simple, fast, distributed; reuses an existing Memcached.
- Cons: **fixed-window only** — Memcached has no server-side scripting, so
  `sliding_window`, `token_bucket`, and `leaky_bucket` degrade to fixed-window
  counting. Memcached can also evict keys under memory pressure (a limit may
  reset early). Use Redis or the database backend if you need sliding windows or
  bucket algorithms.

### Memory Backend

**Alias**: `memory` &nbsp; **Class**: `django_smart_ratelimit.backends.memory.MemoryBackend`

Local memory (dict) storage. This is the default when `RATELIMIT_BACKEND` is unset.

- Pros: fastest, zero setup.
- Cons: not distributed (limits are per-process), data lost on restart.

Tuning options:

```python
# settings.py
RATELIMIT_MEMORY_MAX_KEYS = 10000        # default
RATELIMIT_MEMORY_CLEANUP_INTERVAL = 300  # seconds, default
```

At `RATELIMIT_MEMORY_MAX_KEYS`, expired entries are dropped first, then the
least recently used ones. Dropping an entry that is still counting restarts
its count, so a client that creates many keys (for example one per username it
tries) can reset its own; the backend logs a warning, at most once per cleanup
interval, when that happens. Size the limit above your number of active keys.

### Multi Backend

**Alias**: `multi` &nbsp; **Class**: `django_smart_ratelimit.backends.multi.MultiBackend`

A wrapper that writes to multiple backends or fails over between them. It is
selected automatically when `RATELIMIT_MULTI_BACKENDS` (or `RATELIMIT_BACKENDS`)
is configured.

Each entry needs a `type` (the backend alias) and may supply `options` (alias
`config`) and a `name`. The strategy is either `first_healthy` or `round_robin`.

```python
# settings.py
RATELIMIT_MULTI_BACKENDS = [
    {"name": "primary", "type": "redis", "options": {"url": "redis://localhost:6379/0"}},
    {"name": "fallback", "type": "memory", "options": {}},
]
RATELIMIT_MULTI_BACKEND_STRATEGY = "first_healthy"  # default
```

Give a Redis child its server as a `url`. Until 5.0, `host`, `port`, `db` and
`password` in a child's `options` are ignored and every Redis child connects to
`RATELIMIT_REDIS` (the backend logs a warning); 5.0 will use them.

A child that fails hands the request to the next one. `RATELIMIT_FAIL_OPEN`
applies only once every child has failed.
`token_bucket` runs on the first child that supports it.

## Backend Names as Enums

Backend aliases above are plain strings. If you prefer the enums used for keys
and algorithms, those live in `django_smart_ratelimit.enums` (see the
configuration docs); backend selection itself accepts the alias strings shown
here. For algorithm selection, `RATELIMIT_ALGORITHM` accepts both the string
and the enum value:

```python
from django_smart_ratelimit.enums import Algorithm

# Equivalent:
RATELIMIT_ALGORITHM = "sliding_window"
RATELIMIT_ALGORITHM = Algorithm.SLIDING_WINDOW
```

Note that `leaky_bucket` (`Algorithm.LEAKY_BUCKET`) via the decorator requires a
backend with native leaky-bucket support (the `database` backend). On other
backends it warns and falls back to standard window limiting.

## Backend API

All backends inherit from `BaseBackend` (`django_smart_ratelimit.backends.base.BaseBackend`):

- `hit(key, period, limit, cost=1)`: records a request of `cost` units only if it
  fits under `limit`, and returns a `HitResult` with `allowed`, `count` (when
  rejected: the requests already in the window plus `cost`) and `remaining`. The
  decorator, middleware and DRF throttles call it, so a rejected request is not
  recorded and a client that keeps retrying while blocked is let back in when
  the window clears. `ahit()` is the async form.
- `incr(key, period)`: records a request unconditionally and returns the count.
- `refund(key, period, cost=1, charged_at=None)`: gives back what `hit()` recorded
  and returns whether it did. `charged_at` is when it was recorded; a charge
  whose window has ended gets no refund. `arefund()` is the async form.
- `check_rate_limit(key, limit, period)`: returns a `(allowed, metadata)` tuple,
  where `allowed` is a `bool` and `metadata` is a dict (e.g. `count`, `remaining`).
  It uses `hit()`.
- `health_check()`: returns a dict with connectivity information.

### Writing a backend

Subclass `BaseBackend` and implement `incr`, `reset`, `get_count` and
`get_reset_time`. Also implement `hit` so that a rejected request is not
recorded, ideally in one atomic step (a Lua script, a transaction or a lock):

```python
from django_smart_ratelimit.backends.base import BaseBackend, HitResult


class MyBackend(BaseBackend):
    def hit(self, key, period, limit, cost=1):
        with self._lock:  # however your store makes this atomic
            current = self._count_in_window(key, period)
            if current + cost > limit:
                return HitResult(False, current + cost, 0)
            self._record(key, period, cost)
            return HitResult(True, current + cost, limit - current - cost)
```

A backend without its own `hit` keeps working: the default calls `incr` (once
per unit of cost), which records rejected requests too, as before. The
`django_smart_ratelimit` logger warns once per backend class when that
happens.

For `charge_if`, implement `refund`. For `algorithm="token_bucket"`, implement `token_bucket_check` (atomically) and
`token_bucket_info`. Without them, a backend that implements `get` and `set`
gets a generic bucket kept with those, which is not atomic across processes;
a backend with neither counts token-bucket views in windows.
