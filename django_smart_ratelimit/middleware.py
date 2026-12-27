"""
Rate limiting middleware for Django applications.

This module provides middleware that can apply rate limiting to all requests
or specific patterns based on configuration.
"""

import time
from typing import Any, Callable, Optional, Tuple

from asgiref.sync import iscoroutinefunction, markcoroutinefunction, sync_to_async

from django.http import HttpRequest, HttpResponse
from django.utils.decorators import sync_and_async_middleware

from .backends import get_backend
from .backends.base import abackend_hit, backend_hit
from .backends.utils import parse_rate
from .decorator import _global_limit_response, get_exception_handler
from .exceptions import BackendError, RateLimitException
from .key_functions import (
    _await_key,
    _is_async_key,
    _reject_async_key_on_sync_view,
    generate_key,
    get_ip_key,
)
from .utils import (
    HttpResponseTooManyRequests,
    add_rate_limit_headers,
    get_rate_for_path,
    get_rate_limit_error_message,
    load_function_from_string,
    should_skip_path,
    should_skip_static_media,
)


def _safe_header_int(headers: Any, name: str, default: int) -> int:
    """Parse an integer rate-limit header, tolerating a missing/non-int value.

    Guards the header-merge logic: ``int(headers.get(name, float("inf")))`` raised
    ``OverflowError`` when ``X-RateLimit-Limit`` was present but
    ``X-RateLimit-Remaining`` was not (``int(inf)``).
    """
    raw = headers.get(name)
    if raw is None:
        return default
    try:
        return int(raw)
    except (TypeError, ValueError):
        return default


