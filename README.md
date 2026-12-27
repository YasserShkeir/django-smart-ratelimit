# Django Smart Ratelimit

[![CI](https://github.com/YasserShkeir/django-smart-ratelimit/workflows/CI/badge.svg)](https://github.com/YasserShkeir/django-smart-ratelimit/actions)
[![PyPI version](https://img.shields.io/pypi/v/django-smart-ratelimit.svg)](https://pypi.org/project/django-smart-ratelimit/)
[![Downloads](https://img.shields.io/pypi/dm/django-smart-ratelimit.svg)](https://pypi.org/project/django-smart-ratelimit/)
[![Python Versions](https://img.shields.io/pypi/pyversions/django-smart-ratelimit.svg)](https://pypi.org/project/django-smart-ratelimit/)
[![Django Versions](https://img.shields.io/badge/django-3.2%20%7C%204.2%20%7C%205.x%20%7C%206.x-blue.svg)](https://pypi.org/project/django-smart-ratelimit/)
[![License](https://img.shields.io/pypi/l/django-smart-ratelimit.svg)](https://github.com/YasserShkeir/django-smart-ratelimit/blob/main/LICENSE)

A high-performance rate limiting library for Django. Protects your APIs from abuse with atomic Redis operations, multiple algorithms, circuit breaking, and full async support -- optimized for distributed systems.

## Key Features

- **Sync and Async** -- Dual-mode support with native `@ratelimit` and `@aratelimit` decorators
- **Enterprise Reliability** -- Built-in circuit breaker, automatic failover, and fail-open strategies
- **Multiple Algorithms** -- Token bucket, GCRA, sliding window (exact or two-counter), fixed window, and leaky bucket
- **Flexible Backends** -- Redis (recommended), async Redis, in-memory, MongoDB, Memcached, Django ORM (database), or custom backends
- **Precise Control** -- Rate limit by IP, user, header, or any custom callable
- **Shadow Mode** -- Evaluate and log decisions without enforcing them for safe, zero-risk rollouts ([docs](https://django-smart-ratelimit.readthedocs.io/en/latest/decorator/))
- **Cost-Based (Weighted) Limiting** -- Charge expensive requests more of the budget via a per-request `cost` ([docs](https://django-smart-ratelimit.readthedocs.io/en/latest/decorator/))
- **Count Only What Matters** -- `charge_if` gives a request back after the fact, so that only failed logins or only successful calls count ([docs](https://django-smart-ratelimit.readthedocs.io/en/latest/decorator/#count-only-some-requests))
- **WebSockets** -- Limit connections and messages in Django Channels or any ASGI app ([docs](https://django-smart-ratelimit.readthedocs.io/en/latest/websockets/))
- **CIDR Allow/Deny Lists** -- IPv4/IPv6 allowlists and denylists from inline CIDRs, files, or URL feeds ([docs](https://django-smart-ratelimit.readthedocs.io/en/latest/configuration/))
- **DRF Throttle Adapter** -- Drop-in `BaseThrottle` classes for Django REST Framework ([docs](https://django-smart-ratelimit.readthedocs.io/en/latest/drf/))
- **django-modern-rest Throttles** -- `SmartSyncThrottle` / `SmartAsyncThrottle` for django-modern-rest controllers ([docs](https://django-smart-ratelimit.readthedocs.io/en/latest/dmr/))
- **Observability** -- Prometheus `/metrics`, OpenTelemetry spans and metrics, and a JSON log formatter ([docs](https://django-smart-ratelimit.readthedocs.io/en/latest/observability/))
- **Type-Safe Enums** -- Optional `Algorithm` and `RateLimitKey` enums for autocomplete and typo-proof config
- **Configurable Proxy Trust** -- `RATELIMIT_TRUSTED_PROXIES` for spoof-resistant client IP extraction behind load balancers (new in v3.1)
- **Adaptive Rate Limiting** -- Dynamic limits based on CPU, memory, latency, time-of-day, and custom load indicators
- **Dynamic Rules** -- Define and change limits at runtime from the Django admin, no redeploy ([docs](https://django-smart-ratelimit.readthedocs.io/en/latest/dynamic_rules/))
- **User-Aware Limiting** -- Per-user tiers, Django-group mapping, temporary overrides, and API-key tiers ([docs](https://django-smart-ratelimit.readthedocs.io/en/latest/user_tiers/))
- **Analytics & Alerting** -- Event logging, a staff dashboard, offender reports, and email/webhook alerts ([docs](https://django-smart-ratelimit.readthedocs.io/en/latest/analytics/))
- **Geographic & Multi-Tenant** -- Per-country rates and per-tenant quotas ([geo](https://django-smart-ratelimit.readthedocs.io/en/latest/geographic/), [tenants](https://django-smart-ratelimit.readthedocs.io/en/latest/multi_tenant/))
- **GraphQL** -- Graphene middleware and a Strawberry extension with query-complexity weighting ([docs](https://django-smart-ratelimit.readthedocs.io/en/latest/graphql/))

## Quick Start

### Installation

```bash
pip install django-smart-ratelimit[redis]
```

### Basic Usage

```python
from django_smart_ratelimit import ratelimit

@ratelimit(key='ip', rate='5/m', block=True)
def login_view(request):
    return authenticate(request)
```

Keys and algorithms accept plain strings, or the `RateLimitKey` and `Algorithm`
enums if you prefer autocomplete and a typo-proof contract. The two are
interchangeable:

```python
from django_smart_ratelimit import ratelimit
from django_smart_ratelimit.enums import Algorithm, RateLimitKey

@ratelimit(key=RateLimitKey.USER_OR_IP, rate='5/m', algorithm=Algorithm.TOKEN_BUCKET)
def login_view(request):
    return authenticate(request)
```

### Async Support

```python
from django_smart_ratelimit import aratelimit

@aratelimit(key='user', rate='100/h', block=True)
async def api_view(request):
    return await process(request)
```

### Class-Based Views

Apply the decorator to a method with Django's `method_decorator`:

```python
from django.utils.decorators import method_decorator
from django.views import View

from django_smart_ratelimit import ratelimit


class LoginView(View):
    @method_decorator(ratelimit(key='ip', rate='5/m', block=True))
    def post(self, request):
        return authenticate(request)
```

## Configuration

Add to your Django settings:

```python
RATELIMIT_BACKEND = 'redis'
RATELIMIT_REDIS = {'host': 'localhost', 'port': 6379, 'db': 0}
# Or point at a Redis URL instead of host/port:
# RATELIMIT_REDIS = {'url': 'redis://localhost:6379/0'}

# Optional: write the library's log records as JSON lines
LOGGING = {
    'version': 1,
    'formatters': {
        'json': {'()': 'django_smart_ratelimit.logging.JSONFormatter'},
    },
    'handlers': {
        'console': {'class': 'logging.StreamHandler', 'formatter': 'json'},
    },
    'loggers': {
        'django_smart_ratelimit': {'handlers': ['console'], 'level': 'INFO'},
    },
}

# Optional: enable Prometheus metrics
RATELIMIT_PROMETHEUS = {
    'ENABLED': True,
}
```

If `RATELIMIT_BACKEND` is unset, the in-memory backend is used by default.

## Documentation

Full documentation is hosted on Read the Docs:

| Topic | Description |
| :--- | :--- |
| [Full Documentation](https://django-smart-ratelimit.readthedocs.io/en/latest/) | Start here for the complete guide |
| [Installation](https://django-smart-ratelimit.readthedocs.io/en/latest/installation/) | Optional extras: Redis, MongoDB, DRF, Prometheus, OpenTelemetry |
| [Decorator API](https://django-smart-ratelimit.readthedocs.io/en/latest/decorator/) | Every argument, including shadow mode and cost-based limiting |
| [Migration Guide](https://django-smart-ratelimit.readthedocs.io/en/latest/migration/) | Steps for upgrading from `django-ratelimit` |
| [Algorithms](https://django-smart-ratelimit.readthedocs.io/en/latest/algorithms/) | Deep dive into token bucket, sliding window, and more |
| [Backends](https://django-smart-ratelimit.readthedocs.io/en/latest/backends/) | Redis, async Redis, memory, MongoDB, and the Django ORM database backend |
| [Configuration](https://django-smart-ratelimit.readthedocs.io/en/latest/configuration/) | Advanced settings, CIDR lists, proxy trust, and circuit breakers |
| [Dynamic Rules](https://django-smart-ratelimit.readthedocs.io/en/latest/dynamic_rules/) | Runtime, admin-editable rate-limit rules |
| [User Tiers](https://django-smart-ratelimit.readthedocs.io/en/latest/user_tiers/) | Tiers, groups, per-user overrides, and API-key tiers |
| [Analytics](https://django-smart-ratelimit.readthedocs.io/en/latest/analytics/) | Event logging, dashboard, offender reports, and alerting |
| [Geographic](https://django-smart-ratelimit.readthedocs.io/en/latest/geographic/) / [Multi-Tenant](https://django-smart-ratelimit.readthedocs.io/en/latest/multi_tenant/) / [GraphQL](https://django-smart-ratelimit.readthedocs.io/en/latest/graphql/) | Per-country, per-tenant, and GraphQL limiting |
| [Deployment](https://django-smart-ratelimit.readthedocs.io/en/latest/deployment/) | Running in production behind proxies and load balancers |
| [Design Philosophy](https://django-smart-ratelimit.readthedocs.io/en/latest/design/) | Architecture decisions and comparison with alternatives |

## Compatibility

| | Supported Versions |
| :--- | :--- |
| Python | 3.9, 3.10, 3.11, 3.12, 3.13, 3.14, 3.15 |
| Django | 3.2, 4.2, 5.0, 5.1, 5.2, 6.0, 6.1 |

## Contributing

Contributions are welcome. Please see [CONTRIBUTING.md](CONTRIBUTING.md) for details on how to submit pull requests, report issues, and set up your development environment.

## Community and Support

- [GitHub Discussions](https://github.com/YasserShkeir/django-smart-ratelimit/discussions) -- Ask questions and share ideas
- [Issues](https://github.com/YasserShkeir/django-smart-ratelimit/issues) -- Report bugs
- [Changelog](CHANGELOG.md) -- Release history

## Sponsors

Django Smart Ratelimit is maintained in the open. If it has absorbed a traffic spike, kept an abusive client off your API, or saved you a production incident, consider funding the time that keeps it that way.

[![Sponsor on GitHub](https://img.shields.io/badge/Sponsor-GitHub%20Sponsors-ea4aaa.svg)](https://github.com/sponsors/YasserShkeir)

[GitHub Sponsors](https://github.com/sponsors/YasserShkeir) is the most direct route -- it charges a 0% platform fee, so the full amount reaches development.

Prefer a card checkout? Fixed Stripe tiers:

- **One-time** -- [$5](https://buy.stripe.com/6oUfZbgh17Km5xQ2HzcMM00), [$10](https://buy.stripe.com/bJe00d8Oz4ya8K21DvcMM01), [$25](https://buy.stripe.com/00wfZb5Cn7Km8K21DvcMM02), [$50](https://buy.stripe.com/aFa14h7Kv0hU1hAfulcMM03)
- **Monthly** -- [$5/mo](https://buy.stripe.com/8x2eV76Gr9Su1hAci9cMM04), [$15/mo](https://buy.stripe.com/28EeV7e8TaWy2lE5TLcMM05), [$50/mo](https://buy.stripe.com/bJe8wJ7Kvc0C7FY2HzcMM06)

See the [support page](https://django-smart-ratelimit.readthedocs.io/en/latest/support/) for corporate sponsorship and non-financial ways to help, or the [donate page](https://www.yasser-shkeir.com/donate) for every option in one place.

## License

This project is licensed under the MIT License. See the [LICENSE](LICENSE) file for details.
