# Error Handling & Security

## Error Handling

Django Smart Ratelimit provides robust error handling to ensure your application remains stable even if the rate limiting backend fails.

### Handling Strategy

- **Fail-Closed (Default)**: If the backend fails, requests are denied to protect your application.
- **Fail-Open**: Configure `RATELIMIT_FAIL_OPEN = True` to allow requests when the backend is unavailable.
- **Circuit Breaker**: Automatically detects backend failures and temporarily disables rate limiting to prevent cascading failures.
- **Custom Handlers**: Return your own response (e.g., JSON) when the backend fails (`RATELIMIT_EXCEPTION_HANDLER`) or when a request is over its limit (`RATELIMIT_RESPONSE_HANDLER`, or `response_callback=` on the decorator).

## Security: Fail-Open Mechanism

The library supports a "fail-open" security model. This means that if the rate limiting backend becomes unavailable (e.g., database connection failure, deadlock), the system can be configured to:

1.  **Log the error**: The failure is logged with full traceback for debugging.
2.  **Allow the request**: The request is allowed to proceed to avoid blocking legitimate traffic during infrastructure issues.
3.  **Degrade gracefully**: The application continues to function, albeit without rate limiting protection for that specific request.

This behavior is controlled via the `RATELIMIT_FAIL_OPEN` setting (default: `False`). Set it to `True` to enable fail-open behavior.

```python
# settings.py
RATELIMIT_FAIL_OPEN = True  # allow requests when the backend is unavailable
```

## Custom Exception Handler

When a backend raises an error and fail-open is disabled, the request is routed
through an exception handler. By default this logs the error (with traceback)
and returns a 429 response. Override it with `RATELIMIT_EXCEPTION_HANDLER`, set
to the dotted import path of a callable.

The handler receives the request and the raised exception and must return an
`HttpResponse`:

```python
# myapp/handlers.py
from django.http import JsonResponse


def ratelimit_exception_handler(request, exception):
    return JsonResponse(
        {"error": "rate limiting temporarily unavailable"},
        status=503,
    )
```

```python
# settings.py
RATELIMIT_EXCEPTION_HANDLER = "myapp.handlers.ratelimit_exception_handler"
```

A separate `RATELIMIT_RESPONSE_HANDLER` (also a dotted path, or a template name)
customizes the response returned when a request is actually rate limited, as
opposed to when the backend errors. The decorators and the middleware use it. In
the middleware no view has run yet, and `request.user` is only set if
`AuthenticationMiddleware` comes first.

### RFC 9457 problem details

For an API that answers errors with `application/problem+json`:

```python
RATELIMIT_RESPONSE_HANDLER = "django_smart_ratelimit.responses.problem_details"
```

```json
{
  "type": "about:blank",
  "title": "Too Many Requests",
  "status": 429,
  "detail": "Request limit exceeded. Please try again later."
}
```

For one view, pass `response_callback=problem_details` (import it from
`django_smart_ratelimit`). DRF throttles raise DRF's own `Throttled` exception,
so their body comes from your DRF exception handler.

## Circuit Breaker Protection

Automatic failure detection and recovery for backend operations to ensure system reliability.

The breaker in front of storage is used by the Redis backends only (`redis`,
`async_redis` and `redis_cluster`). The memory, database, MongoDB, Memcached and
multi backends do not consult it; their errors go straight to
`RATELIMIT_FAIL_OPEN`. Each backend instance keeps its own breaker in process
memory: `RATELIMIT_CIRCUIT_BREAKER_STORAGE = "redis"` applies to breakers
created with the `@circuit_breaker` decorator, not to the backend breakers.

### Circuit Breaker States

- **CLOSED**: Normal operation, requests pass through
- **OPEN**: Too many failures, requests fail fast (no backend calls)
- **HALF_OPEN**: Testing recovery with limited requests

### Configuration

Tune the circuit breaker with `RATELIMIT_CIRCUIT_BREAKER` (a dict). The keys
below map to `CircuitBreakerConfig`; values shown are the defaults:

```python
# settings.py
RATELIMIT_CIRCUIT_BREAKER = {
    "failure_threshold": 5,          # failures before opening the circuit
    "recovery_timeout": 60,          # seconds before attempting HALF_OPEN
    "reset_timeout": 300,            # seconds of success before clearing failures
    "half_open_max_calls": 1,        # probe calls allowed in HALF_OPEN
    "exponential_backoff_multiplier": 2.0,
    "exponential_backoff_max": 300,  # cap on backoff (seconds)
}
```

State storage for breakers created with the `@circuit_breaker` decorator is
selected separately:

```python
# settings.py
RATELIMIT_CIRCUIT_BREAKER_STORAGE = "memory"        # "memory" (default) or "redis"
RATELIMIT_CIRCUIT_BREAKER_REDIS_URL = "redis://localhost:6379/0"
```

When the storage is set to `"redis"` but no usable Redis URL/client is
available, the breaker logs a warning and falls back to in-memory state.

How a probe ends decides what happens next:

- An exception that matches `expected_exception` is a failure: the breaker
  opens again, and each failed probe multiplies the wait by
  `exponential_backoff_multiplier`, up to `exponential_backoff_max` but never
  below `recovery_timeout`.
- Any other exception, or a cancelled coroutine, is not a failure: the probe
  slot is freed for the next call.
- A probe that never reports back (its worker died) holds HALF_OPEN for at
  most `recovery_timeout`; then another probe is let through.

`@circuit_breaker` works on `async def` functions too.

### Known Limitations

- **Circuit Breaker Persistence**: Backend breakers, and decorator breakers with the default `"memory"` storage, reset when the process restarts, and in a multi-worker environment (e.g., Gunicorn/uWSGI) each worker keeps its own state. `RATELIMIT_CIRCUIT_BREAKER_STORAGE = "redis"` shares state across processes for decorator breakers only.

## Multi-Backend Fallback

When you configure several backends, the multi-backend dispatcher decides how to
route around an unhealthy one. The strategy is set with
`RATELIMIT_MULTI_BACKEND_STRATEGY`:

- `"first_healthy"` (default): try backends in order, using the first healthy one.
- `"round_robin"`: rotate across healthy backends.

```python
# settings.py
RATELIMIT_MULTI_BACKEND_STRATEGY = "first_healthy"
```

## Choosing an Algorithm Safely

Error-handling configuration is independent of the rate limiting algorithm, but
the `algorithm` choice is accepted as a raw string or, equivalently, the
type-safe `Algorithm` enum. Using the enum avoids typos that would otherwise
surface only at request time:

```python
from django_smart_ratelimit.enums import Algorithm

# settings.py
RATELIMIT_ALGORITHM = Algorithm.SLIDING_WINDOW  # same as "sliding_window"
```

`Algorithm` is a `StrEnum`, so its members are interchangeable with their string
values (`Algorithm.SLIDING_WINDOW`, `Algorithm.FIXED_WINDOW`,
`Algorithm.TOKEN_BUCKET`, `Algorithm.LEAKY_BUCKET`) anywhere an algorithm string
is accepted.
