# Configuration

This page provides a complete reference of all Django Smart Ratelimit settings.

## Core Settings

```python
# Enable/disable rate limiting globally (default: True)
RATELIMIT_ENABLE = True

# Default algorithm for rate limiting (default: 'sliding_window')
# Options: 'sliding_window', 'sliding_window_counter', 'fixed_window',
# 'token_bucket', 'gcra', 'leaky_bucket'
RATELIMIT_ALGORITHM = 'sliding_window'

# RATELIMIT_ALGORITHM also accepts the Algorithm enum (StrEnum), which is
# interchangeable with the equivalent string:
#
#   from django_smart_ratelimit.enums import Algorithm
#   RATELIMIT_ALGORITHM = Algorithm.TOKEN_BUCKET
#
# Algorithm.SLIDING_WINDOW == 'sliding_window', Algorithm.FIXED_WINDOW == 'fixed_window',
# Algorithm.TOKEN_BUCKET == 'token_bucket', Algorithm.LEAKY_BUCKET == 'leaky_bucket'.

# Default rate limit when not specified in decorator (default: '100/m')
RATELIMIT_DEFAULT_LIMIT = '100/m'

# Key prefix for all rate limit cache keys (default: 'ratelimit:')
RATELIMIT_KEY_PREFIX = 'ratelimit:'
```

## Key Selection

Anywhere a key string is accepted (for example the `key` argument of the
`rate_limit` decorator), you can pass either the raw string or the `RateLimitKey`
enum (a StrEnum), which is interchangeable with its string value:

```python
from django_smart_ratelimit.enums import RateLimitKey

# Complete keys, usable directly:
#   RateLimitKey.IP         == 'ip'
#   RateLimitKey.USER       == 'user'
#   RateLimitKey.USER_OR_IP == 'user_or_ip'

# HEADER and PARAM are prefixes: combine them with a sub-value that names the
# header or query parameter to key on.
key = f"{RateLimitKey.HEADER}:X-Api-Key"  # -> 'header:X-Api-Key'
key = f"{RateLimitKey.PARAM}:tenant"      # -> 'param:tenant'
```

## Backend Configuration

`RATELIMIT_BACKEND` accepts one of the short names `"redis"`, `"memory"`,
`"mongodb"`, `"database"`, `"multi"`, or a dotted path to a backend class. When
`RATELIMIT_BACKEND` is unset, the in-memory backend is used by default.

### Redis (Recommended)

```python
RATELIMIT_BACKEND = 'redis'
RATELIMIT_REDIS = {
    'host': 'localhost',
    'port': 6379,
    'db': 0,
}
```

Alternatively, supply a connection URL via the `url` key instead of
`host`/`port`/`db`:

```python
RATELIMIT_BACKEND = 'redis'
RATELIMIT_REDIS = {
    'url': 'redis://localhost:6379/0',
}
```

> **Async Support**: When using `RATELIMIT_BACKEND = 'redis'`, the library automatically uses `AsyncRedisBackend` for asynchronous views (`async def`). No separate configuration is required.

### MongoDB

```python
RATELIMIT_BACKEND = 'mongodb'
RATELIMIT_MONGODB = {
    'uri': 'mongodb://localhost:27017',
    'database': 'ratelimit',
    'collection': 'ratelimits',
}
```

### Memory Backend

```python
RATELIMIT_BACKEND = 'memory'

# Maximum number of keys to store (default: 10000)
RATELIMIT_MEMORY_MAX_KEYS = 10000

# Cleanup interval in seconds (default: 300)
RATELIMIT_MEMORY_CLEANUP_INTERVAL = 300
```

> **Note**: The memory backend stores data in process memory and does not share state across workers. Best for development or single-process deployments.

### Multi-Backend with Failover

```python
RATELIMIT_BACKENDS = [
    {
        'name': 'primary_redis',
        'backend': 'redis',
        'config': {'url': 'redis://redis-primary.example.com:6379/0'}
    },
    {
        'name': 'fallback_memory',
        'backend': 'memory',
        'config': {}
    }
]

# Strategy for selecting backend (default: 'first_healthy')
RATELIMIT_MULTI_BACKEND_STRATEGY = 'first_healthy'
```

Give a Redis backend its server as a `url`. Until 5.0 it ignores `host`, `port`,
`db` and `password` in its `config` (it connects to `RATELIMIT_REDIS` and logs a
warning); 5.0 will use them.

## Window Alignment Configuration

Controls how time windows are calculated for rate limiting.

```python
# Align windows to clock boundaries (default: True)
RATELIMIT_ALIGN_WINDOW_TO_CLOCK = True
```

