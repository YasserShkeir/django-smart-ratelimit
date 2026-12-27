"""
Rate limiting decorator for Django views and functions.

This module provides the main @rate_limit decorator that can be applied
to Django views or any callable to enforce rate limiting.
"""

import asyncio
import functools
import importlib
import logging
import math
import time
from typing import Any, Callable, Dict, Optional, Tuple, Union, cast

from asgiref.sync import iscoroutinefunction, sync_to_async

from django.core.exceptions import ImproperlyConfigured
from django.http import HttpResponse

from ._deprecation import deprecated

# No longer used here; still importable from this module for compatibility.
from .adaptive import get_adaptive_limiter  # noqa: F401
from .adaptive import AdaptiveRateLimiter
from .algorithms import GCRAAlgorithm, LeakyBucketAlgorithm, TokenBucketAlgorithm
from .backends import get_async_backend, get_backend
from .backends.base import abackend_hit, backend_hit
from .backends.utils import parse_rate, validate_rate_config
from .context import RateLimitContext
from .exceptions import BackendError, KeyGenerationError
from .key_functions import (
    _await_key,
    _is_async_key,
    _reject_async_key_on_sync_view,
    generate_key,
)
from .messages import ERROR_RATE_LIMIT_EXCEEDED
from .performance import get_metrics
from .pipeline import (
    POLICY_ALLOW,
    POLICY_DENY,
    ResolvedLimit,
    apply_policy_lists,
    handle_shadow_decision,
    resolve_effective_rate,
)
from .utils import (
    HttpResponseTooManyRequests,
    add_rate_limit_headers,
    add_token_bucket_headers,
    get_rate_limit_error_message,
)

logger = logging.getLogger(__name__)


def default_exception_handler(request: Any, exception: Exception) -> HttpResponse:
    """Handle rate limit exceptions by default."""
    logger.error(f"Rate limit error: {exception}", exc_info=True)
    return HttpResponseTooManyRequests(ERROR_RATE_LIMIT_EXCEEDED)


def get_exception_handler() -> Callable:
    """Get configured exception handler or default."""
    from django_smart_ratelimit.config import get_settings

    settings = get_settings()
    handler_path = settings.exception_handler

    if handler_path:
        try:
            module_path, handler_name = handler_path.rsplit(".", 1)
            module = importlib.import_module(module_path)
            return getattr(module, handler_name)
        except (ImportError, AttributeError) as e:
            logger.error(f"Failed to import exception handler '{handler_path}': {e}")
            # Fallback to default

    return default_exception_handler


def _get_request_from_args(*args: Any, **kwargs: Any) -> Optional[Any]:
    """Extract request object from function arguments."""
    # For function-based views: request is first argument
    if args and hasattr(args[0], "META"):
        return args[0]
    # For class-based views/ViewSets: request is second argument after self
    elif len(args) > 1 and hasattr(args[1], "META"):
        return args[1]
    # Check kwargs for request (less common but possible)
    elif "request" in kwargs:
        return kwargs["request"]
    elif "_request" in kwargs:
        return kwargs["_request"]
    return None


# In-process cache for first-request-aligned reset times. When
# ``align_window_to_clock`` is False, the very first request in a window
# establishes a reset_time of ``now + period``; subsequent calls within that
# window must return the SAME value, otherwise X-RateLimit-Reset drifts
# forward on every call and clients can never sleep accurately. This dict
# is keyed by ``limit_key`` and stores ``(reset_time, expires_at)``. Entries
# are pruned when they're past their reset_time, which bounds the dict size
# at roughly the number of currently-active rate-limit keys.
_reset_time_guard = __import__("threading").Lock()
_reset_time_cache: Dict[str, tuple] = {}


def _get_first_aligned_reset_time(limit_key: str, period: int) -> int:
    """Return the cached first-request reset time, computing it if absent.

    Across calls within the same window we want the SAME timestamp returned —
    that's what makes ``Retry-After`` and ``X-RateLimit-Reset`` honest. Across
    workers, multiple workers may compute slightly different reset times for
    the same key (each worker has its own cache); that's an acceptable price
    for keeping this hot path lock-free per worker. Operators who need
    cross-worker stability should switch to ``align_window_to_clock=True``,
    which is the default.
    """
    now = time.time()
    cached = _reset_time_cache.get(limit_key)
    if cached and cached[0] > now:
        return int(cached[0])

    with _reset_time_guard:
        # Re-check under the guard in case a concurrent caller filled it.
        cached = _reset_time_cache.get(limit_key)
        if cached and cached[0] > now:
            return int(cached[0])

        reset_time = int(now + period)
        _reset_time_cache[limit_key] = (reset_time, reset_time)

        # Opportunistic cleanup: drop any entries whose reset has already
        # passed. We do this inside the guard while we hold it. Bounded at
        # 64 evictions per call so a giant cache can't stall a single
        # request.
        if len(_reset_time_cache) > 256:
            stale = [k for k, v in _reset_time_cache.items() if v[1] <= now][:64]
            for k in stale:
                _reset_time_cache.pop(k, None)

        return reset_time


