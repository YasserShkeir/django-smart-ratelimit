# Upgrading

Upgrade notes between major versions of django-smart-ratelimit, plus minor
releases that change how requests are counted. To move from
`django-ratelimit`, see [Migration](migration.md).

## v4.16 → v4.17.0

No code changes are needed, and keys are unchanged. One thing to check:
`algorithm="token_bucket"` with `backend="async_redis"` used to count in windows;
it now runs a real bucket, so `bucket_size` and `refill_rate` take effect. Its
bucket starts full, unless the `redis` backend already keeps one for the same
key, which it then shares.

## v4.15 → v4.16.0

No code changes are needed, and nothing is counted differently. One thing to
check: if you set `RATELIMIT_RESPONSE_HANDLER`, the middleware and `@aratelimit`
now use it too (they used to answer with plain text). In the middleware it runs
before any view, and `request.user` is only set if `AuthenticationMiddleware`
comes first.

## v4.14 → v4.15.0

No code changes are needed for most projects, and keys are unchanged with
default settings. Check these four things:

1. **`algorithm="token_bucket"` on the multi or MongoDB backend, or on a custom
   backend with `get`/`set` but no `token_bucket_check`.** These used to count
   in windows; now they run a real bucket, so `bucket_size` takes effect. The
   bucket is new and starts full: a client held to the window rate can make
   `bucket_size` requests right after the deploy. MongoDB needs 4.2 or later
   for it; an older server keeps counting in windows and logs a warning.
2. **A key function defined with `async def`.** On async views it now works
   (it used to limit nothing). On a sync view, or the middleware on a sync
   stack, the app now fails at startup with `ImproperlyConfigured`: use a
   regular function there, or make the view async.
3. **`RATELIMIT_IPV4_MASK` or `RATELIMIT_IPV6_MASK` left over from
   django-ratelimit.** This library ignored them before; now they apply. The
   keys of the affected clients change once (their counts start again), and
   each network shares one counter. Remove them to keep the old keys.
4. **Redis children given `host`/`port`/`db`/`password` in `options`.** They are
   still ignored (the server in `RATELIMIT_REDIS` is used), and a warning now
   says so. Pass a `url` instead; 5.0 will use these options.

## v4.13.0 → v4.13.1

A security and bug-fix release; upgrade as soon as you can if you use
`@aratelimit`. No settings change. Three things can behave differently:

1. **`@aratelimit` raises where it used to serve the request unlimited.** If
   its key function raises, or its rate string cannot be parsed (for example
   `"10/minutes"`), the request now fails with that error, as with
   `@rate_limit`. Before, it was served with no limit and only a log line.
   Check your logs for "Async rate limit config error" before upgrading: each
   one is a view that was not being limited. To exempt some requests, use
   `@rate_limit` with `skip_if`, which works on async views too.
2. **The multi backend with `RATELIMIT_FAIL_OPEN = True`** now fails over to
   the next backend when one is down, and lets requests through only when
   every backend has failed. Before, a dead first backend let everything
   through.
3. **MongoDB only:** a view's `algorithm="fixed_window"` no longer switches the
   whole backend. If your views relied on it, set
   `RATELIMIT_MONGODB = {..., "algorithm": "fixed_window"}`; otherwise they are
   counted in sliding windows, and their current counts start again once.

## v4.12 → v4.13.0

No code changes are required, but limits count differently, so check any limit
you tuned by hand against the old behaviour.

### Things to verify