@sync_and_async_middleware
class RateLimitMiddleware:
    """Middleware for applying rate limiting to Django requests.

    Configuration in settings.py:

    RATELIMIT_MIDDLEWARE = {
        'DEFAULT_RATE': '100/m',  # 100 requests per minute
        'BACKEND': 'redis',
        'KEY_FUNCTION': (
            'django_smart_ratelimit.middleware.default_key_function'
        ),
        'BLOCK': True,
        'SKIP_PATHS': ['/admin/', '/api/health/'],
        'RATE_LIMITS': {
            '/api/': '1000/h',  # Different rate for API endpoints
            '/auth/login/': '5/m',  # Stricter rate for login
        }
    }
    """

    def __init__(self, get_response: Callable):
        """Initialize the middleware with configuration."""
        self.get_response = get_response

        # Load configuration
        from django_smart_ratelimit.config import get_settings

        settings = get_settings()
        self.enabled = settings.enabled  # Global enable/disable setting
        middleware_config = settings.middleware_config

        self.default_rate = middleware_config.get("DEFAULT_RATE", "100/m")
        self.backend_name = middleware_config.get("BACKEND", None)
        self.key_function = self._load_key_function(
            middleware_config.get("KEY_FUNCTION")
        )
        # An ``async def`` KEY_FUNCTION is awaited on the async path; on a
        # sync stack it is refused below, when the middleware is loaded.
        self.key_function_is_async = _is_async_key(self.key_function)
        self.block = middleware_config.get("BLOCK", True)
        self.skip_paths = middleware_config.get("SKIP_PATHS", [])
        self.rate_limits = middleware_config.get("RATE_LIMITS", {})
        # v3: optional CIDR-based allow/deny lists. Accept any of: an IPList
        # instance, iterable of CIDR strings, file path, or URL. Parse ONCE here
        # rather than on every request, so (a) a URL/file-backed feed is not
        # re-fetched/re-read per request (it refreshes on its own interval), and
        # (b) a malformed inline CIDR raises at startup instead of silently
        # disabling the list (failing open) on every request.
        from .policy import parse_ip_list

        self.allow_list = parse_ip_list(middleware_config.get("ALLOW_LIST", None))
        self.deny_list = parse_ip_list(middleware_config.get("DENY_LIST", None))
        # v3: when True, rate-limit decisions are logged but not enforced.
        self.shadow = bool(middleware_config.get("SHADOW", False))

        # v4.2: when True, a matching database-backed RateLimitRule overrides the
        # static RATE_LIMITS / DEFAULT_RATE configuration for the request.
        self.use_dynamic_rules = bool(getattr(settings, "use_dynamic_rules", False))

        # v4.3: when True, an authenticated user's per-user override / tier
        # adjusts the resolved rate (and gives the user their own bucket).
        self.use_user_tiers = bool(getattr(settings, "use_user_tiers", False))

        # v4.4: when True, every decision is recorded as a RateLimitEvent for the
        # analytics dashboard / offender reporting (one DB write per request).
        self.log_events = bool(getattr(settings, "log_events", False))

        # Validate every configured rate at startup (fail fast). Previously a
        # malformed DEFAULT_RATE or RATE_LIMITS entry was only parsed per request,
        # so a typo produced a hard 500 on every matching request in production
        # rather than surfacing at deploy time. parse_rate raises
        # ImproperlyConfigured on a bad rate string.
        parse_rate(self.default_rate)
        for _pattern, _rate in self.rate_limits.items():
            parse_rate(_rate)

        # Initialize backend
        self.backend = get_backend(self.backend_name)

        self.async_mode = iscoroutinefunction(self.get_response)
        if self.key_function_is_async and not self.async_mode:
            _reject_async_key_on_sync_view(
                self.key_function, "RATELIMIT_MIDDLEWARE['KEY_FUNCTION']"
            )
        if self.async_mode:
            # Django decides how to call each middleware by inspecting the
            # instance. Unmarked, an async chain treats ``__call__`` as sync
            # and hands the next middleware an un-awaited coroutine instead
            # of a response (#117).
            markcoroutinefunction(self)

    def _resolve_rule_key(self, rule: Any, request: HttpRequest) -> str:
        """Resolve the per-client key value for a dynamic rule's ``key`` spec."""
        spec = (getattr(rule, "key", "") or "ip").strip()
        if spec.startswith("header:"):
            header = spec.split(":", 1)[1].strip()
            meta = "HTTP_" + header.upper().replace("-", "_")
            return request.META.get(meta, "") or "anonymous"
        if spec == "user":
            user = getattr(request, "user", None)
            if user is not None and getattr(user, "is_authenticated", False):
                return f"user:{user.pk}"
            return get_ip_key(request)
        return get_ip_key(request)

    def _resolve_request_limit(
        self, request: HttpRequest, base_key: Optional[str] = None
    ) -> Tuple[str, str, bool]:
        """Return ``(rate, key, block)`` for a request.

        A matching database-backed ``RateLimitRule`` (when
        ``RATELIMIT_USE_DYNAMIC_RULES`` is on) takes precedence over the static
        ``RATE_LIMITS`` / ``DEFAULT_RATE`` configuration. ``base_key`` is the
        key an ``async def`` KEY_FUNCTION returned, already awaited.
        """
        if self.use_dynamic_rules:
            from .rules import rule_engine

            rule = rule_engine.get_rule_for_request(request)
            if rule is not None:
                key = f"rule:{rule.name}:{self._resolve_rule_key(rule, request)}"
                return self._maybe_apply_tiers(
                    request, rule.rate, key, rule.block, rule.name
                )

        rate = get_rate_for_path(request.path, self.rate_limits, self.default_rate)
        if base_key is None:
            base_key = generate_key(self.key_function, request)
        if rate != self.default_rate:
            key = f"{base_key}:{request.path.strip('/')}"
        else:
            key = base_key
        return self._maybe_apply_tiers(request, rate, key, self.block, "")

    def _maybe_apply_tiers(
        self, request: HttpRequest, rate: str, key: str, block: bool, scope: str
    ) -> Tuple[str, str, bool]:
        """Apply per-user override/tier to the rate (and bucket per user).

        No-op unless ``RATELIMIT_USE_USER_TIERS`` is on. For an authenticated
        user, the rate becomes their effective (override/tier) rate and the key
        becomes per-user so each user is limited independently at their own rate.
        """
        if not self.use_user_tiers:
            return rate, key, block

        from .tiers import resolve_effective_user_rate

        new_rate = resolve_effective_user_rate(request, rate, scope)
        user = getattr(request, "user", None)
        if user is not None and getattr(user, "is_authenticated", False):
            key = f"user:{user.pk}:{scope or key}"
        return new_rate, key, block

    def _record_event(
        self,
        request: HttpRequest,
        key: str,
        allowed: bool,
        count: int,
        limit: int,
    ) -> None:
        """Record a RateLimitEvent for analytics (best-effort, never raises)."""
        if not self.log_events:
            return
        try:
            from .models import RateLimitEvent

            # Recover the rule name from a "rule:<name>:..." key, if present.
            rule_name = ""
            if key.startswith("rule:"):
                rule_name = key.split(":", 2)[1]

            user = getattr(request, "user", None)
            user_id = (
                user.pk
                if (user is not None and getattr(user, "is_authenticated", False))
                else None
            )
            RateLimitEvent.objects.create(
                key=key[:255],
                rule_name=rule_name[:100],
                path=(getattr(request, "path", "") or "")[:500],
                method=(getattr(request, "method", "") or "")[:10],
                allowed=allowed,
                count=count,
                limit=limit,
                ip_address=request.META.get("REMOTE_ADDR"),
                user_id=user_id,
            )
        except Exception:  # pragma: no cover - analytics must never break a request
            pass  # nosec B110 - event logging is best-effort

    def __call__(self, request: HttpRequest) -> HttpResponse:
        """Process the request and apply rate limiting."""
        if self.async_mode:
            return self.__acall__(request)  # type: ignore[return-value]

        # Check if rate limiting is globally disabled via RATELIMIT_ENABLE setting
        if not self.enabled:
            return self.get_response(request)

        # Skip static and media files (uses Django's STATIC_URL/MEDIA_URL settings)
        # Security: Prevents rate limit bypass when custom prefixes are configured
        if should_skip_static_media(request):
            return self.get_response(request)

        # Check if path should be skipped based on configured patterns
        if should_skip_path(request.path, self.skip_paths):
            return self.get_response(request)

        # v3: CIDR allow/deny list check. Deny wins over allow.
        from .pipeline import (
            POLICY_ALLOW,
            POLICY_DENY,
            apply_policy_lists,
            attach_request_context,
            handle_shadow_decision,
        )

        policy = apply_policy_lists(
            request, allow_list=self.allow_list, deny_list=self.deny_list
        )
        if policy == POLICY_ALLOW:
            return self.get_response(request)
        if policy == POLICY_DENY:
            if self.shadow:
                # Log the block but don't enforce.
                handle_shadow_decision(
                    allowed=False,
                    shadow=True,
                    request=request,
                    key="deny_list",
                    limit=0,
                    remaining=0,
                    algorithm="policy",
                    backend="middleware",
                )
            else:
                message = get_rate_limit_error_message(include_details=True)
                response = _global_limit_response(
                    request
                ) or HttpResponseTooManyRequests(message)
                add_rate_limit_headers(response, 0, 0, int(time.time()))
                return response

        # Resolve the limit for this request: a matching dynamic DB rule takes
        # precedence over the static RATE_LIMITS / DEFAULT_RATE config.
        rate, key, block = self._resolve_request_limit(request)
        limit, period = parse_rate(rate)

        # Check rate limit
        check_started = time.perf_counter()
        try:
            # Only a request that fits under the limit is recorded (#99).
            current_count = backend_hit(self.backend, key, period, limit).count
        except BackendError as e:
            # Handle backend errors based on configuration
            handler = get_exception_handler()
            return handler(request, e)

        # Mark that middleware has processed this request to prevent double-counting
        setattr(request, "_ratelimit_middleware_processed", True)
        setattr(request, "_ratelimit_middleware_limit", limit)
        setattr(
            request, "_ratelimit_middleware_remaining", max(0, limit - current_count)
        )
        check_duration = time.perf_counter() - check_started
        # Only the decorator used to attach request.ratelimit, so
        # PrometheusMetricsMiddleware did not count middleware traffic.
        attach_request_context(
            request,
            key=key,
            allowed=current_count <= limit,
            backend_name=type(self.backend).__name__,
            limit=limit,
            remaining=max(0, limit - current_count),
            algorithm=getattr(self.backend, "_algorithm", "sliding_window"),
            check_duration=check_duration,
        )

        self._record_event(request, key, current_count <= limit, current_count, limit)

        if current_count > limit:
            # v3: shadow mode downgrades a real block to a log line.
            decision = handle_shadow_decision(
                allowed=False,
                shadow=self.shadow,
                request=request,
                key=key,
                limit=limit,
                remaining=0,
                algorithm=getattr(self.backend, "_algorithm", "sliding_window"),
                backend=type(self.backend).__name__,
                duration_ms=check_duration * 1000,
            )
            if not decision.allow and block:
                message = get_rate_limit_error_message(include_details=True)
                response = _global_limit_response(
                    request
                ) or HttpResponseTooManyRequests(message)
                add_rate_limit_headers(
                    response, limit, 0, int(time.time() + period), period
                )
                return response

        # Process the request
        response = self.get_response(request)

        # Only add rate limit headers if they haven't been set by a decorator
        # or if this middleware has a more restrictive limit
        if (
            not hasattr(response, "headers")
            or "X-RateLimit-Limit" not in response.headers
        ):
            # Add rate limit headers
            add_rate_limit_headers(
                response,
                limit,
                max(0, limit - current_count),
                int(time.time() + period),
                period,
            )
        else:
            # Headers already exist (likely from decorator), check if middleware
            # is more restrictive.
            middleware_remaining = max(0, limit - current_count)
            existing_limit = _safe_header_int(
                response.headers, "X-RateLimit-Limit", limit
            )
            existing_remaining = _safe_header_int(
                response.headers, "X-RateLimit-Remaining", middleware_remaining
            )

            # If middleware is more restrictive, update headers
            if limit < existing_limit or middleware_remaining < existing_remaining:
                add_rate_limit_headers(
                    response,
                    limit,
                    middleware_remaining,
                    int(time.time() + period),
                    period,
                )

        return response

    async def __acall__(self, request: HttpRequest) -> HttpResponse:
        """Process the request and apply rate limiting asynchronously."""
        # Check if rate limiting is globally disabled via RATELIMIT_ENABLE setting
        if not self.enabled:
            return await self.get_response(request)

        # Skip static and media files (uses Django's STATIC_URL/MEDIA_URL settings)
        # Security: Prevents rate limit bypass when custom prefixes are configured
        if should_skip_static_media(request):
            return await self.get_response(request)

        # Check if path should be skipped based on configured patterns
        if should_skip_path(request.path, self.skip_paths):
            return await self.get_response(request)

        # v3: CIDR allow/deny list check. Deny wins over allow.
        from .pipeline import (
            POLICY_ALLOW,
            POLICY_DENY,
            apply_policy_lists,
            attach_request_context,
            handle_shadow_decision,
        )

        policy = apply_policy_lists(
            request, allow_list=self.allow_list, deny_list=self.deny_list
        )
        if policy == POLICY_ALLOW:
            return await self.get_response(request)
        if policy == POLICY_DENY:
            if self.shadow:
                handle_shadow_decision(
                    allowed=False,
                    shadow=True,
                    request=request,
                    key="deny_list",
                    limit=0,
                    remaining=0,
                    algorithm="policy",
                    backend="middleware",
                )
            else:
                message = get_rate_limit_error_message(include_details=True)
                response = _global_limit_response(
                    request
                ) or HttpResponseTooManyRequests(message)
                add_rate_limit_headers(response, 0, 0, int(time.time()))
                return response

        # Resolve the limit for this request: a matching dynamic DB rule takes
        # precedence over the static RATE_LIMITS / DEFAULT_RATE config.
        # Key functions (a lazy request.user), dynamic rules and tiers may hit
        # the ORM, which Django forbids from async code: those run in a thread.
        # The default IP key reads only the request and resolves inline, so the
        # common configuration does not funnel every request through the one
        # thread-sensitive worker thread. An ``async def`` KEY_FUNCTION is
        # awaited here, on the event loop (also when a dynamic rule then
        # supplies the key instead).
        base_key = (
            await _await_key(self.key_function, request)
            if self.key_function_is_async
            else None
        )
        if (
            (self.key_function_is_async or self.key_function is default_key_function)
            and not self.use_dynamic_rules
            and not self.use_user_tiers
        ):
            rate, key, block = self._resolve_request_limit(request, base_key)
        else:
            rate, key, block = await sync_to_async(self._resolve_request_limit)(
                request, base_key
            )
        limit, period = parse_rate(rate)

        # Check rate limit
        check_started = time.perf_counter()
        try:
            hit = await abackend_hit(self.backend, key, period, limit)
            current_count = hit.count
        except BackendError as e:
            # Handle backend errors based on configuration
            handler = get_exception_handler()
            return handler(request, e)

        # Mark that middleware has processed this request to prevent double-counting
        setattr(request, "_ratelimit_middleware_processed", True)
        setattr(request, "_ratelimit_middleware_limit", limit)
        setattr(
            request, "_ratelimit_middleware_remaining", max(0, limit - current_count)
        )
        check_duration = time.perf_counter() - check_started
        # Only the decorator used to attach request.ratelimit, so
        # PrometheusMetricsMiddleware did not count middleware traffic.
        attach_request_context(
            request,
            key=key,
            allowed=current_count <= limit,
            backend_name=type(self.backend).__name__,
            limit=limit,
            remaining=max(0, limit - current_count),
            algorithm=getattr(self.backend, "_algorithm", "sliding_window"),
            check_duration=check_duration,
        )

        if self.log_events:
            await sync_to_async(self._record_event)(
                request, key, current_count <= limit, current_count, limit
            )

        if current_count > limit:
            decision = handle_shadow_decision(
                allowed=False,
                shadow=self.shadow,
                request=request,
                key=key,
                limit=limit,
                remaining=0,
                algorithm=getattr(self.backend, "_algorithm", "sliding_window"),
                backend=type(self.backend).__name__,
                duration_ms=check_duration * 1000,
            )
            if not decision.allow and block:
                message = get_rate_limit_error_message(include_details=True)
                response = _global_limit_response(
                    request
                ) or HttpResponseTooManyRequests(message)
                add_rate_limit_headers(
                    response, limit, 0, int(time.time() + period), period
                )
                return response

        # Process the request
        response = await self.get_response(request)

        # Only add rate limit headers if they haven't been set by a decorator
        # or if this middleware has a more restrictive limit
        # Note: Response might be streaming or async iterator in some contexts,
        # but django middleware usually processes the response object.
        if (
            not hasattr(response, "headers")
            or "X-RateLimit-Limit" not in response.headers
        ):
            # Add rate limit headers
            add_rate_limit_headers(
                response,
                limit,
                max(0, limit - current_count),
                int(time.time() + period),
                period,
            )
        else:
            # Headers already exist (likely from a decorator); apply the same
            # "more restrictive wins" merge the sync path does (previously the
            # async path skipped this, leaving too-generous headers).
            middleware_remaining = max(0, limit - current_count)
            existing_limit = _safe_header_int(
                response.headers, "X-RateLimit-Limit", limit
            )
            existing_remaining = _safe_header_int(
                response.headers, "X-RateLimit-Remaining", middleware_remaining
            )
            if limit < existing_limit or middleware_remaining < existing_remaining:
                add_rate_limit_headers(
                    response,
                    limit,
                    middleware_remaining,
                    int(time.time() + period),
                    period,
                )

        return response

    def _load_key_function(self, key_function_path: Optional[str]) -> Callable:
        """Load the key function from settings or use default."""
        if not key_function_path:
            return default_key_function

        return load_function_from_string(key_function_path)

    def process_exception(
        self, request: HttpRequest, exception: Exception
    ) -> Optional[HttpResponse]:
        """Handle RateLimitException raised by views or other middleware."""
        if isinstance(exception, RateLimitException):
            handler = get_exception_handler()
            return handler(request, exception)
        return None


def default_key_function(request: HttpRequest) -> str:
    """Generate default key function that uses the client IP address.

    Args:
        request: The Django request object

    Returns:
        Rate limit key based on client IP
    """
    ip_key = get_ip_key(request)
    # Replace 'ip:' prefix with 'middleware:' to distinguish from decorator usage
    return ip_key.replace("ip:", "middleware:")


def user_key_function(request: HttpRequest) -> str:
    """
    Key function that uses the authenticated user ID.

    Args:
        request: The Django request object

    Returns:
        Rate limit key based on user ID or IP for anonymous users
    """
    # request.user can be missing (no auth middleware) or None (DRF with
    # UNAUTHENTICATED_USER = None); both used to raise AttributeError.
    if getattr(getattr(request, "user", None), "is_authenticated", False):
        return f"middleware:user:{getattr(request.user, 'id', None)}"
    else:
        return default_key_function(request)