def _calculate_stable_reset_time_sliding_window(
    period: int,
    align_to_clock: bool = True,
    limit_key: Optional[str] = None,
) -> int:
    """
    Calculate a stable reset time for sliding window algorithm.

    Two stability modes are supported:

    * ``align_to_clock=True`` (default): compute reset time from the current
      clock-aligned bucket boundary. Stable across workers and processes
      because everyone agrees on the wall clock; recommended for production.

    * ``align_to_clock=False``: use first-request semantics — the reset time
      is ``now + period`` for the first caller, and subsequent callers within
      the same window get back the cached value. ``limit_key`` MUST be
      provided in this mode; without it we cannot key the cache and would
      regress to the old drifting behavior. If it's missing we fall back to
      the clock-aligned calculation as a safer default.

    Args:
        period: Time period in seconds for the rate limit window
        align_to_clock: If True, align to clock boundaries. If False, use
            first-request time anchored per ``limit_key``.
        limit_key: Required when ``align_to_clock=False``; ignored otherwise.

    Returns:
        Stable reset time as Unix timestamp
    """
    current_time = time.time()

    if align_to_clock:
        # Create stable time buckets based on the period (clock-aligned)
        # This ensures reset time changes predictably at clock boundaries
        bucket_start = int(current_time // period) * period
        reset_time = int(bucket_start + period)

        # If the calculated reset time is very close (within 5 seconds),
        # advance to the next bucket to give users reasonable time
        if reset_time - current_time < 5:
            reset_time += period
        return reset_time

    if limit_key:
        return _get_first_aligned_reset_time(limit_key, period)

    # No key to anchor first-request alignment — return the drifting
    # ``now + period`` value. This preserves backward compatibility for
    # direct callers that pass no key; use _get_reset_time() or supply a
    # limit_key to opt into stable Retry-After values.
    return int(current_time + period)


def _sliding_window_exit(
    backend_instance: Any, limit_key: str, period: int
) -> Optional[float]:
    """When the oldest recorded request leaves ``limit_key``'s window, if known.

    The Redis backends answer from the window itself; the others' sliding
    ``get_reset_time()`` already reports the oldest entry's expiry.
    """
    exit_time = getattr(backend_instance, "_sliding_window_exit", None)
    value = (
        exit_time(limit_key, period)
        if exit_time is not None
        else backend_instance.get_reset_time(limit_key)
    )
    # Mocks and unexpected values fall back to the default reset time.
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        return float(value)
    return None


def _backend_window_algorithm(backend_instance: Any) -> Optional[str]:
    """The window algorithm ``backend_instance`` counts with, if it says.

    Backends are inconsistent about the attribute name: memory and database use
    ``_algorithm``, redis uses ``algorithm``, mongodb keeps it in
    ``config['algorithm']``.
    """
    return (
        getattr(backend_instance, "_algorithm", None)
        or getattr(backend_instance, "algorithm", None)
        or (getattr(backend_instance, "config", None) or {}).get("algorithm")
    )


_WINDOW_ALGORITHMS = ("sliding_window", "fixed_window", "sliding_window_counter")

# Algorithms that report tokens (see _handle_token_bucket_algorithm).
_TOKEN_ALGORITHMS: Dict[str, Any] = {
    "token_bucket": TokenBucketAlgorithm,
    "gcra": GCRAAlgorithm,
}


class _Charge:
    """What the limiter recorded for one request, so that it can be refunded.

    Empty when nothing was: the request was over the limit (and served because
    of ``block=False`` or shadow mode), or the backend failed open.
    """

    def __init__(self) -> None:
        self._refund: Optional[Tuple[Any, tuple]] = None
        self._window: Optional[Tuple[Any, tuple]] = None

    def window(self, backend: Any, key: str, period: int, cost: int) -> None:
        """Record a charge made by the backend's hit()."""
        self._window = (backend, (key, period, cost, time.time()))

    def bucket(
        self, algorithm: Any, backend: Any, key: str, limit: int, period: int, cost: int
    ) -> None:
        """Record a charge made by a bucket algorithm."""
        self._refund = (algorithm.refund, (backend, key, limit, period, cost))

    def refund(self) -> None:
        if self._refund:
            self._refund[0](*self._refund[1])
        elif self._window and hasattr(self._window[0], "refund"):
            self._window[0].refund(*self._window[1])

    async def arefund(self) -> None:
        if self._window and hasattr(self._window[0], "arefund"):
            await self._window[0].arefund(*self._window[1])
        else:
            await sync_to_async(self.refund)()


def _settling(
    func: Callable, charge: _Charge, charge_if: Callable, request: Any
) -> Callable:
    """Wrap a view: refund ``charge`` if it raises or ``charge_if`` says no.

    The view has run by then, so a failure to decide or to refund is logged and
    the request stays charged.
    """
    failed = "Could not settle the rate limit charge"

    if iscoroutinefunction(func):

        @functools.wraps(func)
        async def aview(*args: Any, **kwargs: Any) -> Any:
            keep = False
            try:
                response = await func(*args, **kwargs)
                try:
                    keep = bool(await sync_to_async(charge_if)(request, response))
                except Exception:
                    logger.exception(failed)
                    keep = True
                return response
            except asyncio.CancelledError:
                # The client left; the work may have been done.
                keep = True
                raise
            finally:
                if not keep:
                    try:
                        await charge.arefund()
                    except Exception:
                        logger.exception(failed)

        return aview

    @functools.wraps(func)
    def view(*args: Any, **kwargs: Any) -> Any:
        keep = False
        try:
            response = func(*args, **kwargs)
            try:
                keep = bool(charge_if(request, response))
            except Exception:
                logger.exception(failed)
                keep = True
            return response
        finally:
            if not keep:
                try:
                    charge.refund()
                except Exception:
                    logger.exception(failed)

    return view


def _window_algorithm_check(view: Callable, algorithm: str) -> Callable[[Any], None]:
    """Return a check that warns, once per backend, about an unused algorithm.

    A backend counts every view with its own window algorithm, so ``view``'s
    ``algorithm`` applies from 5.0 only. (Writing it onto the shared backend,
    as before, switched every view's algorithm on MongoDB.)
    """
    last_checked: Optional[Any] = None

    def check(backend_instance: Any) -> None:
        nonlocal last_checked
        if backend_instance is last_checked:
            return
        last_checked = backend_instance
        used = _backend_window_algorithm(backend_instance)
        if used in _WINDOW_ALGORITHMS and used != algorithm:
            logger.warning(
                "%s asks for algorithm=%s, but %s counts every view with %s; "
                "a per-view window algorithm is honoured from 5.0. Set the "
                "backend's own algorithm instead: RATELIMIT_ALGORITHM for "
                "memory and Redis, the 'algorithm' option in "
                "RATELIMIT_BACKEND_CONFIG for the database backend, or in "
                "RATELIMIT_MONGODB for MongoDB.",
                getattr(view, "__qualname__", view),
                algorithm,
                type(backend_instance).__name__,
                used,
            )

    return check


def _get_reset_time(backend_instance: Any, limit_key: str, period: int) -> int:
    """Get reset time from backend with fallback."""
    # Get alignment setting
    try:
        from .config import get_settings

        align_to_clock = get_settings().align_window_to_clock
    except Exception:
        align_to_clock = True  # Default to clock-aligned

    try:
        # Check if backend supports stable reset time for sliding window
        if hasattr(backend_instance, "get_stable_reset_time"):
            return backend_instance.get_stable_reset_time(limit_key, period)

        backend_algo = _backend_window_algorithm(backend_instance)

        # Sliding window: capacity frees up when the oldest recorded request
        # leaves the window. The next clock boundary used here before could
        # come earlier, so a client that waited Retry-After was rejected again.
        if backend_algo == "sliding_window":
            oldest_exit = _sliding_window_exit(backend_instance, limit_key, period)
            if oldest_exit is not None and oldest_exit > time.time():
                # Rounded up, so a client that waits this long is let in.
                return math.floor(oldest_exit) + 1
            return _calculate_stable_reset_time_sliding_window(
                period, align_to_clock, limit_key=limit_key
            )

        reset_time = backend_instance.get_reset_time(limit_key)

        # Fixed window: the backend's TTL-based reset can be unavailable -- e.g.
        # Redis in clock-aligned mode stores the counter under a time-bucketed
        # key, so the bare key has no TTL and get_reset_time() returns None. In
        # that case compute the deterministic window reset (the clock-aligned
        # boundary, or the first-request anchor) so the 429 still carries a
        # correct Retry-After / X-RateLimit-Reset instead of nothing.
        if (
            backend_algo in ("fixed_window", "sliding_window_counter")
            and not reset_time
        ):
            return _calculate_stable_reset_time_sliding_window(
                period, align_to_clock, limit_key=limit_key
            )

        return reset_time
    except (AttributeError, NotImplementedError) as e:
        logger.debug(f"Failed to get reset time from backend: {e}. Using fallback.")
        if align_to_clock:
            return _calculate_stable_reset_time_sliding_window(
                period, align_to_clock, limit_key=limit_key
            )
        # First-request-aligned fallback: cache by limit_key so repeat callers
        # within the window see the same Retry-After.
        return _get_first_aligned_reset_time(limit_key, period)


def _global_limit_response(request: Optional[Any]) -> Optional[HttpResponse]:
    """Build the ``RATELIMIT_RESPONSE_HANDLER`` response, or None without one."""
    try:
        from .config import get_settings

        handler_path = get_settings().ratelimit_response_handler
        if handler_path:
            return _invoke_global_response_handler(handler_path, request)
    except Exception as e:
        logger.warning("Global RATELIMIT_RESPONSE_HANDLER failed: %s", e)
    return None


def _create_rate_limit_response(
    message: Optional[str] = None,
    request: Optional[Any] = None,
    response_callback: Optional[Callable] = None,
) -> HttpResponse:
    """Create a rate limit exceeded response.

    Supports custom responses via:
    1. A ``response_callback`` callable passed to the decorator
    2. A global ``RATELIMIT_RESPONSE_HANDLER`` setting (dotted path to
       a callable or a template name like ``"429.html"``)
    3. Content-negotiated JSON when the request Accept header is
       ``application/json``
    4. The default plain-text 429 response

    Args:
        message: Optional override message.
        request: The Django request (used for content negotiation).
        response_callback: A callable ``(request) -> HttpResponse``.
    """
    # 1. Per-decorator callback
    if response_callback is not None:
        try:
            return response_callback(request)
        except Exception as e:
            logger.warning("Custom response_callback failed: %s", e)

    # 2. Global handler from settings
    response = _global_limit_response(request)
    if response is not None:
        return response

    # 3. Content negotiation: return JSON for API clients
    if request is not None:
        accept = getattr(request, "META", {}).get("HTTP_ACCEPT", "")
        if "application/json" in accept:
            from django.http import JsonResponse

            body: Dict[str, Any] = {
                "detail": "Rate limit exceeded. Please try again later.",
            }
            return JsonResponse(body, status=429)

    # 4. Default plain-text
    if message is None:
        message = get_rate_limit_error_message(include_details=True)
    return HttpResponseTooManyRequests(message)


def _invoke_global_response_handler(
    handler_path: str, request: Optional[Any]
) -> Optional[HttpResponse]:
    """Invoke the globally configured response handler.

    ``handler_path`` can be either:
    * A dotted path to a callable (e.g. ``"myapp.views.rate_limited"``)
    * A template name (e.g. ``"429.html"``) \u2014 rendered with status 429.
    """
    # Try as a callable first
    if "." in handler_path and not handler_path.endswith((".html", ".htm", ".txt")):
        try:
            module_path, fn_name = handler_path.rsplit(".", 1)
            module = importlib.import_module(module_path)
            handler = getattr(module, fn_name)
            return handler(request)
        except (ImportError, AttributeError, TypeError):
            pass

    # Try as a template name
    try:
        from django.template.loader import render_to_string

        html = render_to_string(handler_path, request=request)
        return HttpResponse(html, status=429, content_type="text/html")
    except Exception:
        return None


def _resolution_needs_thread(
    key: Any,
    rate: Any = None,
    cost: Any = None,
    adaptive: Any = None,
    settings_obj: Any = None,
) -> bool:
    """Whether resolving the limit on an async view may block or query the ORM.

    ``sync_to_async`` (thread-sensitive, as Django requires for the ORM) sends
    work through one shared thread, a serialisation point under ASGI load, so
    the common built-in keys resolve inline on the event loop. Callables, user
    keys, user tiers and adaptive load indicators may touch the database or
    block, and go to the thread.
    """
    if callable(key) or callable(rate) or callable(cost) or adaptive is not None:
        return True
    if isinstance(key, str) and (
        key in ("user", "user_or_ip") or key.startswith("user:")
    ):
        # The lazy request.user loads the session and the user.
        return True
    # "ip", "header:...", "get:..." / "param:..." and literal keys read only
    # the request itself.
    return bool(getattr(settings_obj, "use_user_tiers", False))


def _apply_user_tiers(
    request: Any,
    base_rate: str,
    limit_key: str,
    settings_obj: Any,
    scope: str = "",
) -> Optional[Tuple[int, int, str]]:
    """Resolve a request's per-user effective rate and bucket.

    No-op unless ``RATELIMIT_USE_USER_TIERS`` is enabled, mirroring the
    middleware: an authenticated user is limited at their effective rate
    (override -> tier -> base) in their own per-user bucket so users at
    different tiers sharing a key (e.g. an IP) do not interfere. Returns
    ``(limit, period, key)`` when applied, else ``None``.
    """
    if not getattr(settings_obj, "use_user_tiers", False):
        return None

    from .tiers import resolve_effective_user_rate

    new_rate = resolve_effective_user_rate(request, base_rate, scope)
    user = getattr(request, "user", None)
    key = limit_key
    if user is not None and getattr(user, "is_authenticated", False):
        key = f"user:{user.pk}:{scope or limit_key}"
    try:
        limit, period = parse_rate(new_rate)
    except Exception:  # pragma: no cover - defensive; parse_rate already validated
        return None
    return limit, period, key


def rate_limit(
    key: Union[str, Callable],
    rate: Optional[Union[str, Callable[..., str]]] = None,
    block: bool = True,
    backend: Optional[str] = None,
    skip_if: Optional[Callable] = None,
    algorithm: Optional[str] = None,
    algorithm_config: Optional[Dict[str, Any]] = None,
    settings: Optional[Any] = None,
    adaptive: Optional[Union[str, AdaptiveRateLimiter]] = None,
    response_callback: Optional[Callable] = None,
    cost: Union[int, Callable[..., int]] = 1,
    shadow: bool = False,
    allow_list: Any = None,
    deny_list: Any = None,
    charge_if: Optional[Callable[[Any, Any], bool]] = None,
) -> Callable:
    """Apply rate limiting to a view or function.

    Args:
        key: Rate limit key or callable that returns a key. Since v3.0.0, a
            callable that returns an empty string or None raises
            ``KeyGenerationError`` instead of silently collapsing onto a
            shared bucket. If you want to skip rate limiting for a specific
            request, use ``skip_if=`` instead.
        rate: Rate limit in format "10/m" (10 requests per minute).
              If None, uses default. Note: When using adaptive rate limiting,
              this value is used as the period only; the limit is determined
              by the AdaptiveRateLimiter.
        block: If True, block requests that exceed the limit
        backend: Backend to use for rate limiting storage
        skip_if: Callable that returns True if rate limiting requests should be skipped
        algorithm: Algorithm to use ('sliding_window', 'fixed_window',
            'sliding_window_counter', 'token_bucket', 'gcra', 'leaky_bucket')
        algorithm_config: Configuration dict for the algorithm
        settings: Optional settings object (for dependency injection/testing)
        adaptive: Name of registered AdaptiveRateLimiter or an instance.
                  When provided, the rate limit is dynamically adjusted based
                  on system load. The 'rate' parameter's limit is ignored and
                  replaced with the adaptive limiter's effective limit.
        response_callback: Optional callable ``(request) -> HttpResponse`` for
            custom 429 responses. Overrides the global
            ``RATELIMIT_RESPONSE_HANDLER`` setting.
        cost: **New in v3.0.0** — cost of each request (default 1). Accepts an
            int or a callable ``(request) -> int``. Useful for weighted rate
            limits where expensive operations consume more of the budget.
            Currently honored by token_bucket algorithm natively and by
            standard algorithms via repeated increments.
        shadow: **New in v3.0.0** — when True, rate-limit decisions are
            evaluated and logged (including OTel events) but never actually
            enforced. Use this to roll out a new limit safely: observe what
            would be blocked before flipping to enforcement.
        allow_list: **New in v3.0.0** — CIDR allow-list of IPs that bypass
            rate limiting entirely. Accepts an :class:`IPList`, iterable of
            CIDRs, file path, or URL.
        deny_list: **New in v3.0.0** — CIDR deny-list of IPs to block before
            rate limiting runs. Takes precedence over allow_list.
        charge_if: Callable ``(request, response) -> bool``. The request is
            counted on entry, and given back when this returns False or the
            view raises, so that, say, only failed logins or only successful
            responses count.

    Returns:
        Decorated function with rate limiting applied

    Examples:
        # Basic rate limiting
        @rate_limit(key='user:{user.id}', rate='10/m')
        def my_view(_request):
            return HttpResponse("Hello World")

        # Token bucket with burst capability
        @rate_limit(
            key='api_key:{_request.api_key}',
            rate='10/m',
            algorithm='token_bucket',
            algorithm_config={'bucket_size': 20}
        )
        def api_view(_request):
            return JsonResponse({'status': 'ok'})

        # Adaptive rate limiting based on system load
        from django_smart_ratelimit.adaptive import create_adaptive_limiter
        create_adaptive_limiter("api", base_limit=100, min_limit=10, max_limit=200)

        @rate_limit(key='ip', rate='100/m', adaptive='api')
        def api_view(_request):
            return JsonResponse({'status': 'ok'})

        # Shadow mode for safe rollout (v3.0.0)
        @rate_limit(key='ip', rate='10/m', shadow=True)
        def my_view(_request):
            ...

        # Cost-based weighted limiting (v3.0.0)
        @rate_limit(
            key='user', rate='100/m',
            cost=lambda req: 5 if req.path.startswith('/export') else 1,
        )
        def my_view(_request):
            ...
    """

    def decorator(func: Callable) -> Callable:
        from .config import get_settings

        def _current() -> Tuple[Any, Any]:
            """Settings and rate in force for this request.

            Read per request (``get_settings()`` is cached and cleared when a
            RATELIMIT_* setting changes), so ``override_settings`` and the
            ``disable_ratelimit`` fixture reach views decorated at import.
            """
            current = settings if settings is not None else get_settings()
            return current, (rate if rate is not None else current.default_limit)

        # Decoration-time values, for the early validation below only.
        _settings, _rate = _current()

        # ``rate`` may be a callable ``(request) -> "N/period"`` (e.g. tiered())
        # resolved per request; a string is validated up front as before.

        # Validate configuration early
        if not callable(_rate) and (
            algorithm is not None or algorithm_config is not None
        ):
            validate_rate_config(_rate, algorithm, algorithm_config)

        if charge_if is not None and iscoroutinefunction(charge_if):
            raise ImproperlyConfigured(
                "charge_if must be a regular function; on an async view it runs "
                "in a worker thread, so it may use the ORM."
            )

        # Parse CIDR allow/deny lists ONCE at decoration time instead of on
        # every request. parse_ip_list returns IPList / file- / URL-backed
        # objects that refresh themselves on lookup, so reuse stays correct.
        from .policy import parse_ip_list

        _allow_list = parse_ip_list(allow_list) if allow_list is not None else None
        _deny_list = parse_ip_list(deny_list) if deny_list is not None else None
        check_window_algorithm = (
            _window_algorithm_check(func, algorithm)
            if algorithm in _WINDOW_ALGORITHMS
            else None
        )
        # On async views, an ``async def`` key is awaited on the event loop;
        # in a worker thread, calling it would only create its coroutine. On
        # a sync view it is refused here, when the view is decorated.
        key_is_async = _is_async_key(key)
        if key_is_async and not iscoroutinefunction(func):
            _reject_async_key_on_sync_view(key, "@rate_limit")

        if iscoroutinefunction(func):

            @functools.wraps(func)
            async def wrapper(*args: Any, **kwargs: Any) -> Any:
                _settings, _rate = _current()
                _algorithm = (
                    algorithm if algorithm is not None else _settings.default_algorithm
                )
                # Check if rate limiting is globally disabled via RATELIMIT_ENABLE
                if not _settings.enabled:
                    return await func(*args, **kwargs)

                # Get the request object
                _request = _get_request_from_args(*args, **kwargs)
                if not _request:
                    return await func(*args, **kwargs)

                # Check skip_if condition
                if skip_if and callable(skip_if):
                    try:
                        should_skip = skip_if(_request)
                        if iscoroutinefunction(skip_if):
                            should_skip = await should_skip

                        if should_skip:
                            return await func(*args, **kwargs)
                    except Exception as e:
                        logger.warning(
                            "skip_if function failed: %s. Continuing.",
                            str(e),
                        )

                # Allow/deny list policy — evaluated before rate check so a
                # deny-listed IP is blocked immediately and an allow-listed IP
                # skips the backend entirely. In shadow mode a deny still logs
                # but passes through so operators can tune the list safely.
                policy = apply_policy_lists(
                    _request, allow_list=_allow_list, deny_list=_deny_list
                )
                if policy == POLICY_ALLOW:
                    return await func(*args, **kwargs)
                if policy == POLICY_DENY:
                    if shadow:
                        handle_shadow_decision(
                            allowed=False,
                            shadow=True,
                            request=_request,
                            key="deny_list",
                            limit=0,
                            remaining=0,
                            algorithm="policy",
                            backend="decorator",
                        )
                    else:
                        response = _create_rate_limit_response(
                            request=_request,
                            response_callback=response_callback,
                        )
                        add_rate_limit_headers(response, 0, 0, int(time.time()))
                        return response

                # Setup backend
                _backend = backend
                if _backend is None and settings is not None:
                    _backend = _settings.backend_class

                backend_instance = get_backend(_backend)
                if check_window_algorithm is not None:
                    check_window_algorithm(backend_instance)

                awaited_key = (
                    await _await_key(key, _request, *args, **kwargs)
                    if key_is_async
                    else None
                )

                # Resolve key + rate + cost + adaptive in one place (v3 pipeline),
                # then per-user tiers/overrides (no-op unless
                # RATELIMIT_USE_USER_TIERS; skipped when adaptive owns the limit).
                # A rate callable, a user key (the lazy request.user) and the
                # tiers may query the ORM, which Django forbids on the event
                # loop: those resolve in a worker thread, the rest inline.
                def _resolve_limit() -> Tuple[str, int, int, int]:
                    eff_rate = _rate(_request) if callable(_rate) else _rate
                    resolved = resolve_effective_rate(
                        key=key,
                        rate=eff_rate,
                        request=_request,
                        args=args,
                        kwargs=kwargs,
                        adaptive=adaptive,
                        cost=cost,
                        generated_key=awaited_key,
                    )
                    key_, limit_, period_ = (
                        resolved.key,
                        resolved.limit,
                        resolved.period,
                    )
                    if adaptive is None:
                        tiered = _apply_user_tiers(_request, eff_rate, key_, _settings)
                        if tiered is not None:
                            limit_, period_, key_ = tiered
                    return key_, limit_, period_, resolved.cost

                # KeyGenerationError (a configuration error) propagates so
                # callers fix it.
                if _resolution_needs_thread(
                    None if key_is_async else key, _rate, cost, adaptive, _settings
                ):
                    limit_key, limit, period, request_cost = await sync_to_async(
                        _resolve_limit
                    )()
                else:
                    limit_key, limit, period, request_cost = _resolve_limit()

                # Decide the allow/deny. token_bucket (and leaky_bucket on
                # backends with native support) run their sync algorithm check
                # off the event loop via sync_to_async, so async views get true
                # bucket semantics instead of window counting.
                bucket_metadata: Optional[Dict[str, Any]] = None
                # Leaky bucket's X-RateLimit-Reset, as the sync path reads it.
                bucket_reset: Optional[int] = None
                charge = _Charge()
                use_bucket = _algorithm in _TOKEN_ALGORITHMS or (
                    _algorithm == "leaky_bucket"
                    and hasattr(backend_instance, "leaky_bucket_check")
                )
                if _algorithm == "leaky_bucket" and not use_bucket:
                    logger.warning(
                        "algorithm='leaky_bucket' requires a backend with native "
                        "leaky-bucket support (e.g. the database backend); %s does "
                        "not, so standard window limiting is applied instead.",
                        type(backend_instance).__name__,
                    )

                check_started = time.perf_counter()
                try:
                    if use_bucket:
                        try:
                            (
                                is_allowed,
                                bucket_metadata,
                                remaining,
                                bucket_reset,
                            ) = await sync_to_async(_run_bucket_check)(
                                cast(str, _algorithm),
                                backend_instance,
                                limit_key,
                                limit,
                                period,
                                request_cost,
                                algorithm_config,
                                charge,
                            )
                        except Exception as exc:  # pragma: no cover - defensive
                            # NotImplementedError: the backend cannot run the
                            # bucket now (see the sync path); expected.
                            log = (
                                logger.debug
                                if isinstance(exc, NotImplementedError)
                                else logger.error
                            )
                            log(
                                "Async %s algorithm failed: %s; falling back to "
                                "window limiting.",
                                _algorithm,
                                exc,
                            )
                            bucket_metadata = None
                            hit = await abackend_hit(
                                backend_instance, limit_key, period, limit, request_cost
                            )
                            is_allowed, remaining = hit.allowed, hit.remaining
                            if hit.allowed and hit.count:
                                charge.window(
                                    backend_instance, limit_key, period, request_cost
                                )
                    else:
                        hit = await abackend_hit(
                            backend_instance, limit_key, period, limit, request_cost
                        )
                        is_allowed, remaining = hit.allowed, hit.remaining
                        if hit.allowed and hit.count:
                            charge.window(
                                backend_instance, limit_key, period, request_cost
                            )
                except BackendError as e:
                    # Handle backend errors
                    if not backend_instance.fail_open:
                        if _settings and _settings.exception_handler:
                            handler = get_exception_handler()
                            return handler(_request, e)
                        else:
                            return _create_rate_limit_response(
                                str(e),
                                request=_request,
                                response_callback=response_callback,
                            )
                    is_allowed = True
                    remaining = limit

                check_duration = time.perf_counter() - check_started
                # Apply shadow mode
                decision = handle_shadow_decision(
                    allowed=is_allowed,
                    shadow=shadow,
                    request=_request,
                    key=limit_key,
                    limit=limit,
                    remaining=remaining,
                    algorithm=_algorithm or "sliding_window",
                    backend=type(backend_instance).__name__,
                    cost=request_cost,
                    duration_ms=check_duration * 1000,
                )

                _attach_request_context(
                    _request,
                    key=limit_key,
                    allowed=decision.allow,
                    backend_instance=backend_instance,
                    limit=limit,
                    remaining=remaining,
                    algorithm=_algorithm or "sliding_window",
                    check_duration=check_duration,
                )

                if not decision.allow:
                    if block:
                        response = _create_rate_limit_response(
                            request=_request,
                            response_callback=response_callback,
                        )
                        if bucket_metadata is not None and _algorithm == "leaky_bucket":
                            # The sync path's leaky-bucket headers.
                            add_rate_limit_headers(
                                response, limit, remaining, bucket_reset, period
                            )
                        elif bucket_metadata is not None:
                            add_token_bucket_headers(
                                response,
                                bucket_metadata,
                                limit,
                                period,
                                rate_limited=True,
                            )
                        else:
                            reset_time = int(time.time() + period)
                            add_rate_limit_headers(
                                response, limit, 0, reset_time, period
                            )
                        return response
                    # Non-blocking: mark the request so the view can detect the
                    # soft-limit breach, mirroring the sync paths.
                    if _request is not None:
                        _request.rate_limit_exceeded = True
                    elif args and hasattr(args[0], "META"):
                        args[0].rate_limit_exceeded = True

                # Call view
                view = (
                    func
                    if charge_if is None
                    else _settling(func, charge, charge_if, _request)
                )
                response = await view(*args, **kwargs)

                # Add headers. The request was served, so any Retry-After on
                # this response is the view's business, not the limiter's.
                if hasattr(response, "headers"):
                    if bucket_metadata is not None and _algorithm == "leaky_bucket":
                        add_rate_limit_headers(
                            response, limit, remaining, bucket_reset, period
                        )
                    elif bucket_metadata is not None:
                        add_token_bucket_headers(
                            response,
                            bucket_metadata,
                            limit,
                            period,
                            rate_limited=False,
                        )
                    elif "X-RateLimit-Limit" not in response.headers:
                        reset_time = int(time.time() + period)
                        add_rate_limit_headers(
                            response, limit, remaining, reset_time, period
                        )

                return response

        else:

            @functools.wraps(func)
            def wrapper(*args: Any, **kwargs: Any) -> Any:
                _settings, _rate = _current()
                _algorithm = (
                    algorithm if algorithm is not None else _settings.default_algorithm
                )
                # Check if rate limiting is globally disabled via RATELIMIT_ENABLE
                if not _settings.enabled:
                    return func(*args, **kwargs)

                # Get the request object
                _request = _get_request_from_args(*args, **kwargs)

                if not _request:
                    # If no request found, skip rate limiting
                    return func(*args, **kwargs)

                # Check skip_if condition
                if skip_if and callable(skip_if):
                    try:
                        if skip_if(_request):
                            return func(*args, **kwargs)
                    except Exception as e:
                        # Log the error but don't break the request
                        logger.warning(
                            "skip_if function failed with error: %s. "
                            "Continuing with rate limiting.",
                            str(e),
                        )

                # Allow/deny list policy check (v3) — evaluated before any
                # backend work so deny-listed IPs never touch the cache. In
                # shadow mode a deny still logs but passes through.
                policy = apply_policy_lists(
                    _request, allow_list=_allow_list, deny_list=_deny_list
                )
                if policy == POLICY_ALLOW:
                    return func(*args, **kwargs)
                if policy == POLICY_DENY:
                    if shadow:
                        handle_shadow_decision(
                            allowed=False,
                            shadow=True,
                            request=_request,
                            key="deny_list",
                            limit=0,
                            remaining=0,
                            algorithm="policy",
                            backend="decorator",
                        )
                    else:
                        response = _create_rate_limit_response(
                            request=_request,
                            response_callback=response_callback,
                        )
                        add_rate_limit_headers(response, 0, 0, int(time.time()))
                        return response

                # Get the backend and configure algorithm
                _backend = backend
                if _backend is None and settings is not None:
                    _backend = _settings.backend_class

                backend_instance = get_backend(_backend)
                if check_window_algorithm is not None:
                    check_window_algorithm(backend_instance)

                # Resolve key, rate, cost, adaptive via the v3 pipeline.
                _eff_rate = _rate(_request) if callable(_rate) else _rate
                try:
                    resolved = resolve_effective_rate(
                        key=key,
                        rate=_eff_rate,
                        request=_request,
                        args=args,
                        kwargs=kwargs,
                        adaptive=adaptive,
                        cost=cost,
                    )
                except KeyGenerationError:
                    raise

                limit_key = resolved.key
                limit = resolved.limit
                period = resolved.period
                request_cost = resolved.cost

                # Per-user tiers/overrides (no-op unless RATELIMIT_USE_USER_TIERS).
                # Skipped when adaptive is active, which owns the limit instead.
                if adaptive is None:
                    _tiered = _apply_user_tiers(
                        _request, _eff_rate, limit_key, _settings
                    )
                    if _tiered is not None:
                        limit, period, limit_key = _tiered

                # The decorator counts its own key with its own algorithm,
                # whether or not RateLimitMiddleware also checked the request
                # (the two use different keys, so nothing is counted twice).
                # Handle algorithm-specific logic
                charge = _Charge()
                view = (
                    func
                    if charge_if is None
                    else _settling(func, charge, charge_if, _request)
                )
                if _algorithm in _TOKEN_ALGORITHMS:
                    return _handle_token_bucket_algorithm(
                        view,
                        _request,
                        args,
                        kwargs,
                        backend_instance,
                        limit_key,
                        limit,
                        period,
                        block,
                        algorithm_config,
                        response_callback=response_callback,
                        shadow=shadow,
                        cost=request_cost,
                        algorithm=_algorithm,
                        charge=charge,
                    )

                if _algorithm == "leaky_bucket":
                    # Leaky bucket needs a backend with an atomic, correct
                    # implementation (the database backend provides
                    # ``leaky_bucket_check``). The generic in-storage fallback is
                    # not reliable across all backends, so where native support
                    # is missing we warn and fall back to standard window
                    # limiting rather than silently mis-counting.
                    if hasattr(backend_instance, "leaky_bucket_check"):
                        return _handle_leaky_bucket_algorithm(
                            view,
                            _request,
                            args,
                            kwargs,
                            backend_instance,
                            limit_key,
                            limit,
                            period,
                            block,
                            algorithm_config,
                            response_callback=response_callback,
                            shadow=shadow,
                            cost=request_cost,
                            charge=charge,
                        )
                    logger.warning(
                        "algorithm='leaky_bucket' requires a backend with native "
                        "leaky-bucket support (e.g. the database backend); %s does "
                        "not, so standard window limiting is applied instead.",
                        type(backend_instance).__name__,
                    )

                # Standard rate limiting (sliding_window or fixed_window)
                return _handle_standard_rate_limiting(
                    view,
                    _request,
                    args,
                    kwargs,
                    backend_instance,
                    limit_key,
                    limit,
                    period,
                    block,
                    response_callback=response_callback,
                    shadow=shadow,
                    cost=request_cost,
                    charge=charge,
                )

        return wrapper

    return decorator


def _run_bucket_check(
    algorithm: str,
    backend_instance: Any,
    limit_key: str,
    limit: int,
    period: int,
    cost: int,
    algorithm_config: Optional[Dict[str, Any]],
    charge: Optional[_Charge] = None,
) -> Tuple[bool, Dict[str, Any], int, Optional[int]]:
    """Run a (synchronous) token/leaky bucket check.

    Returns ``(is_allowed, metadata, remaining, reset_time)``. Used by the async
    decorator via ``sync_to_async`` so async views get true bucket semantics.
    ``reset_time`` is the leaky bucket's ``X-RateLimit-Reset``, read here, in
    the same worker thread, as the sync path reads it, so that both paths send
    the same headers; it is ``None`` for token bucket, whose headers do not
    use it.
    """
    if algorithm == "leaky_bucket":
        algorithm_instance: Any = LeakyBucketAlgorithm(algorithm_config)
        is_allowed, metadata = algorithm_instance.is_allowed(
            backend_instance, limit_key, limit, period, request_cost=cost
        )
        remaining = int(metadata.get("space_remaining", 0)) if metadata else 0
        reset_time: Optional[int] = _get_reset_time(backend_instance, limit_key, period)
    else:
        algorithm_instance = _TOKEN_ALGORITHMS[algorithm](algorithm_config)
        try:
            is_allowed, metadata = algorithm_instance.is_allowed(
                backend_instance, limit_key, limit, period, tokens_requested=cost
            )
        except TypeError:
            is_allowed, metadata = algorithm_instance.is_allowed(
                backend_instance, limit_key, limit, period
            )
        remaining = int(metadata.get("tokens_remaining", 0)) if metadata else 0
        reset_time = None
    if is_allowed and charge is not None:
        charge.bucket(
            algorithm_instance, backend_instance, limit_key, limit, period, cost
        )
    return is_allowed, metadata, remaining, reset_time


def _attach_request_context(
    request: Any,
    *,
    key: str,
    allowed: bool,
    backend_instance: Any,
    limit: int = 0,
    remaining: int = 0,
    algorithm: str = "sliding_window",
    check_duration: float = 0.0,
) -> None:
    """Attach a RateLimitContext to ``request.ratelimit``.

    The standard sync path builds a full context, but the token/leaky-bucket and
    async paths historically did not, so ``PrometheusMetricsMiddleware`` (and any
    user middleware that reads ``request.ratelimit``) saw nothing for them. This
    attaches a lightweight context so auto-instrumentation works uniformly across
    algorithms and the sync/async paths.
    """
    if request is None:
        return
    try:
        request.ratelimit = RateLimitContext(
            request=request,
            key=key,
            limit=limit,
            remaining=remaining,
            algorithm=algorithm,
            allowed=allowed,
            backend_name=getattr(backend_instance, "name", None)
            or type(backend_instance).__name__,
            check_duration=check_duration,
        )
    except Exception:  # pragma: no cover - must never break rate limiting
        pass  # nosec B110 - attaching observability context must never raise


def _handle_token_bucket_algorithm(
    func: Callable,
    _request: Any,
    args: tuple,
    kwargs: dict,
    backend_instance: Any,
    limit_key: str,
    limit: int,
    period: int,
    block: bool,
    algorithm_config: Optional[Dict[str, Any]],
    response_callback: Optional[Callable] = None,
    shadow: bool = False,
    cost: int = 1,
    algorithm: str = "token_bucket",
    charge: Optional[_Charge] = None,
) -> Any:
    """Handle token bucket and GCRA algorithm logic.

    Only the limiter's own work runs inside the ``try``: if it fails, the
    request falls back to window counting. The view runs once, after it, so an
    exception the view raises propagates instead of being taken for a limiter
    failure (which used to run the view a second time).
    """
    check_started = time.perf_counter()
    try:
        algorithm_instance = _TOKEN_ALGORITHMS[algorithm](algorithm_config)
        # Token bucket natively supports cost via its ``tokens_requested`` arg.
        try:
            is_allowed, metadata = algorithm_instance.is_allowed(
                backend_instance, limit_key, limit, period, tokens_requested=cost
            )
        except TypeError:
            # Older algorithm signature without tokens_requested kwarg —
            # fall back to 1 token per request.
            is_allowed, metadata = algorithm_instance.is_allowed(
                backend_instance, limit_key, limit, period
            )
        if is_allowed and charge is not None:
            charge.bucket(
                algorithm_instance, backend_instance, limit_key, limit, period, cost
            )

        # Apply shadow mode.
        decision = handle_shadow_decision(
            allowed=is_allowed,
            shadow=shadow,
            request=_request,
            key=limit_key,
            limit=limit,
            remaining=int(metadata.get("tokens_remaining", 0)) if metadata else 0,
            algorithm=algorithm,
            backend=type(backend_instance).__name__,
            cost=cost,
            duration_ms=(time.perf_counter() - check_started) * 1000,
        )
        is_allowed = decision.allow
        _attach_request_context(
            _request,
            key=limit_key,
            allowed=is_allowed,
            backend_instance=backend_instance,
            limit=limit,
            remaining=int(metadata.get("tokens_remaining", 0)) if metadata else 0,
            algorithm=algorithm,
            check_duration=time.perf_counter() - check_started,
        )

        if not is_allowed and block:
            # Carry the same machine-readable headers on the 429 that the
            # allowed path and the sliding/fixed-window block path emit, so
            # clients can back off correctly under a token-bucket limit.
            response = _create_rate_limit_response(
                request=_request,
                response_callback=response_callback,
            )
            add_token_bucket_headers(
                response, metadata, limit, period, rate_limited=True
            )
            return response

    except Exception as e:
        # If token bucket fails, fall back to standard rate limiting
        if isinstance(e, NotImplementedError):
            # The backend cannot run a bucket (MongoDB before 4.2, a multi
            # backend whose bucket children are down): expected, not an error.
            logger.debug("Token bucket unavailable (%s); counting in windows.", e)
        else:
            logger.error(
                "Token bucket algorithm failed with error: %s. "
                "Falling back to standard rate limiting.",
                str(e),
            )
        # Fall back to standard algorithm, preserving shadow + cost
        return _handle_standard_rate_limiting(
            func,
            _request,
            args,
            kwargs,
            backend_instance,
            limit_key,
            limit,
            period,
            block,
            response_callback=response_callback,
            shadow=shadow,
            cost=cost,
            charge=charge,
        )

    if not is_allowed:
        # Not blocking: mark the request and serve it.
        if _request:
            _request.rate_limit_exceeded = True
        elif args and hasattr(args[0], "META"):
            args[0].rate_limit_exceeded = True

    response = func(*args, **kwargs)
    # The request was served, so leave Retry-After entirely alone -- a 429 the
    # view chose to return is answering a different question.
    add_token_bucket_headers(response, metadata, limit, period, rate_limited=False)
    return response


def _handle_leaky_bucket_algorithm(
    func: Callable,
    _request: Any,
    args: tuple,
    kwargs: dict,
    backend_instance: Any,
    limit_key: str,
    limit: int,
    period: int,
    block: bool,
    algorithm_config: Optional[Dict[str, Any]],
    response_callback: Optional[Callable] = None,
    shadow: bool = False,
    cost: int = 1,
    charge: Optional[_Charge] = None,
) -> Any:
    """Handle leaky bucket algorithm logic.

    Mirrors :func:`_handle_token_bucket_algorithm`. Backends that implement
    ``leaky_bucket_check`` (e.g. the database backend) get an atomic check; the
    others use :class:`LeakyBucketAlgorithm`'s generic fallback. As there, the
    view runs once, outside the ``try`` that guards the limiter.
    """
    check_started = time.perf_counter()
    try:
        algorithm_instance = LeakyBucketAlgorithm(algorithm_config)
        # Leaky bucket takes per-request weight via its ``request_cost`` kwarg.
        is_allowed, metadata = algorithm_instance.is_allowed(
            backend_instance, limit_key, limit, period, request_cost=cost
        )

        remaining = int(metadata.get("space_remaining", 0)) if metadata else 0
        if is_allowed and charge is not None:
            charge.bucket(
                algorithm_instance, backend_instance, limit_key, limit, period, cost
            )

        # Apply shadow mode.
        decision = handle_shadow_decision(
            allowed=is_allowed,
            shadow=shadow,
            request=_request,
            key=limit_key,
            limit=limit,
            remaining=remaining,
            algorithm="leaky_bucket",
            backend=type(backend_instance).__name__,
            cost=cost,
            duration_ms=(time.perf_counter() - check_started) * 1000,
        )
        is_allowed = decision.allow
        _attach_request_context(
            _request,
            key=limit_key,
            allowed=is_allowed,
            backend_instance=backend_instance,
            limit=limit,
            remaining=remaining,
            algorithm="leaky_bucket",
            check_duration=time.perf_counter() - check_started,
        )

        reset_time = _get_reset_time(backend_instance, limit_key, period)

        if not is_allowed and block:
            # Emit the rate-limit headers on the 429 as well (parity with the
            # allowed path and the window-algorithm block path).
            response = _create_rate_limit_response(
                request=_request,
                response_callback=response_callback,
            )
            add_rate_limit_headers(response, limit, remaining, reset_time, period)
            return response

    except Exception as e:
        # If leaky bucket fails, fall back to standard rate limiting.
        logger.error(
            "Leaky bucket algorithm failed with error: %s. "
            "Falling back to standard rate limiting.",
            str(e),
        )
        return _handle_standard_rate_limiting(
            func,
            _request,
            args,
            kwargs,
            backend_instance,
            limit_key,
            limit,
            period,
            block,
            response_callback=response_callback,
            shadow=shadow,
            cost=cost,
            charge=charge,
        )

    if not is_allowed:
        # Not blocking: mark the request and serve it.
        if _request:
            _request.rate_limit_exceeded = True
        elif args and hasattr(args[0], "META"):
            args[0].rate_limit_exceeded = True

    response = func(*args, **kwargs)
    add_rate_limit_headers(response, limit, remaining, reset_time, period)
    return response


def check_rate_limit(
    ctx: RateLimitContext,
    backend_instance: Any,
    cost: int = 1,
) -> RateLimitContext:
    """
    Check rate limit using context and backend.

    Args:
        ctx: The rate limit context
        backend_instance: The backend to use
        cost: Number of tokens / increments to consume for this request.
              New in v3.0.0 — defaults to 1 for backwards compatibility.

    Returns:
        Updated context with result
    """
    start_time = time.time()
    try:
        # hit() records the request (with its cost, atomically on the
        # built-in backends) only when it fits under the limit (#99).
        hit = backend_hit(backend_instance, ctx.key, ctx.period, ctx.limit, cost)
        ctx.current_count = hit.count
        ctx.remaining = hit.remaining
        ctx.allowed = hit.allowed
        ctx.reset_time = _get_reset_time(backend_instance, ctx.key, ctx.period)

    except Exception:
        # Re-raise to be handled by caller (who can decide on fail-open)
        raise

    ctx.check_duration = time.time() - start_time

    # Record metrics
    try:
        from .config import get_settings

        if get_settings().collect_metrics:
            get_metrics().record_request(
                key=ctx.key,
                allowed=ctx.allowed,
                duration_ms=ctx.check_duration * 1000,
                backend=backend_instance.__class__.__name__,
            )
    except Exception:
        pass  # nosec B110 - intentional: metrics should never break rate limiting

    return ctx


def _handle_standard_rate_limiting(
    func: Callable,
    _request: Any,
    args: tuple,
    kwargs: dict,
    backend_instance: Any,
    limit_key: str,
    limit: int,
    period: int,
    block: bool,
    response_callback: Optional[Callable] = None,
    shadow: bool = False,
    cost: int = 1,
    charge: Optional[_Charge] = None,
) -> Any:
    """Handle standard rate limiting (sliding_window or fixed_window)."""
    # Create context
    ctx = RateLimitContext(
        request=_request,
        key=limit_key,
        limit=limit,
        period=period,
        backend_name=getattr(backend_instance, "name", None)
        or type(backend_instance).__name__,
    )

    try:
        ctx = check_rate_limit(ctx, backend_instance, cost=cost)
    except BackendError as e:
        handler = get_exception_handler()
        return handler(_request, e)
    if charge is not None and ctx.allowed and ctx.current_count:
        charge.window(backend_instance, limit_key, period, cost)

    # Apply shadow mode and observability in one place.
    decision = handle_shadow_decision(
        allowed=ctx.allowed,
        shadow=shadow,
        request=_request,
        key=limit_key,
        limit=limit,
        remaining=ctx.remaining,
        algorithm=getattr(backend_instance, "_algorithm", "sliding_window"),
        backend=type(backend_instance).__name__,
        cost=cost,
        duration_ms=ctx.check_duration * 1000,
    )
    ctx.allowed = decision.allow
    if decision.shadowed:
        ctx.metadata["shadow"] = True

    # Attach context to request
    if _request:
        _request.ratelimit = ctx

    if not ctx.allowed:
        if block:
            response = _create_rate_limit_response(
                request=_request,
                response_callback=response_callback,
            )
            add_rate_limit_headers(
                response, ctx.limit, ctx.remaining, ctx.reset_time, ctx.period
            )
            return response
        else:
            # Add rate limit headers but don't block
            if _request:
                _request.rate_limit_exceeded = True
            elif args and hasattr(args[0], "META"):
                args[0].rate_limit_exceeded = True

            # Execute function
            response = func(*args, **kwargs)
            add_rate_limit_headers(
                response, ctx.limit, ctx.remaining, ctx.reset_time, ctx.period
            )
            return response

    # Execute the original function
    response = func(*args, **kwargs)

    # Add rate limit headers
    add_rate_limit_headers(
        response,
        ctx.limit,
        ctx.remaining,
        ctx.reset_time,
        ctx.period,
    )
    return response


@deprecated(
    "Stack one @rate_limit decorator per limit instead; ratelimit_batch sets no "
    "rate-limit headers and ignores RATELIMIT_ENABLE and fail-open."
)
def ratelimit_batch(
    checks: list[dict[str, Any]],
    block: bool = True,
    backend: Optional[str] = None,
) -> Callable:
    """
    Apply multiple rate limits in a batch.

    Args:
        checks: List of config dicts. Each dict must have 'rate' and 'key'.
               Optionally 'group' to Namespace the limit.
               Example: [
                   {"rate": "5/m", "key": "ip", "group": "ip_limit"},
                   {"rate": "100/h", "key": "user", "group": "user_limit"}
               ]
        block: If True, blocks if ANY limit is exceeded.
        backend: Backend to use.

    Returns:
        Decorated function.
    """

    def decorator(func: Callable) -> Callable:
        @functools.wraps(func)
        def wrapper(*args: Any, **kwargs: Any) -> Any:
            request = _get_request_from_args(*args, **kwargs)
            if not request:
                return func(*args, **kwargs)

            backend_instance = get_backend(backend)

            # Prepare batch inputs
            batch_inputs = []
            parsed_configs = []

            for config in checks:
                rate_str = config.get("rate")
                key_func = config.get("key")

                # Check method constraint
                methods = config.get("method", None)
                if methods:
                    if isinstance(methods, str):
                        methods = [methods]
                    if request.method not in methods:
                        continue

                if not rate_str:
                    continue

                try:
                    limit, period = parse_rate(rate_str)
                    limit_key = generate_key(
                        cast(Union[str, Callable], key_func), request, *args, **kwargs
                    )

                    group = config.get("group")
                    if group:
                        limit_key = f"{group}:{limit_key}"

                    parsed_configs.append(config)
                    batch_inputs.append(
                        {"key": limit_key, "limit": limit, "period": period}
                    )
                except Exception as e:
                    logger.warning(f"Failed to prepare batch check item: {e}")
                    continue

            if not batch_inputs:
                return func(*args, **kwargs)

            try:
                # Execute batch check
                # BaseBackend.check_batch returns List[Tuple[bool, Dict]]
                results = backend_instance.check_batch(batch_inputs)
            except Exception as e:
                logger.error(f"Batch rate limit check failed: {e}")
                # Fail open
                return func(*args, **kwargs)

            # Analyze results
            blocked = False
            for i, (allowed, meta) in enumerate(results):
                if not allowed:
                    blocked = True
                    # We could inspect parsed_configs[i] here
                    break

            if blocked and block:
                return HttpResponseTooManyRequests(get_rate_limit_error_message())

            return func(*args, **kwargs)

        return wrapper

    return decorator


def aratelimit(
    key: Union[str, Callable] = "ip",
    rate: Optional[str] = None,
    method: Optional[Union[str, list]] = None,
    block: bool = True,
    backend: Optional[str] = None,
    **kwargs: Any,
) -> Callable:
    """
    Async rate limit decorator.

    Args:
        key: Rate limit key or callable
        rate: Rate limit string (e.g. "5/m")
        method: HTTP method(s) to apply limit to
        block: Whether to block on limit exceeded
        backend: Backend name (e.g. "redis").
    """

    def decorator(func: Callable) -> Callable:
        from .config import get_settings

        # A user key (the lazy request.user) or a callable may query the ORM,
        # which Django forbids on the event loop: those resolve in a thread.
        # An ``async def`` key is awaited on the event loop instead.
        key_is_async = _is_async_key(key)
        resolve_in_thread = _resolution_needs_thread(
            None if key_is_async else key, rate
        )

        @functools.wraps(func)
        async def wrapper(*args: Any, **kwargs: Any) -> Any:
            current = get_settings()
            if not current.enabled:
                return await func(*args, **kwargs)

            request = _get_request_from_args(*args, **kwargs)
            if not request:
                return await func(*args, **kwargs)

            # Check methods
            if method:
                methods = [method] if isinstance(method, str) else method
                if request.method not in methods:
                    return await func(*args, **kwargs)

            rate_str = rate if rate is not None else current.default_limit
            backend_instance = get_async_backend(backend)
            awaited_key = (
                await _await_key(key, request, *args, **kwargs)
                if key_is_async
                else None
            )

            # A key or rate that cannot be resolved raises; it used to serve
            # the request with no limit. An empty key is still accepted here
            # (every such request shares one counter), as before 4.13.1.
            def _resolve() -> ResolvedLimit:
                return resolve_effective_rate(
                    key=key,
                    rate=rate_str,
                    request=request,
                    args=args,
                    kwargs=kwargs,
                    validate_key=False,
                    generated_key=awaited_key,
                )

            if resolve_in_thread:
                resolved = await sync_to_async(_resolve)()
            else:
                resolved = _resolve()
            limit_key, limit, period = resolved.key, resolved.limit, resolved.period

            # Async check
            remaining = 0
            reset_time = int(time.time()) + period
            try:
                allowed, meta = await backend_instance.acheck_rate_limit(
                    limit_key, limit, period
                )
                # Extract remaining and reset from meta if available
                if meta:
                    remaining = meta.get("remaining", 0)
                    reset_time = meta.get("reset_time", reset_time)
            except Exception as e:
                logger.exception(f"Async backend check failed: {e}")
                # Honor the backend's fail_open setting instead of always
                # failing open. With fail_open=False a backend outage must
                # fail closed (deny), not silently allow every request.
                fail_open = getattr(backend_instance, "fail_open", True)
                if not fail_open:
                    response = _global_limit_response(
                        request
                    ) or HttpResponseTooManyRequests(get_rate_limit_error_message())
                    add_rate_limit_headers(response, limit, 0, reset_time, period)
                    return response
                allowed = True
                remaining = limit  # Assume full quota on error (fail open)

            if not allowed and block:
                response = _global_limit_response(
                    request
                ) or HttpResponseTooManyRequests(get_rate_limit_error_message())
                add_rate_limit_headers(response, limit, 0, reset_time, period)
                return response

            # Set flag on request for non-blocking mode
            if not allowed:
                request.rate_limit_exceeded = True

            # Call the view and add headers to response
            response = await func(*args, **kwargs)

            # Add rate limit headers to the response
            if hasattr(response, "__setitem__"):
                add_rate_limit_headers(response, limit, remaining, reset_time, period)

            return response

        return wrapper

    return decorator
