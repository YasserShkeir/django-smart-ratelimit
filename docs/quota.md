# Quota Management

Rate limiting controls a *short-term* request rate (e.g. "100/minute").
**Quotas** track *cumulative usage* over a long period that resets on a calendar
boundary — for example, "10,000 requests per month per API key". Usage is stored
in the database (the `Quota` model), so it survives restarts and is visible in
the Django admin. The limit comes from your code (`@quota` or `consume_quota`),
so the admin shows it read-only.

```python
from django_smart_ratelimit import quota

@quota(key="user", limit=10000, period="month")
def api_view(request):
    ...
```

When the quota is exhausted, further requests get a `429` until the period
resets, with the seconds left in `Retry-After`.

## Setup

Quotas use the database, so add the app and run migrations:

```python
INSTALLED_APPS = [..., "django_smart_ratelimit"]
```

```bash
python manage.py migrate
```

## Periods

| `period` | Resets at |
| --- | --- |
| `"day"` | midnight (start of the next day) |
| `"week"` | next Monday 00:00 |
| `"month"` | the 1st of next month 00:00 |
| `"year"` | next Jan 1 00:00 |
| `"30d"` / `7` (int) | a rolling N-day window from the period start |

Named periods are **calendar-aligned** — "month" means the quota resets on the
1st, matching how "10,000/month" is usually billed.

## Arguments

| Argument | Default | Description |
| --- | --- | --- |
| `key` | — | Quota key. Resolves like `@rate_limit`'s `key` (`"ip"`, `"user"`, a template, or a callable). |
| `limit` | — | Total units allowed per period. |
| `period` | `"month"` | See the table above. |
| `scope` | `""` | Namespaces independent quotas for the same key (e.g. `"exports"` vs `"uploads"`). |
| `cost` | `1` | Units charged per request — an int or `(request) -> int`. A value below 1 is charged as 1. |
| `block` | `True` | When `True`, an over-quota request gets a `429`; when `False`, it passes (usage is still tracked). |
| `response_callback` | `None` | Optional `(request) -> HttpResponse` for the over-quota response. |
| `charge_if` | `None` | Optional `(request, response) -> bool`. When it returns `False`, or the view raises, the charge is given back. See [Charge only for success](#charge-only-for-success). |

## Charge only for success

```python
@quota(key="user", limit=10000, period="month",
       charge_if=lambda request, response: response.status_code < 400)
def generate_report(request): ...
```

The request is charged when it arrives, so requests running at the same time
cannot overrun the quota together, and the charge is given back afterwards if
`charge_if` returns `False` or the view raises an exception. If `charge_if`
itself fails, the error is logged and the charge stays.

Failed requests are then free, so add a `@rate_limit` to the view if failing is
expensive for you.

When the real cost is known only at the end, charge an estimate and give back
the difference:

```python
from django_smart_ratelimit import consume_quota, refund_quota

allowed, info = consume_quota("user:42", limit=10000, period="month", cost=100)
if allowed:
    used = run_job()
    refund_quota("user:42", max(0, 100 - used), reset_at=info["reset_at"])
```

`reset_at` makes a refund that arrives in the next period do nothing. Usage never
drops below zero. `@quota` stores its keys with a `quota:` prefix
(`"quota:user:42"`), so use that form to refund a charge made by the decorator.

## Usage introspection

```python
from django_smart_ratelimit import get_quota_usage, consume_quota, reset_quota

# Inspect without consuming:
get_quota_usage("user:42")
# -> {"used": 8123, "limit": 10000, "remaining": 1877, "reset_at": ..., "period": "month"}

# Charge programmatically (e.g. from a background job):
allowed, info = consume_quota("user:42", limit=10000, period="month", cost=5)

# Clear a key's usage:
reset_quota("user:42")
```

## Examples

```python
from django_smart_ratelimit import get_api_key_key, quota
# Separate monthly quotas per scope for the same user.
@quota(key="user", limit=1000, period="month", scope="exports")
def export(request): ...

@quota(key="user", limit=50, period="day", scope="uploads")
def upload(request): ...

# Weight expensive requests.
# (get_api_key_key: one quota per X-API-Key header value.)
@quota(key=get_api_key_key, limit=100000, period="month",
       cost=lambda r: 10 if r.path.startswith("/heavy") else 1)
def api(request): ...

# Async views are supported.
@quota(key="user", limit=10000, period="month")
async def async_api(request): ...
```

Combine a quota with `@rate_limit` to enforce both a burst rate and a long-term
budget on the same endpoint.