Not every backend honours it: with `fixed_window`, the Redis and Memcached
backends follow the setting, the memory backend always starts a window at a
key's first request, and the database and MongoDB backends always align to the
clock. See [Algorithms](algorithms.md#window-alignment).

### Clock-Aligned Windows (Default)

When `RATELIMIT_ALIGN_WINDOW_TO_CLOCK = True`:

- A `60/m` rate limit window starts at `:00` seconds (e.g., 12:00:00, 12:01:00)
- All users share the same window boundaries
- `X-RateLimit-Reset` headers show predictable clock-aligned times
- **Best for**: Most use cases, predictable reset times, consistent user experience

### First-Request-Aligned Windows

When `RATELIMIT_ALIGN_WINDOW_TO_CLOCK = False`:

- A `60/m` rate limit window starts when each user's first request arrives
- Each user has independent window boundaries
- `X-RateLimit-Reset` headers show the time since first request
- **Best for**: APIs where you want users to get their full quota regardless of when they start

### Example

With a `5/m` limit and clock alignment enabled:

- User A's first request at 12:00:30 → window is 12:00:00-12:01:00 (30s remaining)
- User B's first request at 12:00:45 → same window 12:00:00-12:01:00 (15s remaining)

With clock alignment disabled:

- User A's first request at 12:00:30 → window is 12:00:30-12:01:30 (60s remaining)
- User B's first request at 12:00:45 → window is 12:00:45-12:01:45 (60s remaining)

## Client IP and Proxy Trust

The `"ip"` / `"user_or_ip"` keys and the CIDR allow/deny lists derive the client
IP from request headers. Forwarded headers (`X-Forwarded-For`, `CF-Connecting-IP`,
`X-Real-IP`) are client-controlled and spoofable unless a trusted proxy overwrites
them, so two settings (added in v3.1.0) control how much they are trusted:

```python
# A list of IP/CIDR strings identifying your reverse proxies / load balancers.
# When set, forwarded headers are honored ONLY for requests arriving from one of
# these proxies, and the real client is the right-most non-trusted entry of the
# X-Forwarded-For chain. This is the secure, recommended configuration.
RATELIMIT_TRUSTED_PROXIES = ['10.0.0.0/8']

# Master switch (default True). Set False to ignore forwarded headers entirely
# and always use REMOTE_ADDR (useful when the app is never behind a proxy).
RATELIMIT_TRUST_FORWARDED_HEADERS = True
```

Defaults are backward compatible: when neither setting is configured, the first
present forwarded header is trusted (the historical behavior).
`manage.py check --deploy` then reports `django_smart_ratelimit.W001` (plain
`manage.py check` does not); setting either option (to any value) silences it,
or list it in `SILENCED_SYSTEM_CHECKS`. See the deployment guide for the
security rationale.

### Standard `RateLimit` headers

```python
RATELIMIT_STANDARD_HEADERS = True  # default: False
```

Responses then carry the headers of the IETF draft as well as `X-RateLimit-*`:

```http
RateLimit-Policy: "default";q=100;w=60
RateLimit: "default";a=42;w=17
```

The policy allows `q` requests per `w` seconds. Right now `a` requests are left,
to last for the next `w` seconds. With `token_bucket`, `a` is the number of
tokens, which can be more than `q` when `bucket_size` is larger than the rate,
and `w` is the time until the bucket is full, or until the next token when it is
empty (on a `429`, the same wait as `Retry-After`).

The headers describe the same limit as the `X-RateLimit-*` headers beside them.
They are left off redirects, as the draft asks, and off deny-list rejections,
which have no limit to describe. DRF throttles send no such headers;
[django-modern-rest](dmr.md) has its own setting.

This follows `draft-ietf-httpapi-ratelimit-headers-12`. It is not a finished
standard: earlier drafts used other parameter names (`r` and `t`), and the syntax
here will follow the draft if it changes again.

### IP network masks

By default every client address has its own counter. A client given a whole
IPv6 network (usually a /64, often a /56 or /48) can then send each request
from a new address and never be limited. Two settings (added in 4.15.0) make
the clients of one network share a counter:

```python
# Prefix length for IPv4 addresses, 0-32 (default: 32, every address apart)
RATELIMIT_IPV4_MASK = 32

# Prefix length for IPv6 addresses, 0-128 (default: 128, every address apart)
RATELIMIT_IPV6_MASK = 64
```

The network address replaces the client address in the key, as in
django-ratelimit: with `RATELIMIT_IPV6_MASK = 64`, `2001:db8:1:2::1` and
`2001:db8:1:2:aaaa::3` are both counted as `ip:2001:db8:1:2::`. This applies to
every key made from the client IP: `key="ip"`, the anonymous side of `"user"`
and `"user_or_ip"`, the middleware's default key, the DRF throttles' default
identity, and the built-in key functions that fall back to the IP. An IPv4
client seen as an IPv4-mapped IPv6 address (`::ffff:203.0.113.7`, on a
dual-stack socket) gets the IPv4 mask. The CIDR allow and deny lists and
`is_exempt_request()` still match the client's own address.

With the defaults the keys are exactly what they were before 4.15. Changing a
mask changes the keys of the clients it covers, so their counts start again
once. The values must be integers in range; anything else raises
`ImproperlyConfigured`. 5.0 may change the IPv6 default to 64.

## Circuit Breaker Configuration

Protects your application when backends are unhealthy.

The breaker in front of storage is used by the Redis backends only (`redis`,
`async_redis` and `redis_cluster`). The memory, database, MongoDB, Memcached and
multi backends do not consult it; their errors go straight to
`RATELIMIT_FAIL_OPEN`. Each backend instance keeps its own breaker in process
memory: `RATELIMIT_CIRCUIT_BREAKER_STORAGE = "redis"` applies to breakers
created with the `@circuit_breaker` decorator, not to the backend breakers.

```python
# settings.py
RATELIMIT_CIRCUIT_BREAKER = {
    'failure_threshold': 5,        # Open circuit after 5 failures
    'recovery_timeout': 60,        # Wait 60 seconds before testing recovery
    'reset_timeout': 300,          # Reset after 5 minutes of success
    'half_open_max_calls': 1,      # Test with 1 call in half-open state
}

# Storage for @circuit_breaker decorator state (default: 'memory')
RATELIMIT_CIRCUIT_BREAKER_STORAGE = 'memory'

# Redis URL for distributed circuit breaker state (optional)
RATELIMIT_CIRCUIT_BREAKER_REDIS_URL = 'redis://localhost:6379/1'
```

## Health Check Configuration

```python
# How often to check backend health in seconds (default: 30)
RATELIMIT_HEALTH_CHECK_INTERVAL = 30

# Timeout for health check operations in seconds (default: 5)
RATELIMIT_HEALTH_CHECK_TIMEOUT = 5
```

## Error Handling Configuration

```python
# Fail open on backend errors (default: False)
# If True, requests are allowed when the backend fails
RATELIMIT_FAIL_OPEN = True

# Custom exception handler for backend errors when not failing open
# Path to a function that takes (request, exception) and returns an HttpResponse
RATELIMIT_EXCEPTION_HANDLER = 'myproject.utils.custom_ratelimit_handler'
```

## Performance & Metrics

```python
# Enable metrics collection (default: False)
RATELIMIT_COLLECT_METRICS = True
```

## Middleware Configuration

```python
# Configure middleware behavior
RATELIMIT_MIDDLEWARE = {
    'DEFAULT_RATE': '100/m',
    'SKIP_PATHS': ['/health/', '/metrics/'],  # paths the middleware never limits
}

# Enable/disable rate limiting globally (the middleware honors this, NOT a
# per-middleware "enabled" key):
RATELIMIT_ENABLE = True
```

> The middleware reads `SKIP_PATHS` (not `excluded_paths`) and the top-level
> `RATELIMIT_ENABLE` setting (not a `'enabled'` key inside `RATELIMIT_MIDDLEWARE`).

## Advanced feature settings (v4.x)

These are all opt-in and default to off. Each links to a dedicated guide.

| Setting | Default | Purpose |
| --- | --- | --- |
| `RATELIMIT_USE_DYNAMIC_RULES` | `False` | Enable database-backed [dynamic rules](dynamic_rules.md). |
| `RATELIMIT_RULE_CACHE_TIMEOUT` | `60` | Seconds to cache dynamic rules before reloading. |
| `RATELIMIT_USE_USER_TIERS` | `False` | Enable [user tiers / overrides](user_tiers.md) in the middleware and decorator. |
| `RATELIMIT_LOG_EVENTS` | `False` | Record a `RateLimitEvent` per decision for [analytics](analytics.md). |
| `RATELIMIT_GEOIP_PATH` | `None` | Path to a GeoLite2/GeoIP2 `.mmdb` for [geographic limiting](geographic.md). |
| `RATELIMIT_ALERT_THRESHOLD` | unset | Min blocked requests before an [offender alert](analytics.md) fires. |
| `RATELIMIT_ALERT_EMAILS` | unset | Recipient list for offender email alerts. |
| `RATELIMIT_ALERT_WEBHOOK` | unset | Webhook URL for offender alerts (POSTed JSON). |
| `RATELIMIT_STATSD` | `{}` | StatsD exporter config (`ENABLED`/`HOST`/`PORT`/`PREFIX`); see [Observability](observability.md). |

```python
# settings.py — example: dynamic rules + user tiers + event logging
RATELIMIT_USE_DYNAMIC_RULES = True
RATELIMIT_RULE_CACHE_TIMEOUT = 60
RATELIMIT_USE_USER_TIERS = True
RATELIMIT_LOG_EVENTS = True

# Geographic limiting
RATELIMIT_GEOIP_PATH = "/var/lib/GeoIP/GeoLite2-City.mmdb"

# Offender alerting (run `manage.py ratelimit_alerts` from cron)
RATELIMIT_ALERT_THRESHOLD = 500
RATELIMIT_ALERT_EMAILS = ["secops@example.com"]
RATELIMIT_ALERT_WEBHOOK = "https://hooks.example.com/ratelimit"

# StatsD / DogStatsD metrics
RATELIMIT_STATSD = {"ENABLED": True, "HOST": "127.0.0.1", "PORT": 8125}
```

## Custom Configuration

You can add custom configuration values using the `RATELIMIT_CONFIG_` prefix:

```python
# These become accessible as config.custom_configs['mykey']
RATELIMIT_CONFIG_MYKEY = 'custom_value'
RATELIMIT_CONFIG_API_TIER = 'premium'
```
