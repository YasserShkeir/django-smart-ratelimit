# Installation

## Requirements

- Python 3.9 - 3.15
- Django 3.2 - 6.1 (each Django release on the Python versions it supports)
- Optional: Redis, recommended in production when several processes or hosts
  must share one count. The async Redis backend needs `redis-py` 4.2.0 or
  later; the `redis` extra allows 4.0, so upgrade it if you use async views.

The only hard dependencies are `Django>=3.2` and `asgiref>=3.6.0`. Everything else
(Redis, MongoDB, JWT, DRF, Prometheus, OpenTelemetry) is an optional extra.

## Basic Installation

Install using pip:

```bash
pip install django-smart-ratelimit
```

To install with Redis support (recommended):

```bash
pip install "django-smart-ratelimit[redis]"
```

### Optional Extras

Install only the backends and integrations you need:

| Extra | Installs | Use for |
| --- | --- | --- |
| `redis` | `redis`, `hiredis` | Redis backend (recommended for production) |
| `mongodb` | `pymongo` | MongoDB backend |
| `memcached` | `pymemcache` | Memcached backend (fixed-window) |
| `jwt` | `PyJWT` | JWT-based rate limit keys |
| `drf` | `djangorestframework` | DRF throttle adapter (new in v3.0.0) |
| `prometheus` | `prometheus-client` | Prometheus metrics |
| `opentelemetry` | `opentelemetry-api`, `opentelemetry-sdk` | OpenTelemetry tracing |
| `all` | all of the above | Install everything above |
| `geoip` | `geoip2` | Country lookup for [geographic limits](geographic.md) (not in `all`) |
| `graphql` | `graphene` | [GraphQL](graphql.md) middleware for Graphene (not in `all`) |
| `dmr` | `django-modern-rest` | [django-modern-rest](dmr.md) throttles; Python 3.11+, Django 5.0+ (not in `all`) |

```bash
# A single extra
pip install "django-smart-ratelimit[drf]"

# Several at once
pip install "django-smart-ratelimit[redis,prometheus]"

# Everything
pip install "django-smart-ratelimit[all]"
```

## Django Configuration

Add to `INSTALLED_APPS` in `settings.py`:

```python
INSTALLED_APPS = [
    # ...
    'django_smart_ratelimit',
]
```

## Middleware (optional)

The middleware is optional. Decorating views with `@rate_limit` (or using the
[DRF throttles](drf.md)) is enough on its own; add the middleware only when you
also want one limit applied to every request, or per path prefix, from
`RATELIMIT_MIDDLEWARE`.

The middleware counts requests in windows: `sliding_window` (the default) or
`fixed_window`, chosen with `RATELIMIT_ALGORITHM`. It does not run the
`token_bucket` or `leaky_bucket` algorithms; for those, use the decorator's
`algorithm=` argument on the views that need them.

To enable it, add it to `MIDDLEWARE` after `AuthenticationMiddleware`, so that
key functions which read `request.user` see the authenticated user:

```python
MIDDLEWARE = [
    'django.middleware.security.SecurityMiddleware',
    'django.contrib.sessions.middleware.SessionMiddleware',
    # ...
    'django.contrib.auth.middleware.AuthenticationMiddleware',
    'django_smart_ratelimit.middleware.RateLimitMiddleware',  # Add this
]
```

## Basic Settings

In your `settings.py`, configure the backend:

`RATELIMIT_BACKEND` accepts a short name (`"redis"`, `"memory"`, `"mongodb"`,
`"database"`, `"multi"`) or a dotted path to a backend class. When unset, the
in-memory backend is used.

```python
# Use Redis (recommended)
RATELIMIT_BACKEND = 'redis'
RATELIMIT_REDIS = {
    'host': 'localhost',
    'port': 6379,
    'db': 0,
}
# Alternatively, configure Redis with a URL:
# RATELIMIT_REDIS = {'url': 'redis://localhost:6379/0'}

# OR use the in-memory backend (development only)
# RATELIMIT_BACKEND = 'memory'
```

See [Configuration](configuration.md) for more advanced options including Database and Multi-backend setups.