1. **Rejected requests no longer count toward the window** (#99). Before, every
   rejected request was recorded too, so a client that kept retrying while
   blocked stayed blocked on a sliding window. Now it is let back in when the
   window clears. If you set a low limit because retries kept clients out
   longer, that effect is gone: lower the limit, or move to a longer period.
2. **Counts and `X-RateLimit-Remaining` cover admitted requests only.**
   Dashboards or alerts built on stored counts will show lower numbers for
   clients that get blocked.
3. **`Retry-After` and `X-RateLimit-Reset` on sliding windows** now give the
   moment the oldest recorded request leaves the window, so a client that waits
   that long gets in.
4. **`is_ratelimited(..., increment=False)`** returns `True` when the count
   equals the limit (before, it had to exceed it).
5. **Custom backends** that implement `incr()` but not `hit()` keep the old
   behaviour and log a warning once. Implement `hit()` to get the new one; see
   "Writing a backend" in [Backends](backends.md).
6. **Weighted DRF throttles** (`cost > 1`) admit a request only if its full
   cost fits under the limit.

Names that 4.13 deprecated still work and emit a `DeprecationWarning` when
used; they are removed in 5.0. The [changelog](https://github.com/YasserShkeir/django-smart-ratelimit/blob/main/CHANGELOG.md)
lists them.

---

## v3.x → v4.0.0

django-smart-ratelimit 4.0.0 is a consolidation release. Your `@rate_limit`,
`RateLimitMiddleware`, and DRF throttle call-sites keep working unchanged. The
breaking changes are limited to packaging metadata and two security-default
tightenings; review the short list below.

### TL;DR

```bash
pip install django-smart-ratelimit==4.0.0
```

For most projects, no code changes are required.

### Things to verify

1. **Invalid `RATELIMIT_TRUSTED_PROXIES` now fails secure.** If you set this
   setting, double-check the values parse as IP/CIDR strings. Previously a typo'd
   value silently reverted to trusting client-supplied `X-Forwarded-For`; now a
   request that does not arrive from a *valid* trusted proxy uses `REMOTE_ADDR`.
   This only affects deployments that already set (and mis-set) the option.
2. **Client-IP in logs and internal-request checks** now honors
   `RATELIMIT_TRUSTED_PROXIES`. If you relied on `is_internal_request` /
   `extract_user_identifier` reading the raw `X-Forwarded-For` regardless of proxy
   trust, configure `RATELIMIT_TRUSTED_PROXIES` accordingly.
3. **Removed `requirements.txt` (root).** If your tooling installed the library's
   dependencies from the repo's root `requirements.txt`, install the package
   extras instead (e.g. `pip install -e .[all,dev]`, or `[docs]` for docs builds).
4. **Dropped EOL Django 4.0 / 4.1 trove classifiers.** No runtime impact; the
   supported matrix is Django 3.2, 4.2, 5.0, 5.1, 5.2.

### New things you may want to adopt

- **DRF throttle parity:** set `allow_list` / `deny_list` / `shadow` on a
  `SmartRateLimitThrottle` subclass for CIDR policy lists and shadow rollouts.
- **`RATELIMIT_POLICY_FAIL_CLOSED = True`** to deny when a deny-list source fails
  to load, instead of failing open.

Nothing else is required to upgrade.

---

## v2.x → v3.0.0

django-smart-ratelimit 3.0.0 is a **mostly additive** major release. All
existing `@rate_limit(...)` and `RateLimitMiddleware` call-sites keep
working as-is. This guide covers the one behavioral change you should
verify and walks through the new features you may want to adopt.

### TL;DR

```bash
pip install django-smart-ratelimit==3.0.0
```

For 95% of deployments that's the entire migration. Read the **Breaking
change** section below to make sure you're not in the remaining 5%.

---

### Breaking change: empty keys now raise

**Before (v2.x):** a key function that returned `""` or `None` silently
worked — every matching request collapsed onto the same bucket.

**After (v3.0.0):** that path raises `KeyGenerationError` so the bug is
loud instead of silent.

#### Why

An empty key meant every request shared a single rate-limit bucket. Under
load this looked like "my service is being rate-limited to nothing" even
though the intent was per-user limiting. We'd rather surface the config
bug than silently turn your limiter into a global kill-switch.

#### What to do

Audit custom key functions and make sure they always return a
non-empty string:

```python
from django_smart_ratelimit.exceptions import RateLimitException

def key_for_authenticated_user(request):
    user_id = getattr(request.user, "id", None)
    if user_id is None:
        # Choose one of the two options below:
        return "anonymous"           # put all anons in the same bucket
        # raise RateLimitException   # skip rate limiting entirely
    return f"user:{user_id}"
```

If you have a bespoke pipeline that genuinely needs the old behavior,
call `resolve_effective_rate(..., validate_key=False)` from
`django_smart_ratelimit.pipeline`.

---

### New features you can opt into

All optional — your existing code runs unchanged without touching any of
these.

#### Shadow mode (validate a new limit without blocking)

```python
from django_smart_ratelimit import rate_limit

@rate_limit(key="ip", rate="10/m", shadow=True)
def view(request):
    ...
```

Requests over the limit still succeed, but emit a structured log line
(`SHADOW_RATE_LIMIT_BLOCK`) and an OpenTelemetry attribute. Run this
for a day, inspect the logs, then flip `shadow=False`.

Middleware equivalent:

```python
RATELIMIT_MIDDLEWARE = {
    "DEFAULT_RATE": "100/m",
    "SHADOW": True,
}
```

#### Cost-based (weighted) limiting

```python
@rate_limit(key="ip", rate="100/m", cost=5)
def expensive_op(request):
    ...

# Or dynamically:
@rate_limit(key="ip", rate="100/m", cost=lambda r: 5 if r.method == "POST" else 1)
def view(request):
    ...
```

`cost` is clamped to a minimum of 1, so you can't use `cost=0` to bypass
the limiter. Backends that don't natively support cost fall back to a
loop of single-token increments.

#### CIDR allow/deny lists

```python
@rate_limit(
    key="ip",
    rate="100/m",
    allow_list=["10.0.0.0/8"],            # internal traffic, skip the limit
    deny_list=["/etc/ratelimit/block.txt"], # explicit blocks (deny wins)
)
def view(request):
    ...
```

Accepts:

- an `IPList` instance,
- an iterable of CIDR strings,
- a filesystem path to a file with one CIDR per line,
- a URL that returns the same.

Middleware equivalent:

```python
RATELIMIT_MIDDLEWARE = {
    "ALLOW_LIST": ["10.0.0.0/8"],
    "DENY_LIST": "https://internal/badguys.txt",
}
```

#### DRF throttle adapter

```python
# settings.py
REST_FRAMEWORK = {
    "DEFAULT_THROTTLE_CLASSES": [
        "django_smart_ratelimit.integrations.drf.UserRateLimitThrottle",
        "django_smart_ratelimit.integrations.drf.AnonRateLimitThrottle",
    ],
    "DEFAULT_THROTTLE_RATES": {
        "user": "1000/hour",
        "anon": "100/hour",
    },
}
```

Or subclass `SmartRateLimitThrottle` for full control.

#### pytest fixtures

The `django-smart-ratelimit` package now registers a `pytest11` entry
point. Any test that `import django_smart_ratelimit.testing` (or just
runs in a project that depends on the package) picks up fixtures for
clearing backend state between tests.

#### OpenTelemetry exporter

Install the optional dep:

```bash
pip install "django-smart-ratelimit[opentelemetry]"
```

Every rate-limit check emits a span (`ratelimit.check`) and metrics
(`ratelimit.requests`, `ratelimit.blocks`). Shadow decisions show up as
span attributes, not separate blocks.

#### Shared evaluation pipeline

Third-party adapters can now reuse the same evaluation primitives the
built-in decorator uses:

```python
from django_smart_ratelimit import (
    POLICY_ALLOW, POLICY_DENY, POLICY_CONTINUE,
    apply_policy_lists, handle_shadow_decision, resolve_effective_rate,
)
```

See `django_smart_ratelimit/pipeline.py` for the full contract.

---

### Other behavior changes worth knowing

- **Reset times for first-request-aligned windows are now stable per key**
  inside a single process. Repeat callers in the same window see the
  same `X-RateLimit-Reset`. Clock-aligned reset times were already
  stable and are unchanged. No action needed; your `Retry-After`
  headers just got more honest.
- **Generic token-bucket fallback is now serialized within-process** via
  a per-key lock. For multi-process production use, backends must
  implement atomic `token_bucket_check` — this was already the expected
  contract, now it's documented explicitly in the algorithm source.
- **DRF `wait()` now returns a non-`None` value** on the throttled path,
  so clients get an accurate `Retry-After`.

---

### Questions, issues, regressions

Open an issue on GitHub: <https://github.com/YasserShkeir/django-smart-ratelimit/issues>

Please include the v2.x version you're upgrading from and a minimal
reproduction if you hit something unexpected.
