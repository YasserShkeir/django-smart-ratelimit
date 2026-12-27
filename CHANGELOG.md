# Changelog

All notable changes to this project will be documented in this file.

The format is based on [Keep a Changelog](https://keepachangelog.com/en/1.0.0/),
and this project adheres to [Semantic Versioning](https://semver.org/spec/v2.0.0.html).

## [Unreleased]

## [4.17.0] - 2026-12-27

### Added

- **`@rate_limit(charge_if=...)`**: count a request only if
  `charge_if(request, response)` says so, for limits on failed logins or on
  successful calls. A request whose view raises is given back too. Backends have
  `refund()` / `arefund()`, and the bucket algorithms `refund()`.
- **`algorithm="gcra"`**: the token bucket's decisions from one stored timestamp
  per key on Redis; the other backends run it on their token bucket.
- **`algorithm="sliding_window_counter"`**: a sliding window from two counters,
  so its cost does not grow with the limit, for the memory, Redis and database
  backends.
- **`WebSocketRateLimitMiddleware`** limits WebSocket connections and messages, in
  Django Channels or any other ASGI application.
- **An atomic sliding window on MongoDB**: `RATELIMIT_MONGODB =
  {"atomic_sliding_window": True}`. It needs MongoDB 4.2, not a replica set.
- `async_redis` runs `token_bucket`, on the same buckets as `redis`. It used to
  count such views in windows.

### Fixed

- **`@aratelimit` and `async_redis` work with `RATELIMIT_REDIS = {"url": ...}`.**
  Every check failed with a `TypeError`, so `@aratelimit` answered every request
  with a 429 (or let every request through with `RATELIMIT_FAIL_OPEN = True`).
- `@aratelimit` uses the multi backend when `RATELIMIT_BACKENDS` sets one. It
  used `RATELIMIT_BACKEND` and skipped the failover.
- The `RateLimit` header could say `w=61` for a 60-second window.

## [4.16.0] - 2026-12-27

### Added

- **`RATELIMIT_STANDARD_HEADERS = True` also sends the IETF draft's `RateLimit`
  and `RateLimit-Policy` headers** next to `X-RateLimit-*`, from the decorators
  and the middleware. Off by default. The syntax follows
  draft-ietf-httpapi-ratelimit-headers-12, which may still change.
- **`problem_details`**, a ready-made 429 with an RFC 9457
  `application/problem+json` body, for `RATELIMIT_RESPONSE_HANDLER` or
  `response_callback`.
- **`refund_quota()`** gives usage back to a quota, and **`@quota(charge_if=...)`**
  refunds a request that failed. Since 4.15.1 a negative cost no longer does.
- A `429` from `@quota` carries `Retry-After`: the seconds until the quota
  resets. A `Retry-After` set by your own response is kept.
- `aget_reset_time()` and `areset()` on every backend.

### Fixed

- **The middleware and `@aratelimit` now use `RATELIMIT_RESPONSE_HANDLER`.** They
  ignored it and always answered with the plain-text 429. Without the setting
  their response is unchanged; with it, check that your handler suits requests
  the middleware rejects (no view has run, and `request.user` may not be set).
- `AsyncRedisBackend.aget_count()` works. It raised `NotImplementedError` with
  the advice to use `aget_count`.

## [4.15.1] - 2026-12-22

### Security

- **A request cost below 1 no longer gets past a limit in `@quota`,
  `consume_quota()` and the DRF throttles.** When the cost came from the request
  (`cost=lambda r: int(r.GET["n"])`, or a DRF `get_cost()` that reads the
  request), a client could send 0 and be let through after the limit was
  reached. In a quota, a negative cost also gave usage back. A cost below 1 now
  counts as 1, as it already did in `@rate_limit`. `@quota` is affected since
  4.11.0 and the DRF throttles since 3.0.0; a cost that is never below 1 was not
  affected. Code that called `consume_quota()` with a negative cost to refund
  usage is now charged 1 instead.

## [4.15.0] - 2026-12-12

### Changed

- **`algorithm="token_bucket"` now runs a real token bucket on the multi and
  MongoDB backends, and on custom backends that implement `get`/`set` but not
  `token_bucket_check`.** They used to count in windows (with an error logged
  on every request), so `bucket_size` was ignored: a 1/m view with
  `bucket_size=5` let one request through, not five. After upgrading, such a
  view allows its burst. The bucket is new and starts full, so a client held
  to the window rate can make `bucket_size` requests right after the deploy.
  On a custom `get`/`set` backend the bucket is read and written in two steps,
  so it is not atomic across processes.
  - The multi backend runs the bucket on its first healthy child that has one.
    A child without one (Memcached) is skipped without being marked unhealthy,
    and when no child that has one is working, the call counts in windows on
    the children that are, as before.
  - The MongoDB backend's bucket is atomic (one update per request) and needs
    MongoDB 4.2 or later. On an older server it logs a warning, counts in
    windows, and tries again after 60 seconds.
  - The django-modern-rest throttles accept `algorithm="token_bucket"` on
    MongoDB, and on the multi backend when one of its backends has a bucket
    (both were refused at startup).
- **A key function defined with `async def` on a sync view is refused when the
  view is decorated** (`@rate_limit`, `@quota`, `@concurrency_limit`), and on
  a sync middleware stack when the middleware loads, with `ImproperlyConfigured`.
  Such a key never limited anything (see Fixed). Elsewhere on a sync path (the
  DRF throttles, the GraphQL integrations, a plain function that returns a
  coroutine), the request raises `KeyGenerationError`.

### Fixed

- **A key function defined with `async def` limited nothing.** It was called
  but never awaited, and the coroutine's repr, different on every request,
  became the key: six concurrent requests at `2/m` all got a 200, and Python
  warned that the coroutine was never awaited. On async views, `@rate_limit`,
  `@aratelimit`, `@concurrency_limit`, `@quota` and the middleware's
  `KEY_FUNCTION` now await it on the event loop.
- `@rate_limit(algorithm="leaky_bucket")` on an async view (database or Redis
  backend) sent `X-RateLimit-Remaining: 0` on every response, along with
  token-bucket headers the sync path does not send (`X-RateLimit-Bucket-*`, a
  `Retry-After` of the whole period, and an `X-RateLimit-Reset` that ignored
  `RATELIMIT_ALIGN_WINDOW_TO_CLOCK = False`). It now sends the same headers as
  a sync view for the same requests.
- `@concurrency_limit` on an async view kept the slot of a request that was
  cancelled (a client disconnect, a timeout) while the slot was being taken:
  the acquire's worker thread took it anyway and the result was lost, so the
  slot stayed taken until `ttl` and the next request could get a 429. Such a
  slot is now released as soon as the acquire finishes.
- **Documentation: links are underlined and secondary text is darker.** Links
  in running text were set apart by colour only, and sidebar section labels
  and code comments sat just under the 4.5:1 contrast minimum.

### Added

- `RATELIMIT_IPV4_MASK` (default 32) and `RATELIMIT_IPV6_MASK` (default 128),
  with the same meaning as in django-ratelimit: the client's network address
  under the mask replaces its address in every IP key (`key="ip"`, the
  anonymous side of `"user"` / `"user_or_ip"`, the middleware's default key,
  the DRF throttles' identity, and the key functions that fall back to the
  IP). With `RATELIMIT_IPV6_MASK = 64`, a client can no longer get a fresh
  limit by moving to another address in its /64. An IPv4-mapped address takes
  the IPv4 mask. The defaults leave every key exactly as it was; an invalid
  value raises `ImproperlyConfigured`. See
  [IP network masks](docs/configuration.md#ip-network-masks).
  - **If you moved from django-ratelimit and still have either setting in your
    settings**, it now takes effect: those clients' keys change once (their
    counts start again), and each network shares one counter.
  - **5.0 may change the IPv6 default to 64**, so that one IPv6 client network
    shares one counter without configuration; set `RATELIMIT_IPV6_MASK` now to
    keep either behaviour across that upgrade.
- **A warning when the Redis backend is given `host`, `port`, `db` or
  `password`** that differ from the server it uses, such as in a multi backend
  child's `options` (the docs' example) or `RATELIMIT_BACKEND_CONFIG`. It
  ignores them and connects to the server in `RATELIMIT_REDIS`, so a
  "secondary" Redis child is the primary. It still does (changing the
  connection is left to 5.0), and now logs it once per process, naming the
  options and the server it uses. A `url` passed the same way works today;
  the docs' examples use one now.

## [4.14.1] - 2026-12-12

### Fixed

- **The Memcached backend could forget a counter before its window ended.**
  Memcached counts expiry in whole ticks of its own clock, and a clock-aligned
  counter was stored for exactly one window, so it could expire up to a second
  early. On short windows that let requests through (a 2/s limit allowed a
  third request), and on long ones it could reset a counter in the window's
  last second. Clock-aligned counters now live one second longer; the window
  itself is unchanged.
- **The staff dashboard is usable with a screen reader and the keyboard.** Its
  "Window" dropdown had no label, the form submitted as soon as the value
  changed (there is a "Show" button now), the help text had a contrast of
  3.54:1, and the page had no `main` landmark. An automated WCAG 2.2 A/AA
  audit now finds no violations.

### Added

- `CODE_OF_CONDUCT.md` (Contributor Covenant 2.1) and `ACCESSIBILITY.md`.

## [4.14.0] - 2026-12-11

### Added

- `django_smart_ratelimit.integrations.dmr`: `SmartSyncThrottle` and
  `SmartAsyncThrottle`, throttles for
  [django-modern-rest](https://github.com/wemake-services/django-modern-rest)
  (dmr) controllers that count with this library's backends and algorithms
  (#150). They keep dmr's cache keys, response headers and 429 response.
  Install with `pip install "django-smart-ratelimit[dmr]"` (Python 3.11+,
  Django 5.0+, django-modern-rest 0.17+).

## [4.13.1] - 2026-12-11

### Fixed

- The database and Memcached backends' `fail_open=False` was read as "use
  `RATELIMIT_FAIL_OPEN`", so it could not turn fail-open off for one backend.
  It now overrides the setting, as on the other backends.
- `@aratelimit` ignored `RATELIMIT_ENABLE`, so turning rate limiting off left
  its views limited. It now honours the setting, like `@rate_limit`.
- The async Redis backend (used by `@aratelimit` when `RATELIMIT_BACKEND` is
  `redis`) ignored `RATELIMIT_FAIL_OPEN` and always failed closed: while Redis
  was down, every `@aratelimit` request got a 429 even with fail-open on. It
  now follows the setting, like the sync Redis backend.
- **A view's `algorithm=` changed the algorithm of every view on MongoDB.**
  The decorator wrote it into the shared, cached backend's config, which the
  MongoDB backend reads on every call: after one request to a view with
  `algorithm="fixed_window"` (or `"token_bucket"`), every view and the
  middleware switched collections, so a view's count was split in two and it
  let through up to twice its limit. The decorator no longer touches the
  backend. The other backends never read that config, so
  `sliding_window` / `fixed_window` per view were already ignored there: the
  backend counts every view with its own window algorithm. A view that asks
  for a different one now logs a warning once; a per-view window algorithm
  comes in 5.0. On MongoDB, if your views asked for `fixed_window` and relied
  on that write, set `RATELIMIT_MONGODB = {..., "algorithm": "fixed_window"}`
  to keep it; otherwise they are counted in sliding windows from this release
  (their current counts start again once).
- **DRF throttles let every request through for rates DRF accepts, such as
  `"100/days"` or `"10/minutes"`.** DRF reads only the first letter of the
  period; the throttles rejected those strings, took the rate as missing and
  allowed the request (with a warning in the log). They now read the period
  as DRF does.
- **The Memcached backend failed every request on a key that is not ASCII**,
  such as a `header:` or `get:` key whose value has an accent, or a key built
  from a unicode username. pymemcache rejects such keys, so each request was
  a 429, or was never limited with `RATELIMIT_FAIL_OPEN`. They are now hashed,
  like keys that are too long.
- At `RATELIMIT_MEMORY_MAX_KEYS`, the memory backend could evict a live counter
  while an expired one was still stored (expired entries were swept a cleanup
  interval at a time). Expired entries now go first, and evicting live ones,
  whose counts restart, logs a warning at most once per cleanup interval.
- **`MemoryBackend.get()` returned its internal `{"value", "expires_at"}`
  entry instead of the stored value**, and ignored the expiry. The generic
  leaky bucket, which the DRF throttles use with `algorithm = "leaky_bucket"`
  on the memory backend, then raised on every request after the first: every
  request was denied (or, with `RATELIMIT_FAIL_OPEN`, allowed). `get()` now
  returns the value, or `None` once it has expired. (`@rate_limit` never used
  that path on the memory backend: it logs a warning and counts in windows.)

### Security

- **`@aratelimit` did not limit requests whose key needs the database.** It
  resolved the key on the event loop, so a `user` or `user_or_ip` key (or a key
  callable) raised `SynchronousOnlyOperation` whenever the request's session or
  user loads from the database, and `@aratelimit` then served the request with
  no limit. Any client could skip the limit by sending a session cookie, even
  an invalid one. The key now resolves in a worker thread when it may query
  the database, and a key function that raises, or a rate that cannot be
  parsed, now raises instead of serving the request unlimited, as with
  `@rate_limit` (to exempt some requests, use `@rate_limit` with `skip_if`,
  which works on async views too). On async views, `@concurrency_limit` and `@quota` had
  the same problem and returned a 500 for such requests; their keys (and a
  quota's `cost` callable) now resolve in the worker thread they already used.
- **The multi backend stopped limiting during an outage when
  `RATELIMIT_FAIL_OPEN` was on.** Its children were built failing open, so a
  child whose server was down answered "allowed" instead of raising: the next
  child never took over, the dead one stayed marked healthy, and no request was
  limited until the server came back. Children now report their errors to the
  multi backend, which fails over and applies `RATELIMIT_FAIL_OPEN` only once
  every child has failed.

## [4.13.0] - 2026-11-29

### Added

- `BaseBackend.hit(key, period, limit, cost=1)` and `ahit()`: record a request
  only when it fits under the limit, returning a `HitResult` (`allowed`,
  `count`, `remaining`). All built-in backends implement it; see "Writing a
  backend" in the backends docs.
- `ratelimit_cleanup --events-days N` also deletes logged `RateLimitEvent`
  rows older than N days. Without it, events are kept as before.
- A deployment check, `django_smart_ratelimit.W001`, warns under
  `manage.py check --deploy` when neither `RATELIMIT_TRUST_FORWARDED_HEADERS`
  nor `RATELIMIT_TRUSTED_PROXIES` is set (then any client can choose its IP
  with `X-Forwarded-For`). Plain `manage.py check`, `runserver` and `migrate`
  do not run it. The default is unchanged; set either option, or silence the
  check, to hide it.
- `RATELIMIT_MEMCACHED["MAX_POOL_SIZE"]`: an optional cap on the Memcached
  backend's pooled connections per server (default: unbounded, pymemcache's
  default).

### Changed

- Weighted DRF throttles (`cost > 1`): a weighted request is admitted only if
  its full cost fits under the limit, like `@rate_limit`; before, it could
  overshoot the limit by up to `cost - 1`.
- `is_ratelimited(..., increment=False)` returns True when the count equals the
  limit (it needed the count to exceed it). Rejected requests are no longer
  counted (#99), so a blocked client sits at exactly the limit; with the old
  test the read-only probe would report it as not limited although its next
  request is rejected.
- A backend that implements `incr()` but not `hit()` keeps its old behaviour
  (every request is recorded). The `django_smart_ratelimit` logger warns once
  per such class. `incr()` itself is unchanged.
- The source distribution no longer includes the demo project under
  `tests/test_project` and now includes `CHANGELOG.md`.
- The `dev` extra installs `pip-audit` instead of `safety` and no longer
  installs `types-redis` or `pytest-xdist`; it pulls in every runtime extra
  through `django-smart-ratelimit[all]`.
- `is_ratelimited`, importable from the package root already, is now listed in
  `__all__`; `CircuitBreakerError` is no longer listed twice.
- The v2-to-v3 and v3-to-v4 upgrade notes moved from `MIGRATION.md` into the
  documentation as [Upgrading](docs/upgrading.md); `MIGRATION.md` now points
  there.

### Deprecated

These names are unused by the library itself. They keep working and will be
removed in 5.0. Each now emits a `DeprecationWarning` when it is called,
instantiated or (for module constants) read, never on import, so importing
the package and its pytest plugin stays silent.

- `django_smart_ratelimit.performance`: `RateLimitCache` (also exported from
  the package root), `PerformanceMonitor`, `BatchRateLimitProcessor`,
  `RateLimitOptimizer`, `RateLimitMetrics`, `timed`, `get_memory_usage` and
  the `rate_limit_cache`, `performance_monitor`, `batch_processor` and
  `optimizer` singletons (now created on first use). `MetricsCollector`,
  `RequestMetrics` and `get_metrics()` stay.
- `django_smart_ratelimit.logging`: the structured event layer
  (`RateLimitLogEvent`, `log_rate_limit_check`, `log_backend_event`,
  `log_circuit_breaker_event`, `log_adaptive_event`, `set_request_context`,
  `get_request_context`, `clear_request_context`,
  `StructuredLoggingMiddleware`) and with it the `RATELIMIT_LOGGING` setting.
  `JSONFormatter` stays.
- `django_smart_ratelimit.configuration`: every name (`RateLimitConfigManager`,
  also exported from the package root, `DynamicRateLimitConfig`,
  `RateLimitConditions`, `get_rate_limit_config`,
  `register_rate_limit_config`, `create_dynamic_config`,
  `create_api_config_with_tiers`, `config_manager`).
- `django_smart_ratelimit.plugins`: `discover_plugins` and `get_all_backends`.
  Nothing called them, so entry-point backends were never loaded; set
  `RATELIMIT_BACKEND` to the dotted path instead.
- `django_smart_ratelimit.auth_utils` (all also exported from the package
  root): `get_user_info`, `get_client_info`, `has_permission`,
  `is_staff_user`, `is_superuser`, `get_user_role`.
- `django_smart_ratelimit.backends.utils`: `test_backend_connection`,
  `get_backend_metrics`, `get_sliding_window_start`, `create_lua_script_hash`,
  `validate_lua_script_args`, `format_lua_args`, `log_operation_result`,
  `cleanup_memory_data`, `BackendOperationMixin`, `TokenBucketHelper`.
- `BackendHealthChecker` (`backends.multi`, also exported from the package
  root). `MultiBackend` still runs its health checks, without a warning.
- `BaseBackend` methods `incr_with_circuit_breaker`,
  `reset_with_circuit_breaker`, `get_count_with_circuit_breaker`,
  `get_reset_time_with_circuit_breaker`,
  `token_bucket_check_with_circuit_breaker`, `is_circuit_breaker_enabled`
  and `get_backend_health_status`.
- `ratelimit_batch`: stack one `@rate_limit` per limit instead.
- `utils.should_skip_common_browser_requests` and
  `views.ratelimit_metrics_view` (not routed by the package's URLs, no staff
  check).
- The model helpers `RateLimitEntry.count_in_window`,
  `RateLimitTokenBucket.calculate_current_tokens` / `consume` /
  `time_until_tokens` and `RateLimitLeakyBucket.calculate_current_level` /
  `add_request` / `time_until_space`. The database backend uses its own
  atomic queries.
- The `messages` constants `ERROR_CONFIGURATION_INVALID`,
  `ERROR_KEY_GENERATION_FAILED`, `LOG_BACKEND_ERROR`, `LOG_CIRCUIT_OPEN` and
  `LOG_FAILOVER`.

### Fixed

- **On a sliding window, `Retry-After` could be too short.** The decorator
  sent the next clock boundary, which can come before the oldest recorded
  request leaves the window, so a client that waited `Retry-After` was
  rejected again. `Retry-After` and `X-RateLimit-Reset` now give the moment
  that request leaves (rounded up), read from the backend: the Redis window,
  or `get_reset_time()` on the memory, database and MongoDB backends. Where a
  backend cannot tell, the old value is kept. Only these header values change.
  The database and MongoDB backends' sliding-window `get_reset_time()` also
  skips entries that have already expired (it could return a past time).
- **Rejected requests no longer count toward the window** (#99). Every
  backend recorded a rejected request too, so on a sliding window a client
  that kept retrying while blocked was never let back in, and every rejected
  request added an entry to the store. The decorator, middleware, DRF
  throttles, GraphQL middleware, `is_ratelimited` and the backends'
  `check_rate_limit` / `check_batch` now use `hit()`, which records a request
  only if it fits. A client retrying while blocked is let back in when the
  window clears, as documented: at `1/m`, requests at 0, 15, 65, 100 and 130 s
  now get 200, 429, 200, 429, 200 (they got 200 followed by 429s). Stored
  counts and `X-RateLimit-Remaining` now count admitted requests only. On the
  built-in backends `cost` is recorded in one step. On Redis the scripts now
  receive the real limit (they were given 999999) and use unique members, so
  two hits at the same instant no longer collide. Thanks to @sronveaux for
  the report and the suggested fix.
- **The multi backend raised `RuntimeError` after one transient error per
  child.** Every child was then marked unhealthy and skipped, so each call
  failed until the next health check. It now still tries the children when all
  are marked unhealthy. It also honours `RATELIMIT_FAIL_OPEN` (it only read
  its own `fail_open` argument), and its fail-open `incr` reports 0 like every
  other backend (it reported 1).
- **A Redis or MongoDB backend that was down at startup stayed disabled until
  the process restarted** (with `fail_open`, every request was allowed). It
  now reconnects on use, at most one attempt every 5 seconds.
- **Redis token buckets lost fractional values.** Redis truncates Lua numbers
  to integers, so a refill rate below 1/s came back as 0 and sub-second waits
  as 0, which skewed `Retry-After`. The scripts now return them scaled by
  1000, as the leaky-bucket script already did; stored buckets are unchanged.
- **A circuit breaker could stay half-open for good.** A probe that raised
  an exception outside `expected_exception`, or was cancelled, reported
  nothing and kept its slot, so every later call got `CircuitBreakerError`.
  Such a probe now frees the slot, and a half-open breaker whose probe never
  reports back admits a new one after `recovery_timeout`.
- **Circuit breaker backoff jumped to the maximum on the first trip.** Calls
  still in flight when the breaker opened counted as more failures (threshold
  5 with 10 concurrent failures gave 32 times `recovery_timeout`, capped at
  300 s). Failures reported while the breaker is open are no longer counted,
  so the exponent is the number of failed probes; the wait is also never
  shorter than `recovery_timeout`.
- **`@circuit_breaker` on an `async def` recorded every call as a success**
  (the coroutine was returned unawaited), so it never opened. It now awaits
  the call; the wrapper also keeps the function's metadata (`functools.wraps`).
- **OpenTelemetry `ratelimit.check.duration_ms` was always 0.** The decorator,
  middleware and DRF throttle now report how long the check took.
- **Half-open breakers exported as closed** in Prometheus and StatsD (the map
  had `"half-open"`, the state is `"half_open"`); both spellings and the
  `CircuitBreakerState` enum now export 1.
- **`PrometheusMetricsMiddleware` did not count middleware or DRF traffic**,
  and labelled the middleware's 429s `backend="unknown"`: only the decorator
  attached `request.ratelimit`. `RateLimitMiddleware` and the DRF throttles
  now attach it too, as `docs/observability.md` says. Dashboards built on
  these metrics will show higher request counts after upgrading, because
  middleware and DRF traffic is now counted.
- **A failed IP-list reload was retried on every lookup.** After one failed
  fetch, each `contains()` on a URL-backed allow/deny list fetched again
  (up to the 10 s timeout) while holding the list's lock, so all requests
  waited; file-backed lists re-read the file the same way. Failed reloads now
  back off (5 s, doubling, up to `refresh_interval`), and while one request
  reloads, the others use the current list.
- **`ratelimit_cleanup`:**
  - `--stale-days 0` or less deleted live token and leaky buckets; it is now
    rejected.
  - A dry run printed "Would delete 0"; it now prints what it would delete.
  - A failed step exited with status 0; the command now exits with status 1
    after printing the summary.
- **`ratelimit_health` always exited with status 0**, so the Kubernetes probes
  the deployment docs suggest never failed. It now exits with status 1 when
  the backend is unhealthy.
- **`ratelimit_alerts --dry-run` ignored `RATELIMIT_ALERT_THRESHOLD`** (the
  real run used it).
- **Rule cache invalidation reached only the process it ran in.** Admin edits
  took up to `RATELIMIT_RULE_CACHE_TIMEOUT` to reach other workers, and
  `ratelimit_reload_rules` reached none. Invalidating now also changes a
  version token in Django's default cache, which every worker checks at most
  once a second. This needs a shared cache; with the default `LocMemCache`
  the TTL still applies, and the command says so.
- **The quota admin let you edit `limit`, but the next request wrote the
  decorator's limit back,** so the edit was never enforced. The admin now
  shows `limit` read-only; the limit comes from `@quota` / `consume_quota`.
- **`request.user = None` crashed the user-keyed functions** (DRF with
  `UNAUTHENTICATED_USER = None`): `get_user_key`, `user_or_ip_key`,
  `get_tenant_key`, `composite_key`, `user:{...}` key templates, the
  middleware's `user_key_function`, `is_authenticated_user`,
  `RateLimitContext.user_id` and DRF's `UserRateLimitThrottle` raised
  `AttributeError`. They now treat it as anonymous.
- **`extract_tenant` read an IP host as a subdomain**: `Host: 10.0.0.1` gave
  tenant `"10"`. The host now comes from `request.get_host()`, which applies
  `ALLOWED_HOSTS`.
- **A view that raised ran twice under `token_bucket` or `leaky_bucket`.** The
  view's own exception was caught as an algorithm failure and the request fell
  back to window counting, which called the view again (two side effects for
  one POST). The view now runs once and its exception propagates; only a
  failure of the limiter itself still falls back to window counting.
- **Settings were frozen when a view was decorated.** `RATELIMIT_ENABLE`,
  `RATELIMIT_DEFAULT_LIMIT` and the other settings the decorator reads are now
  read per request (from the cached settings, refreshed when a `RATELIMIT_*`
  setting changes). `override_settings(RATELIMIT_ENABLE=False)` and the
  `disable_ratelimit` pytest fixture now reach views decorated at import.
- **`RATELIMIT_ALGORITHM = "token_bucket"` (or `"leaky_bucket"`) was ignored by
  the decorator,** although documented: views that do not pass `algorithm=`
  silently counted fixed windows. They now use the configured algorithm. If
  you set one of these globally, decorated views start using it after the
  upgrade (bucket size defaults to the rate's limit unless `algorithm_config`
  says otherwise). Async views also report the configured algorithm, rather
  than `sliding_window`, in shadow-mode logs and OpenTelemetry attributes.
- **`RATELIMIT_BACKEND_CONFIG` was never applied,** although documented for
  the database backend: `get_backend()` built the backend without it. It is
  now passed to the backend named by `RATELIMIT_BACKEND` (not to backends a
  view names explicitly). If you set it, its options (for example
  `"algorithm"` or `"enable_background_cleanup"`) take effect after the
  upgrade.
- **A token-bucket decorator behind `RateLimitMiddleware` counted fixed
  windows.** Once the middleware had seen a request, the decorator skipped its
  algorithm dispatch. It now applies its own algorithm, still on its own key.
- **Async views with a per-user key or user tiers raised
  `SynchronousOnlyOperation`.** `key="user"` reads the lazy `request.user`,
  and tiers query the database. On async views the decorator now resolves
  user keys, callable keys, rates and costs, tiers and adaptive limits in a
  worker thread; built-in keys that read only the request (`"ip"`,
  `"header:..."`, `"get:..."`, literal keys) resolve inline. The middleware's
  async path, which since 4.12.2 sent every request through that thread, now
  does the same: the default IP key without dynamic rules or tiers resolves
  inline. This avoids funnelling every async request through Django's single
  thread-sensitive worker thread.

**Behaviour change for two configurations** (both previously contradicted the
documentation): if you set a bucket algorithm globally
(`RATELIMIT_ALGORITHM = "token_bucket"` or `"leaky_bucket"`), or use a
bucket-algorithm decorator behind `RateLimitMiddleware`, decorated views now
actually use that algorithm instead of counting fixed windows.
- **The Memcached backend lost counts under concurrent requests.** One backend
  instance serves every thread of a process, but it used a single-socket
  pymemcache `Client`, so concurrent requests read each other's replies
  (counts lost, errors such as `NOT_STORED` read as a number). It now uses
  pymemcache's thread-safe `PooledClient` (and `HashClient` with pooling for
  several servers); `RATELIMIT_MEMCACHED["MAX_POOL_SIZE"]` optionally caps the
  pool.
- **Memcached `incr` reported 1 after a re-seed race.** When a counter expired
  between `add()` and `incr()` and another writer re-created it first, the
  request was counted as the first of its window; it now increments that
  counter.
- **Memcached `reset()` cleared only 60-second windows,** and periods longer
  than 30 days never counted (memcached reads such an expiry as an absolute
  timestamp, already in the past). `reset()` now clears every window length
  the backend has counted, and long periods get an absolute expiry.
- **The memory backend's `reset()` left token buckets drained.** Buckets are
  stored under `<key>:token_bucket`; `reset()` and `TokenBucketAlgorithm.reset()`
  now clear them.
- **A database outage could return a 500 even with `RATELIMIT_FAIL_OPEN`.**
  `get_reset_time()` had no error handling, and a closed connection raises
  `InterfaceError`, which is not a `DatabaseError`. The database backend now
  handles every `django.db.Error` the way `RATELIMIT_FAIL_OPEN` says.
- **Documentation that described behaviour the library does not have.** No
  code changed; the docs now match what it does:
  - The middleware is optional (the decorator or the DRF throttles work on
    their own), and it counts in windows only (`sliding_window` or
    `fixed_window`); `token_bucket` and `leaky_bucket` need the decorator's
    `algorithm=`.
  - The `api_key:{_request.api_key}` / `api_key:{request.api_key}` key
    examples in the decorator and quota docs were returned as literal strings,
    so every client shared one bucket. They now use `get_api_key_key`.
  - The circuit breaker in front of storage is used by the Redis backends
    only, one breaker per backend instance in process memory;
    `RATELIMIT_CIRCUIT_BREAKER_STORAGE` applies to `@circuit_breaker`.
  - `RATELIMIT_ALIGN_WINDOW_TO_CLOCK` is honoured by the Redis and Memcached
    backends; the memory backend starts fixed windows at a key's first
    request, and the database and MongoDB backends always align to the clock.
  - `RATELIMIT_STATSD` configures the StatsD client; nothing records to it
    automatically.
  - `RATELIMIT_LOGGING` (README) and `RATELIMIT_LOG_EXCEPTIONS` (configuration
    docs) have no effect and are no longer documented; the README shows the
    `JSONFormatter` in Django's `LOGGING` instead.
  - `RATELIMIT_EXCEPTION_HANDLER` must return a response (returning `None`
    makes the view return `None`).
  - Supported versions are Python 3.9-3.15 and Django 3.2-6.1; the `geoip`
    and `graphql` extras are listed; the async Redis backend needs
    `redis-py` 4.2 or later.
  - The README's DRF and Observability links pointed at the installation page.
  - The database backend uses `fixed_window` unless you set `algorithm` in its
    backend config; it does not read `RATELIMIT_ALGORITHM`.
- The 4.6.0 entry below had lost its heading and read as part of 4.7.0.

### Security

- **`extract_tenant` / `tenant_key` let a signed-in user pick another
  tenant.** The client's `X-Tenant-ID` header was checked before the
  authenticated user's `tenant_id`, so a user could spend another tenant's
  quota (or escape their own) by naming it. The user's tenant now comes first;
  the header still names the tenant for requests without one.
  `key_functions.get_tenant_key` already worked this way.

## [4.12.2] - 2026-11-28

### Added

- **Django 6.1 and Python 3.15** are now tested in CI and listed as supported.

### Fixed

- **Middleware crashed every async view under ASGI.** When the next handler in
  the chain was async, `RateLimitMiddleware.__call__` returned a coroutine, but
  the instance was never marked with `markcoroutinefunction`, so Django wrapped
  it as a sync middleware and the middleware outside it received an un-awaited
  coroutine (`'coroutine' object has no attribute 'status_code'`). The instance
  is now marked in async mode, and a regression test drives async class-based
  and function views through Django's own async handler. Thanks to @mhindery
  for the report (#117).
- **The async middleware path did ORM work on the event loop.** Now that it is
  reachable, a user-based key function (the lazy `request.user`), dynamic rules
  and user tiers raised `SynchronousOnlyOperation`, and analytics events
  (`RATELIMIT_LOG_EVENTS`) were silently never written. Limit resolution and
  event logging now run via `sync_to_async`, as Django does for sync code.
- **Token bucket `Retry-After` advertised the wrong wait.** It was derived from
  the period grid, so a genuine 6 second refill wait was reported as anywhere
  between 5 and 120 seconds depending on where the wall clock happened to sit.
  It now tracks the bucket's real refill time (`tokens_needed / refill_rate`,
  rounded up). Thanks to @sronveaux (#104).
- **Token bucket `Retry-After` was missing on the multi-token-cost path.** The
  header was gated on `tokens_remaining <= 0`, so a request that cost more
  tokens than were left (3 in the bucket, request costs 5) was rejected with no
  back-off guidance at all. It is now emitted on every rejection. Thanks to
  @sronveaux (#104).
- **Token bucket headers raised on `bucket_size=None`.** `dict.get` returns a
  present `None` rather than the default, so the value reached `int()` and
  raised `TypeError`. On sync views that re-ran the view body a second time via
  the decorator's fallback path; on async views it surfaced a `TypeError` to the
  caller after the view had already run. All optional metadata is now coerced
  defensively, and a malformed field degrades only itself instead of dropping
  every token-bucket header.
- **Fractional `bucket_size` was truncated.** A `bucket_size` of `10.5` (which
  `format_token_bucket_metadata` types as `Optional[float]`, and which the Redis
  fail-open path really passes) was advertised as `10`.
- **`refill_rate=0` produced a nonsensical `Retry-After: 1`.** A bucket that
  never refills has no refill wait; producers spell that either `inf` or `0`,
  and both now fall back to the rate's period.

### Unchanged (deliberately)

- **`X-RateLimit-Reset` stays period-aligned.** It remains anchored to the
  clock-aligned period grid and stable across successive requests, as issue #14
  requires. `Retry-After` — not `X-RateLimit-Reset` — is the header that tracks
  the bucket's refill state.

## [4.12.1] - 2026-06-05

### Fixed

- **Redis backend crashed when configured with a `url`.** A `url` key in
  `RATELIMIT_REDIS` was passed to `_get_or_create_pool()` both positionally and
  as a keyword, raising `ImproperlyConfigured: ... got multiple values for
  argument 'url'`. The config copy now drops `url` before the call. Thanks to
  @zbohm (CZ-NIC) (#97). Added a regression test.

## [4.12.0] - 2026-06-05

Third and final high-leverage feature from the post-4.x roadmap (#76):
**tier-based rates**. Additive and opt-in. Completes the top-three set
(concurrency limiting, quota management, tier-based rates).

### Added

- **`tiered()`** — pick the rate by plan/tier inline, with no models:
  `@rate_limit(rate=tiered({"free": "100/h", "pro": "10000/h"}, by="user.plan",
  default="100/h"))`. `by` is a dotted attribute path or a callable; a `"*"`
  entry is the wildcard. A lightweight alternative to `RATELIMIT_USE_USER_TIERS`
  when you just need a rate that varies by an attribute already on the request.
- **`@rate_limit` (and `ratelimit`) now accept a callable `rate`** — a
  `(request) -> "N/period"` resolved per request. String rates behave exactly as
  before (validated up front); a callable rate is resolved on each call. Powers
  `tiered()` and any custom per-request rate logic.

### Docs

- A "tier-based rates with `tiered()`" section in the User Tiers guide.

## [4.11.0] - 2026-06-05

Second of the high-leverage additive features from the post-4.x roadmap (#76):
**quota management**. Additive and opt-in.

### Added

- **`@quota(key=..., limit=10000, period="month")`** — enforce cumulative usage
  over a long, calendar-aligned period (vs requests per short window), e.g.
  "10,000 requests/month per API key". Usage is tracked in the new `Quota` model
  (so it survives restarts and is editable in the admin). Periods: `day`, `week`
  (Monday-aligned), `month`, `year` (calendar-aligned), or `"<N>d"` / an int for
  a rolling N-day window. Supports `scope` (independent quotas per key), `cost`
  (int or callable), `block=False`, sync and async views, and the same `key`
  forms as `@rate_limit`.
- **Introspection / programmatic API**: `consume_quota()`, `get_quota_usage()`
  (returns `used` / `limit` / `remaining` / `reset_at` / `period`), and
  `reset_quota()`. All exported from the package top level.
- **`Quota` model** (migration `0008`) with a Django admin (adjustable `limit`,
  read-only usage).
- Docs: a Quota Management guide.

## [4.10.0] - 2026-06-05

First of the high-leverage additive features from the post-4.x roadmap (#76):
**concurrency limiting**. Additive and opt-in.

### Added

- **`@concurrency_limit(key=..., max_concurrent=N)`** — cap the number of
  requests in flight *at the same time* for a key (e.g. "5 simultaneous exports
  per user"), as opposed to requests per time window. Backed by an atomic
  semaphore: a Redis sorted set (`concurrency_acquire`/`concurrency_release` via
  Lua) or the in-memory backend. A slot whose request crashed before releasing is
  reclaimed after `ttl` seconds, so the limiter self-heals. Supports sync and
  async views, the same `key` forms as `@rate_limit`, and `block=False` for
  observe-only mode. Exported as `concurrency_limit`.
- Backend semaphore primitives `concurrency_acquire` / `concurrency_release` on
  the Redis and memory backends (the Redis script is lazy-loaded, leaving the
  init-time `script_load` count unchanged).
- Docs: a Concurrency Limiting guide.

### Notes

- Requires the Redis or memory backend; other backends raise
  `ImproperlyConfigured` when a concurrency-limited view is called. Use Redis for
  any multi-process / multi-host deployment (the memory semaphore is per-process).

## [4.9.0] - 2026-06-05

Adds **Redis Cluster** support (issue #68), built on a contributor refactor that
makes the Redis client construction overridable.

### Added

- **`RedisClusterBackend`** (`RATELIMIT_BACKEND = "redis_cluster"`) — rate
  limiting against a Redis Cluster. The Lua scripts are each single-key, so they
  hash to one slot and run correctly on a cluster; only the client construction
  differs. Configure via `RATELIMIT_REDIS` with a seed `host`/`port`, a list of
  `startup_nodes`, or a `url`. Verified against a real 6-node cluster (sliding
  window, fixed window, token bucket, decorator enforcement). Registered as the
  `redis_cluster` alias and exported as `RedisClusterBackend`.
- **`init_client()` seam** on `RedisBackend` and `AsyncRedisBackend` — client
  creation is now an overridable method, so a custom/cluster client only needs to
  override `init_client()` instead of `__init__`/`_reconnect`/`_get_client`.
  Thanks to @zbohm (CZ-NIC) for this refactor (#92). The async `init_client()`
  now covers both the URL and host/port paths.

### Testing

- Unit tests (mocked `RedisCluster`, run everywhere) plus integration tests
  against a real cluster (skipped when none is reachable) in
  `tests/integration/test_redis_cluster.py`, and a manual
  `tests/test_project/scripts/verify_redis_cluster.py`.

## [4.8.0] - 2026-06-04

Adds a **Memcached backend** — the last open item on the backends roadmap and a
direct answer to a user request. Additive and opt-in.

### Added

- **`MemcachedBackend`** (`RATELIMIT_BACKEND = "memcached"`) — clock-aligned
  fixed-window rate limiting on Memcached's atomic `add`/`incr`, for deployments
  that already run Memcached and want distributed limiting without Redis.
  Supports a single server or several nodes (consistent-hashed via
  `pymemcache.HashClient`), honors `fail_open` and the circuit breaker, and
  sanitizes oversized/whitespace keys. Requires the optional `pymemcache`
  dependency (`pip install django-smart-ratelimit[memcached]`); registered as the
  `memcached` alias.
- New optional extra `memcached` (`pymemcache`).
- Docs: a Memcached backend section (`docs/backends.md`) and installation extra.

### Notes

- Memcached has no server-side scripting, so `sliding_window`, `token_bucket`,
  and `leaky_bucket` degrade to fixed-window counting on this backend; use Redis
  or the database backend when you need sliding windows or bucket algorithms.

### Testing

- Unit tests (`tests/unit/backends/test_memcached_backend.py`), real-backend e2e
  + real-life scenario tests (`tests/e2e/test_memcached_e2e.py`: login throttle,
  per-API-key quota, burst, window rollover, fail-open), and a manual
  verification script (`tests/test_project/scripts/verify_memcached.py`). CI
  gains a `memcached` service so the live tests run.

## [4.7.0] - 2026-06-04

Polish release: discoverability and async parity. Additive; no breaking changes.

### Added

- **Top-level re-exports for the v4.x feature APIs.** The dynamic-rules, user-tier,
  group, API-key, analytics, geographic, multi-tenant, GraphQL, and StatsD helpers
  are now importable directly from `django_smart_ratelimit` (and listed in
  `__all__`) for autocomplete, e.g. `from django_smart_ratelimit import geo_key,
  tier_key, get_traffic_summary`. The submodule imports
  (`from django_smart_ratelimit import geo`) still work. Django **model** classes
  remain importable from `django_smart_ratelimit.models` (re-exporting them at the
  top level would touch the app registry too early).
- **Async-native Redis leaky bucket.** `AsyncRedisBackend` gains
  `aleaky_bucket_check` / `aleaky_bucket_info` (same atomic Lua as the sync
  backend), so the dedicated async backend has true atomic leaky-bucket semantics.

### Changed

- Raised the CI coverage floor (`--cov-fail-under`) from 65% to 68%, reflecting
  the measured coverage.

## [4.6.0] - 2026-06-04

Completes the original v2.0 feature roadmap: the handful of items that were
planned but never built. Everything here is additive and opt-in; no existing
behavior changes.

### Added

- **Decorator honors user tiers/overrides** (roadmap 3.3.2) — with
  `RATELIMIT_USE_USER_TIERS = True`, `@rate_limit` now resolves an authenticated
  request to its effective rate (override -> tier -> base) and limits it in a
  per-user bucket, matching the middleware. No-op when the setting is off or the
  decorator uses `adaptive=`.
- **`tiers.tier_key`** (roadmap 3.1.4) — a key function bucketing requests by the
  user's tier (`tier:<name>` / `tier:anonymous` / `tier:default`).
- **`tiers.create_user_override`** (roadmap 3.3.4) — a programmatic helper to
  grant a temporary per-user rate override (validates the rate, defaults to a
  one-hour window).
- **Offender detail + alerting** (roadmap 4.3.2 / 4.3.4) —
  `analytics.get_offender_detail()` (per-key totals, per-path breakdown, recent
  events), a staff-only JSON `offender-detail` view (`dashboard/offender/?key=`),
  `analytics.find_alertable_offenders()` / `send_offender_alerts()` (email +
  webhook, opt-in), and a `ratelimit_alerts` management command for cron.
- **StatsD exporter** (roadmap 5.1.3) — `statsd.StatsDClient` (dependency-free
  UDP) and `statsd.StatsDMetrics` mirroring the Prometheus exporter API,
  configured via `RATELIMIT_STATSD`.
- **Native atomic Redis leaky bucket** (roadmap 5.2.3) — `RedisBackend` now
  implements `leaky_bucket_check` / `leaky_bucket_info` via Lua, so the
  `leaky_bucket` algorithm is atomic on Redis (previously a non-atomic fallback).
- **`adaptive.TimeOfDayIndicator`** (roadmap 5.3.1) — a load indicator that
  reports high load during configured peak hours so adaptive limits tighten on a
  schedule.

### Settings

- `RATELIMIT_STATSD` (StatsD host/port/prefix/enabled).
- `RATELIMIT_ALERT_THRESHOLD`, `RATELIMIT_ALERT_EMAILS`, `RATELIMIT_ALERT_WEBHOOK`
  (offender alerting; alerting is disabled until a threshold is set).

## [4.5.1] - 2026-06-03

Test/packaging update: officially support the latest Python and Django. No
runtime code changes.

### Added

- **Python 3.14** support (classifier + CI matrix + tox).
- **Django 6.0** support (classifier + CI matrix + tox). Django 6.0 requires
  Python 3.12+.
- **Django 5.2** is now actually exercised in CI and tox (it was already
  advertised in the classifiers but never tested).

Verified locally against the latest stack: the full suite (1885 passed, 9
skipped) passes on Python 3.14 with both Django 6.0 and Django 5.2.

### Changed

- CI pins each matrix cell to the latest patch of its Django minor series
  (`Django==X.Y.*`) instead of the `.0` release, so Python 3.14 cells resolve
  Django 5.2.8+ (where 3.14 support landed) and every cell tests current
  security patches.
- `psycopg2-binary` is now installed only on the PostgreSQL coverage cell (other
  cells run on SQLite), avoiding a source build on Pythons without a published
  wheel.

## [4.5.0] - 2026-06-03

Roadmap Phase 5.4-5.6: **geographic**, **multi-tenant**, and **GraphQL** rate
limiting. All three are opt-in and self-contained; external providers
(`geoip2`, `graphene`/`strawberry-graphql`) are optional and imported lazily, so
nothing here changes existing behavior or adds a hard dependency.

### Added

- **Geographic limiting** (`django_smart_ratelimit.geo`) — `geo_key(request)`
  buckets by country (`geo:<CC>` / `geo:unknown`); `get_rate_for_country()`
  resolves a per-country rate from a `{ "CN": "10/h", "*": "50/h" }` mapping
  (with a `"*"` wildcard and a default fallback). Pluggable `GeoProvider`
  interface with a `MaxMindProvider` (GeoLite2/GeoIP2 `.mmdb` via the optional
  `geoip2` package), a `NullGeoProvider`, and `set_geo_provider()` for tests.
- **Multi-tenant limiting** (`django_smart_ratelimit.tenants`) —
  `extract_tenant(request)` resolves a tenant from `request.tenant`
  (django-tenants), an `X-Tenant-ID` header, the authenticated user's
  `tenant_id`, or the Host subdomain; `tenant_key()` buckets by it; the new
  `TenantQuota` model (migration `0007`) supplies a per-tenant rate that
  `resolve_tenant_rate()` applies over the default.
- **GraphQL limiting** (`django_smart_ratelimit.graphql`) — a
  `GrapheneRateLimitMiddleware` that limits only top-level operations (nested
  resolvers are never double-counted) with optional complexity weighting, a
  `make_strawberry_extension()` factory (lazy Strawberry import), and a
  dependency-free `estimate_query_complexity()` heuristic for cost-weighted
  limits.
- Django admin for `TenantQuota`.

### Settings

- `RATELIMIT_GEOIP_PATH` — path to a GeoLite2/GeoIP2 `.mmdb` database (enables
  the MaxMind geo provider; default `None`).

### Packaging

- New optional extras: `geoip` (`geoip2`) and `graphql` (`graphene`).

## [4.4.0] - 2026-06-03

Roadmap Phase 4: **analytics & monitoring** — event logging, aggregations, an
offender report, and a staff dashboard. Opt-in via `RATELIMIT_LOG_EVENTS`; fully
backward compatible.

### Added

- **`RateLimitEvent` model** (migration `0006`) — one row per middleware decision
  (timestamp, key, rule_name, path, method, allowed, count, limit, ip, user_id),
  indexed for time-range / per-key / allowed-vs-blocked reporting. Recorded only
  when `RATELIMIT_LOG_EVENTS = True` (best-effort; logging never breaks a request).
  `RateLimitEvent.cleanup_old(older_than_days=...)` prunes history.
- **Aggregations** (`django_smart_ratelimit.analytics`): `get_traffic_summary()`
  (total / allowed / blocked / block-rate), `get_top_offenders()` (most-blocked
  keys), `get_rule_hit_counts()` (per-rule hits + blocks), and `offenders_csv()`.
- **Dashboard** — a staff-only `RateLimitDashboardView` (dependency-free HTML
  template, date-range filter) and a CSV export view, wired via
  `path("ratelimit/", include("django_smart_ratelimit.urls"))`.
- Read-only Django admin for `RateLimitEvent`.

### Settings

- `RATELIMIT_LOG_EVENTS` (default `False`).

## [4.3.0] - 2026-06-03

Roadmap Phase 3: **user-aware rate limiting** — tiers, Django-group mapping,
per-user overrides, and API keys. Opt-in via `RATELIMIT_USE_USER_TIERS`; fully
backward compatible.

### Added

- **Tiers** — `UserTier` (a `rate_multiplier` and/or per-scope `explicit_limits`)
  and `UserTierAssignment` (assign a user to a tier, with an optional expiry).
  `django_smart_ratelimit.tiers.get_user_tier()` / `apply_tier_to_rate()` /
  `resolve_effective_user_rate()`.
- **Django groups** — `GroupRateLimit` maps an `auth.Group` to a tier;
  `groups.get_tier_from_groups()` resolves a user's tier from their groups (used
  as the fallback when there's no explicit assignment) and `groups.group_key()` is
  a group-based key function.
- **Per-user overrides** — `UserRateLimitOverride`, a time-bounded
  (`starts_at`/`expires_at`) per-user rate that takes precedence over tiers; a
  scope-specific (`rule_name`) override beats a blanket one.
- **API keys** — an optional `APIKey` model (key → user/tier), plus
  `api_keys.extract_api_key()` (header / query / Bearer), `get_api_key_record()`
  (with `last_used_at` touch), `api_key_key()` key function, and
  `get_api_key_tier()`.
- **Middleware integration** — with `RATELIMIT_USE_USER_TIERS = True`, an
  authenticated request is resolved at its effective rate (override → tier → base)
  **and limited in its own per-user bucket**, so users at different tiers sharing
  an IP don't interfere. Anonymous requests are unaffected.
- Django admin for all five models. Migration `0005`.

### Settings

- `RATELIMIT_USE_USER_TIERS` (default `False`).

## [4.2.0] - 2026-06-03

Roadmap Phase 2: **dynamic, database-backed rate-limit rules** — define and change
limits at runtime (Django admin or ORM) without a redeploy. Opt-in and fully
backward compatible.

### Added

- **`RateLimitRule` model** — a rule targets requests by `path_pattern` (regex) and
  `method`, and carries a `rate`, `key`, `algorithm`, `block`, `is_active` and
  `priority`. The `rate` string and `path_pattern` regex are validated on save.
  Migration `0004`.
- **`RuleEngine`** (`django_smart_ratelimit.rules`) — matches a request to the
  highest-priority active rule, with a short cache (bounded by
  `RATELIMIT_RULE_CACHE_TIMEOUT`, default 60s) that is invalidated automatically on
  rule save/delete, so edits take effect immediately.
- **Django admin** — `RateLimitRuleAdmin` (create/edit rules, bulk enable/disable
  actions) and a read-only `RateLimitCounterAdmin` for monitoring live counters.
- **Middleware integration** — set `RATELIMIT_USE_DYNAMIC_RULES = True`; a matching
  `RateLimitRule` then overrides the static `RATE_LIMITS` / `DEFAULT_RATE` for that
  request (honoring the rule's rate, key, and `block`). When no rule matches, the
  static configuration applies as before.
- **`ratelimit_reload_rules`** management command to force a rule-cache reload.

### Settings

- `RATELIMIT_USE_DYNAMIC_RULES` (default `False`) and `RATELIMIT_RULE_CACHE_TIMEOUT`
  (default `60`).

## [4.1.0] - 2026-06-03

Closes the design-level backlog carried since v4.0.2: correct Prometheus
auto-instrumentation, atomic database rate limiting under concurrency, and a
batch of correctness hardening. No breaking API changes; new regression tests in
`tests/e2e/test_v4_1_0_regressions_e2e.py`.

### Fixed

- **Prometheus auto-instrumentation now records denials.** `PrometheusMetricsMiddleware`
  read a non-existent `request.ratelimit.limited` / `backend`, so every request —
  including 429s — was recorded as `result="allowed", backend="unknown"`. It now
  reads the context's `allowed` / `backend_name`, and uses the rate-limit
  `check_duration` for the duration metric instead of the whole-request time. The
  decorator also attaches `request.ratelimit` on the token-bucket, leaky-bucket and
  async paths (previously only the sync window path), so auto-instrumentation works
  uniformly. (Removes the strict `xfail` shipped in v4.0.2.)
- **Database `sliding_window` is now atomic under concurrency.** The
  create-then-count increment took no per-key lock, so under READ COMMITTED
  (PostgreSQL / MySQL default) simultaneous requests each missed the other's
  uncommitted insert and all admitted — letting the limit be exceeded by the number
  of in-flight requests (an exploitable bypass for e.g. login throttling). It now
  takes a per-key advisory lock (`pg_advisory_xact_lock` on PostgreSQL, `GET_LOCK`
  on MySQL); SQLite serializes writers already. Verified against real PostgreSQL
  (30 concurrent @ limit 10: was 30 admitted, now exactly 10). CI now runs the suite
  against a PostgreSQL service so this is exercised continuously.
- **Token/leaky bucket no longer mis-limit on a wall-clock step backward.** Elapsed
  time is clamped at zero, so an NTP correction (etc.) can no longer drain a token
  bucket or fill a leaky bucket and spuriously reject traffic.
- **Async middleware header merge.** `RateLimitMiddleware.__acall__` now applies the
  same "more restrictive wins" header merge as the sync path, and both tolerate a
  response that sets `X-RateLimit-Limit` without `-Remaining` (was
  `int(float("inf"))` → `OverflowError`).
- **`AdaptiveRateLimiter.add_indicator` / `remove_indicator`** now mutate the
  indicator list under the same lock the load calculation iterates under (was a
  "list changed size during iteration" risk on the request path).

### Changed

- **Leaky-bucket config is validated.** A negative `leak_rate` (or non-positive
  `bucket_capacity`) now raises `ImproperlyConfigured`, matching token-bucket
  validation.
- **Counter/bucket integer fields widened to `BigInteger`** (`count`, `bucket_size`,
  `bucket_capacity`) so a very large limit no longer overflows on PostgreSQL/MySQL.
  Includes migration `0003`.

### Added

- New end-to-end coverage: exact-admission concurrency on PostgreSQL, unicode /
  very-long key values, MultiBackend `round_robin` distribution, and failover to a
  second LIVE store (Redis-primary → MongoDB-fallback).

### Notes

- **MultiBackend failover accuracy** is now documented rather than code-changed:
  with independent backends, counters are not synchronized, so a failover may
  briefly over- or under-count. The clean fix (shared/replicated state) is a larger
  redesign; until then, use backends that share storage for strict accuracy.
- A few low-impact items remain intentionally deferred (the unused `timed`
  performance decorator, an opt-in `PerformanceMonitor` lock, a dead async
  event-loop guard, and the `_aincr_with_cost` capability probe).

## [4.0.4] - 2026-06-02

A third review pass focused on the paths the first two didn't deeply cover (async,
under-reviewed modules, observability internals, ops, input validation, docs). The
core sync path was confirmed clean; this fixes the real issues found elsewhere. Each
fix ships with a regression test (`tests/e2e/test_review3_regressions_e2e.py`).

### Fixed

- **Async Redis backend diverged from the sync backend.** `AsyncRedisBackend` defaulted
  `key_prefix` to `"rl:"` and `algorithm` to `"sliding_window"` and never read settings,
  while the sync `RedisBackend` reads `RATELIMIT_KEY_PREFIX` / `RATELIMIT_ALGORITHM`. So a
  client alternating between a sync `@rate_limit` endpoint and an async `@aratelimit`
  endpoint for the same key got two independent counters (~2x the intended limit), a
  custom `RATELIMIT_KEY_PREFIX` was silently dropped on the async path, and the two paths
  could run different algorithms. The async backend now reads the same settings and applies
  the fixed-window clock-alignment key suffix, so sync and async share one keyspace.
- **`RateLimitConfigManager` mutated the shared settings config dict.** For a config loaded
  from `RATELIMIT_CONFIG_*`, a per-call override (`get_config(name, rate=...)`) updated the
  cached settings dict in place, leaking that override into every subsequent lookup of the
  same config. It now copies before applying overrides.
- **`MetricsCollector` could grow without bound.** With `RATELIMIT_COLLECT_METRICS=True`,
  per-key history was kept in a dict with no cap on the number of keys, so per-IP limiting
  on a public endpoint leaked memory proportional to unique clients. Keys are now
  LRU-bounded (aggregate counters remain exact).
- **`MultiBackend` leaked its background health-check thread.** The daemon thread had no
  stop hook, so it ran until interpreter exit and could write to stderr during teardown
  (an intermittent process abort, `_enter_buffered_busy`). `MultiBackend` now has a
  `shutdown()` method, and both it and `MemoryBackend` register for `atexit` cleanup, so
  their daemon threads are stopped before interpreter teardown.

### Changed

- **`parse_rate` rejects a negative limit** (e.g. `"-5/m"`) with a clear
  `ImproperlyConfigured` instead of silently becoming a deny-everything limiter with a
  negative `X-RateLimit-Limit` header.
- **`RateLimitMiddleware` validates `DEFAULT_RATE` and `RATE_LIMITS` at startup.** A
  malformed rate string now raises at construction (fail fast) rather than returning a 500
  on every matching request.
- **The MongoDB backend honors a full connection `uri`.** A configured `uri` was previously
  ignored and the backend connected to `host`/`port` (defaulting to localhost); it now
  takes precedence. Docs updated; the middleware `SKIP_PATHS` / `RATELIMIT_ENABLE`
  documentation was corrected (the old docs named non-existent `excluded_paths` / `enabled`
  middleware keys).
- **`ratelimit_cleanup --batch-size`** now rejects a non-positive value with a clear error
  instead of crashing (negative) or silently deleting nothing (zero).

### Notes

- Still deferred (design-level, tracked): database `sliding_window` atomicity under
  Postgres/MySQL concurrency, `MultiBackend` failover double-count, the `PrometheusMetrics`
  auto-instrument `xfail`, and assorted LOW items (async middleware header merge, clock-step
  bucket clamp, etc.).

## [4.0.3] - 2026-06-02

A correctness and security patch fixing real bugs surfaced by a deep, adversarially
verified review of the library source. Every fix ships with a regression test
(`tests/e2e/test_deep_review_regressions_e2e.py`). No public API changed.

### Security

- **`get_tenant_key` no longer trusts a client-supplied tenant over the
  authenticated user.** It read `?tenant_id=` (and a request header) *before* the
  authenticated user's tenant, so an authenticated user could rate-limit as — and
  exhaust the bucket of — any tenant they named, or sidestep their own limit by
  varying the value. The authenticated user's tenant is now authoritative; the
  query parameter/header is consulted only when the request carries no
  authenticated tenant.
- **A malformed inline CIDR in `ALLOW_LIST` / `DENY_LIST` now fails fast.**
  Previously a single bad entry (e.g. `10.0.0.0/33`) made `apply_policy_lists`
  swallow the parse error and drop the whole list, silently failing **open** on
  every request even under fail-closed expectations. The middleware and DRF
  throttle now parse their policy lists **once at construction**, so a malformed
  entry raises immediately and a URL/file-backed feed is no longer re-fetched on
  every request (the decorator already parsed once).
- **IPv4-mapped IPv6 addresses now match IPv4 list entries.** A deny entry
  `1.2.3.4` was bypassed when the client address arrived as `::ffff:1.2.3.4`;
  `IPList.contains` now normalizes the mapped form before matching.

### Fixed

- **MongoDB `fixed_window` enforced nothing when `RATELIMIT_ALIGN_WINDOW_TO_CLOCK`
  was `False`.** The counter document was keyed on a per-request microsecond
  timestamp, so every request inserted a fresh `count=1` document (and grew the
  collection unbounded). The fixed-window counter is now always clock-aligned, as
  the database backend already is.
- **The DRF throttle ignored its declared `algorithm`.** `SmartRateLimitThrottle`
  always window-counted via `backend.incr`, so `algorithm="token_bucket"` /
  `"leaky_bucket"` silently behaved as a sliding window. The throttle now
  dispatches to the same token/leaky-bucket logic the decorator uses (honoring an
  optional `algorithm_config`).
- **`CircuitBreakerError` was two unrelated classes.** The package exported
  `exceptions.CircuitBreakerError` while the breaker raised
  `circuit_breaker.CircuitBreakerError`, so `except CircuitBreakerError` on the
  public export never caught an open circuit. The raised class is now a subclass
  of the exported one (all context fields preserved).
- **Sync token-bucket / leaky-bucket 429s carried no rate-limit headers.** The
  blocking path returned a bare 429 with no `Retry-After` / `X-RateLimit-*`,
  unlike the window algorithms and the async path. Headers are now emitted on
  these 429s too.
- **Redis `fixed_window` 429s carried no `Retry-After` / `X-RateLimit-Reset`.**
  `get_reset_time` read the bare key while the clock-aligned counter lives under a
  time-bucketed key, so it returned `None`; the decorator now computes the
  deterministic window reset (and resolves the backend algorithm regardless of
  whether the backend names it `algorithm` or `_algorithm`).

### Notes

- The deep review also confirmed two design-level issues left for a future
  release: the database `sliding_window` increment is non-atomic under concurrency
  on Postgres/MySQL (over-admission; SQLite serializes writes so it is unaffected),
  and `MultiBackend` can double-count an `incr` across a failover. A separate
  finding — that `PrometheusMetricsMiddleware` records denials as allowed — remains
  documented as a strict `xfail` from v4.0.2.

## [4.0.2] - 2026-05-31

### Fixed

- **MongoDB `get_reset_time()` returned a wrong epoch on non-UTC hosts.** PyMongo
  reads stored datetimes back as naive (UTC) values; calling `.timestamp()` on a
  naive datetime makes Python assume the host's *local* timezone, skewing the
  result by the host's UTC offset. The `X-RateLimit-Reset` header and the DRF
  throttle `Retry-After` were therefore off by hours whenever the server's clock
  was not set to UTC. The value is now made UTC-aware before conversion. (The
  existing window-expiry comparison already used the UTC-aware helper, so only
  the returned timestamp was affected.)
- **Redis `reset()` did not clear fixed-window or token-bucket keys.** Clock-
  aligned fixed-window counters are stored at `<key>:<bucket>` and token buckets
  at `<key>:token_bucket`, but `reset()` deleted only the bare key, so a reset
  left those counters in place. It now also scans and deletes the suffixed key
  family. (Sliding-window keys, stored under the bare key, were already cleared.)

Both bugs were surfaced by the new real-backend end-to-end suite (`tests/e2e/`),
which exercises every public-usage API against live Redis, MongoDB, and the test
database — no backend mocking — across all four algorithms. Mock-based unit tests
could not have caught either, since neither the timezone round-trip nor the real
key layout is exercised against a mock.

## [4.0.1] - 2026-05-30

### Fixed

- **Redis token bucket with `refill_rate=0`.** The native Redis Lua script
  computed the key TTL as `bucket_size / refill_rate`, which is infinite when
  `refill_rate=0` (a never-refilling bucket — a valid config the memory and
  database backends already handle). Redis then raised "value is not an integer
  or out of range" on `EXPIRE`, and the decorator silently fell back to window
  counting. The script now uses a fixed TTL and avoids the divide-by-zero. Found
  via a manual cross-backend sweep of the token-bucket feature.

## [4.0.0] - 2026-05-30

A consolidation release that pays down accumulated debt surfaced by a full-repo
audit: dead code removed, evaluation paths brought to feature parity, the hot
path made faster, proxy-trust hardened, and the type/CI/security tooling tightened.
Existing `@rate_limit`, `RateLimitMiddleware`, and the DRF throttles keep working;
the breaking changes are packaging-metadata and security-default tightening, all
listed below. See `MIGRATION.md` for upgrade notes.

### Added

- **DRF throttle parity with the decorator.** `SmartRateLimitThrottle` (and its
  subclasses) now support `allow_list` / `deny_list` CIDR policy lists and
  `shadow` mode as class attributes, so a deny-list or a shadow rollout works the
  same way under DRF throttling as it does under `@rate_limit`.
- **`RATELIMIT_POLICY_FAIL_CLOSED`** setting (default `False`): when `True`, a
  deny-list whose backing file/URL fails its initial load denies requests instead
  of failing open.
- **Time-based expiry for in-memory token buckets** so idle buckets are reclaimed
  proactively rather than only under LRU pressure.
- New documentation pages for the **DRF integration** and **observability**
  (OpenTelemetry + Prometheus), a runnable **`examples/`** tree, and a `[docs]`
  install extra.

### Changed

- **Performance:** `get_settings()` is now cached (and invalidated on the Django
  `setting_changed` signal), removing a per-request rebuild that scanned the
  settings module; CIDR allow/deny lists are parsed once at decoration time
  instead of on every request. Together these roughly halve the decorator's
  per-request overhead.
- The standalone async `@aratelimit` decorator is documented as window-counting
  only; use `@rate_limit` on an `async def` view for token/leaky bucket semantics.
- The `[dev]` extra is now self-sufficient (installs the optional backends/observability
  deps needed to run the full test suite); `mypy` and `django-stubs` are pinned to
  compatible ranges; `bump2version` was dropped in favor of commitizen.

### Security

- **Invalid `RATELIMIT_TRUSTED_PROXIES` now fails secure.** A misconfigured
  (unparseable) trusted-proxy list keeps the request in trusted-proxy mode and
  uses `REMOTE_ADDR`, rather than silently reverting to trusting client-supplied
  forwarded headers.
- Client-IP reads in `logging` and `auth_utils` (`is_internal_request`,
  `extract_user_identifier`) now route through `policy.get_client_ip`, so logged
  and bypass-decision IPs honor `RATELIMIT_TRUSTED_PROXIES`.
- `URLBackedIPList` hardening: a warning on non-TLS (`http://`) feeds and a
  bounded response read.
- `get_jwt_key` / `extract_jwt_claim` docstrings now state loudly that the token
  is not signature-verified and the claim is attacker-controllable.

### Removed

- **EOL `Framework :: Django :: 4.0` and `:: 4.1` classifiers** (the test matrix
  no longer covers them); added `:: 5.2`.
- The stale root `requirements.txt` (its roles moved to package extras / the
  readthedocs config) and a dead `.bandit` config file.
- Dead, zero-reference infrastructure in `backends/utils.py` (an unused backend
  registry, connection-pool/metrics-collector/health-monitor/operation-timer
  helpers, and `merge_rate_limit_data`).

### Fixed

- The ~12 latent type errors in `prometheus.py` / `observability/otel.py` that
  only appear when the optional `prometheus-client` / `opentelemetry` packages
  are installed; the CI `mypy` job now type-checks with those extras present.

### CI / tooling

- `mypy` runs with the optional integrations installed (so the observability
  modules are actually type-checked) and is pinned; the deprecated `safety check`
  is replaced by `pip-audit`; publish-workflow actions are pinned to commit SHAs;
  coverage is gated with `--cov-fail-under`.

## [3.1.0] - 2026-05-30

### Added

- **Configurable proxy trust for client IP extraction.** New settings
  `RATELIMIT_TRUSTED_PROXIES` (a list of IP/CIDR strings) and
  `RATELIMIT_TRUST_FORWARDED_HEADERS` (bool). When `RATELIMIT_TRUSTED_PROXIES`
  is set, the forwarded headers (`X-Forwarded-For`, `CF-Connecting-IP`,
  `X-Real-IP`) are honored only for requests that arrive from a trusted proxy,
  and the real client is taken as the right-most non-trusted entry of the
  `X-Forwarded-For` chain. The default behavior is unchanged and backward
  compatible (forwarded headers are trusted) until you opt in. A new public
  helper, `django_smart_ratelimit.policy.get_client_ip`, centralizes the logic;
  `get_ip_key` and the CIDR allow/deny lists now share it so the rate-limit key
  and policy lists always agree on the client IP.
- **Async support for the token-bucket and leaky-bucket algorithms.**
  `@rate_limit(..., algorithm="token_bucket")` (and `leaky_bucket` on backends
  with native support, e.g. the database backend) are now honored on async
  views — the algorithm check runs off the event loop via `sync_to_async`.
  Previously async views silently fell back to window counting. Async views on
  a backend without native leaky-bucket support still warn and use window
  limiting.

### Security

- IP-based limits and CIDR allow/deny lists can no longer be bypassed by a
  spoofed `X-Forwarded-For` (or `CF-Connecting-IP` / `X-Real-IP`) header once
  `RATELIMIT_TRUSTED_PROXIES` is configured. A direct (non-proxied) client's
  forwarded headers are ignored, and a client cannot move the result by
  prepending fake entries to the chain. See the deployment docs for setup.

## [3.0.0] - 2026-05-30

This is a major release that consolidates and hardens the v2.x runtime. Existing
`@rate_limit(...)` and `RateLimitMiddleware` call-sites keep working unchanged;
new keyword arguments are all optional. See `MIGRATION.md` for upgrade notes.

### Added

- **Shadow mode** (`shadow=True` on the decorator and `SHADOW` in the
  middleware config). Requests that would have been blocked are allowed
  through and logged with a `SHADOW_RATE_LIMIT_BLOCK` event plus an
  OpenTelemetry `ratelimit.shadow.block` attribute. Use this to validate a
  new limit in production before flipping enforcement on.
- **Cost-based (weighted) limiting** (`cost=<int | callable>` on the
  decorator). Expensive operations can consume more than one token per
  request. The cost may be a constant int or a callable `f(request) -> int`.
  Values are clamped to a minimum of 1 so `cost=0` cannot be used to bypass
  the limiter. Backends that don't natively accept a cost fall back to a
  loop of single-token increments so weighted limits still work end-to-end.
- **CIDR allow-lists and deny-lists** (`allow_list=` / `deny_list=` on the
  decorator, `ALLOW_LIST` / `DENY_LIST` in `RATELIMIT_MIDDLEWARE`). Accepts
  `IPList` instances, iterables of CIDR strings, file paths, or URLs.
  Deny always takes precedence over allow. Evaluated before any backend
  work so deny-listed clients never touch the cache.
- **DRF throttle adapter** at `django_smart_ratelimit.integrations.drf`.
  Three ready-to-use classes (`UserRateLimitThrottle`,
  `AnonRateLimitThrottle`, `ScopedRateLimitThrottle`) plus a
  `SmartRateLimitThrottle` base you can subclass.
- **pytest fixtures** at `django_smart_ratelimit.testing`, auto-registered
  via the `pytest11` entry point so your test project picks them up with
  zero configuration.
- **OpenTelemetry exporter** at `django_smart_ratelimit.observability`.
  Emits a span and metrics per rate-limit decision, covering both
  enforcement and shadow paths.
- **Shared v3 pipeline** (`django_smart_ratelimit.pipeline`) exposing
  `resolve_effective_rate`, `apply_policy_lists`, `handle_shadow_decision`,
  and the `POLICY_ALLOW` / `POLICY_DENY` / `POLICY_CONTINUE` sentinels.
  Third-party middlewares and adapters can now reuse the same evaluation
  primitives the built-in decorator uses.
- **`ratelimit` alias** for the `rate_limit` decorator to match
  `django-ratelimit` naming conventions, with the full v3 signature.
- **`drf` install extra** (`pip install django-smart-ratelimit[drf]`) that
  pulls in Django REST Framework for the throttle adapter. It is also part of
  the `all` extra.
- **`leaky_bucket` is now a first-class decorator algorithm.**
  `algorithm="leaky_bucket"` (or `Algorithm.LEAKY_BUCKET`) is dispatched to the
  leaky-bucket implementation on backends with native support (the database
  backend); other backends log a warning and fall back to window limiting.
  `Algorithm.LEAKY_BUCKET` was added to the enum and accepted by config
  validation.
- **Enum documentation.** The `Algorithm` and `RateLimitKey` enums are now
  documented across the README and docs, including that `RateLimitKey.HEADER`
  and `RateLimitKey.PARAM` are prefixes (e.g. `f"{RateLimitKey.HEADER}:X-Api-Key"`).
- Integration tests for shadow mode, cost limiting, CIDR lists, and key
  validation; unit tests for the pipeline module.

### Changed

- **Empty keys now raise** `KeyGenerationError` instead of silently
  collapsing every caller onto the empty-string bucket. Previously a key
  function that returned `""` or `None` would rate-limit the entire service
  as if it were a single client — a dangerous footgun. Pass
  `validate_key=False` to `resolve_effective_rate` if you need the old
  behavior in custom pipelines.
- **Generic token-bucket fallback is now serialized within-process** via a
  per-key `threading.Lock`. Backends intended for multi-process production
  use must still implement an atomic `token_bucket_check` — documented
  explicitly in the docstring. This closes the within-process race without
  pretending to solve the cross-process one.
- **Reset times for first-request-aligned windows are cached per key** so
  repeat callers within the same window see a stable `X-RateLimit-Reset`
  and `Retry-After` instead of a value that drifts forward on each call.
  Clock-aligned reset times were already stable and are unchanged.
- DRF throttle callable attributes (`rate`, `cost`, `key_func`) are now
  accessed through `type(self)` to bypass Python's method-binding so a
  plain function assigned as a class attribute receives
  `(throttle, request)` rather than an extra bound `self`.
- **CI**: the test matrix now pins Django in the same install command as the
  package so the new `djangorestframework` extra cannot pull Django forward off
  the matrix version; bumped `codecov/codecov-action` 5 to 6,
  `softprops/action-gh-release` 2 to 3, and `mkdocs-material` to `>=9.7.6`.

### Fixed

- DRF throttle `wait()` now returns a non-`None` value on the block path
  (it previously only cached `_last_reset_time` on the allow path).
- DRF throttle `allow_request()` tolerates invalid rate strings and
  backend exceptions instead of blowing up — invalid rate logs a warning
  and allows the request; backend errors honor `fail_open` via
  `getattr(backend, "fail_open", True)`.
- DRF test state no longer leaks across test cases: `setUp`/`tearDown` now
  clear the backend singleton and its counters.

The following were found and fixed during the pre-release review pass:

- **Out-of-the-box failure**: when `RATELIMIT_BACKEND` was unset, the default
  backend path was unimportable and `get_backend()` raised
  `ImproperlyConfigured`. The default now correctly resolves to the in-memory
  backend.
- **Redis fail-open could 500 instead of allowing**: when retries were
  exhausted the backend returned `None`, which then crashed callers doing a
  numeric comparison. It now raises so each method's `fail_open` path runs (and
  the circuit breaker can see the failure).
- **Redis fixed-window reads/clears used the wrong key**: in clock-aligned
  `fixed_window` mode, `incr()` wrote to a time-bucketed key while `get_count()`
  and `reset()` used the bare key. They now target the same key.
- **MultiBackend fail-open crash**: `increment()` returned `None` (not a tuple)
  when every backend was down with `fail_open=True`, crashing the caller on
  unpack. It now returns a valid allow tuple; `cleanup_expired()` returns `0`.
- **Circuit breaker**: the `OPEN -> HALF_OPEN` probe is now counted against
  `half_open_max_calls` (it previously admitted one extra probe), and the
  decision/transition paths are guarded by the breaker lock. Redis-backed
  state now expires the `failures`/`last_failure` keys with the state key.
- **Async decorator**: non-blocking mode (`block=False`) now sets
  `request.rate_limit_exceeded` like the sync path; `aratelimit()` honors
  `fail_open` instead of always failing open; and selecting a `token_bucket`/
  `leaky_bucket` algorithm on an async view logs a warning (window counting is
  used — async algorithm dispatch is a known limitation).
- **Key resolution**: `key="user_or_ip"` (and `RateLimitKey.USER_OR_IP`) now
  resolve to the user-or-IP key instead of collapsing every request onto one
  global bucket; `param:` is accepted as an alias of `get:`.
- **Algorithm edge cases**: token-bucket/leaky-bucket now honor an explicit
  `0` for `initial_tokens`/`bucket_size`/`refill_rate`/`leak_rate` rather than
  treating it as "unset".
- **Prometheus**: the high-cardinality rate-limit `key` was removed from metric
  labels (it allowed unbounded series growth / memory exhaustion), the
  no-`prometheus_client` fallback no longer stores unbounded per-observation
  lists, and metric initialization is lock-protected.
- **Divide-by-zero guards**: `ConnectionCountIndicator` (`max_connections=0`)
  and `RateLimitTokenBucket.time_until_tokens` (`refill_rate=0`).
- **OpenTelemetry**: `record_check()` reuses a cached meter/tracer instead of
  constructing new instruments on every call.
- **MongoDB**: the fixed-window upsert retries on a concurrent-first-hit
  `DuplicateKeyError` instead of surfacing it.
- **Health check** reports a backend as unhealthy when its store is unreachable
  even if `fail_open=True` (the fail-open value previously masked the outage).
- The in-memory backend's cleanup thread is now stopped when the backend cache
  is cleared (no leaked daemon threads), and `time_aware_key` uses UTC so the
  window is consistent across servers.
- The DRF integration module now imports cleanly without Django REST Framework
  installed (instantiating a throttle without it raises a helpful `ImportError`).

### Removed

- Dead, unused `conf.py` module (its defaults contradicted the real `config.py`).

### Migration

- **If you relied on empty keys being a valid bucket**, pick a concrete
  placeholder (e.g. `"anonymous"`) or raise from your key function to
  skip rate limiting explicitly.
- **Nothing else is required.** All new parameters default to their
  pre-v3 behavior.

## [2.2.1] - 2026-04-08

### Fixed

- **NoScriptError Handling**: Fixed exception hierarchy bug in sync and async Redis backends where generic `RedisError` catch masked the specific `NoScriptError` handler (#62)

### Added

- **PEP 561 Support**: Added `py.typed` marker file for mypy and other type checkers (#63)

### Changed

- **CI**: Bumped `actions/checkout` from 4 to 6, `release-drafter` from 6 to 7, `actions/upload-artifact` from 6 to 7 (#59, #60, #61)
- **Documentation**: Comprehensive documentation cleanup, removed all emojis, updated to reflect v2.2.0 features (#58)

## [2.2.0] - 2026-03-26

### Added

- **Structured JSON Logging**: ELK/Datadog/Splunk-compatible structured log output with thread-local request context, builder pattern for log events, and Django settings integration (`RATELIMIT_LOGGING`). Disabled by default (opt-in).

## [2.1.0] - 2026-03-25

### Added

- **Prometheus Metrics**: Built-in `/metrics` endpoint with fallback metrics and optional `prometheus-client` integration.
- **Leaky Bucket Algorithm**: Queue-based smoothing algorithm.
- **Database Backend**: Django ORM backend for persistence.
- **Adaptive Rate Limiting**: Load-based dynamic rate adjustment with CPU, memory, latency, and custom indicators.
- **Type-Safe Enums**: `Algorithm` and `RateLimitKey` enums for configuration.
- **Custom Response Handlers**: Per-decorator response callbacks.
- **Custom Time Windows**: Flexible window configuration.

## [2.0.0] - 2026-03-24

### Breaking Changes

- Major version bump consolidating all v2.x features. See migration guide in docs.

## [1.0.3] - 2026-01-18

### Fixed

- **Public API Export**: Added `is_ratelimited` to `__all__` to ensure it is properly exported as part of the public API.

### Changed

- **CI Improvements**: Benchmark tests now skip on PRs for faster feedback; full benchmarks run on main branch only.
- **Tooling**: Added Release Drafter for automated release notes, TestPyPI publishing step, and conventional commit enforcement.
- **Logging**: Changed default backend operation log level from INFO to DEBUG to reduce console noise.

## [1.0.2] - 2026-01-15

### Added

- **Comprehensive Test Suite**: Added tox.ini for multi-version testing (Python 3.9-3.13, Django 3.2-5.1).
- **Parallel Test Runner**: Added `run_parallel_tests.py` for parallel tox/docker test execution with live status display.
- **Documentation Hosting**: Added ReadTheDocs and MkDocs configuration for hosted documentation.
- **CI Improvements**: Added GitHub Actions workflow for integration tests across backend matrix.

### Fixed

- **MongoDB Backend**: Fixed `w="majority"` write concern issue for standalone MongoDB instances.

## [1.0.1] - 2026-01-14

### Added

- **`ratelimit` Alias**: Added `ratelimit` as an alias for `rate_limit` decorator to match the naming convention of `django-ratelimit` and other rate limiting libraries. Both `@ratelimit` and `@rate_limit` are now supported.

## [1.0.0] - 2026-01-14

### Added

- **Window Alignment Configuration**: New `RATELIMIT_ALIGN_WINDOW_TO_CLOCK` setting to control whether rate limit windows align to clock boundaries (default: `True`) or start from the first request (`False`).

### Breaking Changes

This is a major re-architecture of the library. This version is not backward compatible with 0.x.

- **Removed Database Models**: `RateLimitRule` and `RateLimitEntry` models have been removed from the core package.
- **Removed Database Backend**: The `DatabaseBackend` has been moved to the `django-smart-ratelimit-pro` package.
- **Removed Django Admin Integration**: Rate limit configuration via Django Admin is no longer available in the core package.
- **Removed Management Commands**: `cleanup_ratelimit` command has been removed.

**Migration Path**:

- If you rely on database-backed rate limits, dynamic configuration, or dashboards, install [django-smart-ratelimit-pro](https://github.com/YasserShkeir/django-smart-ratelimit-pro).
- If you only use decorators (`@rate_limit`), Redis, memory, or MongoDB backends defined in code/settings, you can upgrade safely but check your settings.

## [Beta] - Pre-1.0.0

The following features were introduced during the beta development phase leading up to the 1.0.0 release.

### Fixed

- **Decorator**: Fixed `@ratelimit_batch` to correctly respect the `group` parameter in configuration dictionaries, preventing key collisions when multiple limits use the same key function.

### Architecture and Improvements

- **Dependency Injection**: Replaced direct Django settings access with a centralized `RateLimitSettings` class, improving testability and modularity.
- **Backend Factory**: Implemented a factory pattern for backend instantiation, supporting custom plugins via entry points.
- **Multi-Backend**: Improved `MultiBackend` with better thread safety (locking) and resource management.
- **Circuit Breaker**: Added distributed state support using Redis for the circuit breaker pattern.
- **Context Object**: Added `request.ratelimit` context object for accessing rate limit data directly in views.

### Performance

- **Async Support**: Full support for asynchronous views and middleware via `@aratelimit` and `AsyncRedisBackend` (using `redis.asyncio`).
- **Batch Operations**: Added `check_batch` backend method and `@ratelimit_batch` decorator for high-performance multi-key checks.
- **Memory Optimization**: Optimized `MemoryBackend` using `__slots__` and efficient structure interactions to reduce overhead.
- **Database Optimizations** (Moved to Pro): Implemented bulk deletes, atomic increments, and caching for the database backend before it was moved to the Pro package.

### Security and Reliability

- **Fail-Open Mechanism**: Implemented configurable fail-open behavior (`RATELIMIT_FAIL_OPEN=True`) to ensure backend errors do not block legitimate traffic.
- **Standardized Exceptions**: Introduced a consistent exception hierarchy (`BackendError`, `ConfigurationError`, `CircuitBreakerOpen`) for better error handling.
- **Cleanup**: Added background cleanup threads for the memory backend to prevent memory leaks.

### Fixed

- **Rate Limiting Accuracy**: Fixed issues with hardcoded periods in `get_count()` methods.
- **Concurrency**: Resolved thread-safety issues in `MultiBackend` round-robin selection.
- **Sliding Window**: Improved boundary handling for the sliding window algorithm.
- **Code Quality**: Addressed numerous linting warnings, added type hints (strict mypy), and standardized formatting.
