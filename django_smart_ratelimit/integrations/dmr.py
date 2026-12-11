"""
Throttles for django-modern-rest (``dmr``) that count with this library.

``SmartSyncThrottle`` and ``SmartAsyncThrottle`` keep dmr's throttling
interface (cache keys, response headers, the 429 response and its OpenAPI
entry) and use django-smart-ratelimit's backends and algorithms for the
counting. Use them where dmr's ``SyncThrottle`` and ``AsyncThrottle`` go::

    class Orders(Controller[PydanticSerializer]):
        throttling = (SmartSyncThrottle(100, Rate.minute),)

Needs ``pip install "django-smart-ratelimit[dmr]"`` (Python 3.11+, Django
5.0+). Guide: https://django-smart-ratelimit.readthedocs.io/en/latest/dmr/
"""

from __future__ import annotations

import logging
import math
import time
from typing import TYPE_CHECKING, Any, Dict, Iterable, Optional, Tuple, Union

from asgiref.sync import sync_to_async

from django.core.exceptions import ImproperlyConfigured

try:
    from dmr.exceptions import TooManyRequestsError
    from dmr.throttling import AsyncThrottle, SyncThrottle
except ImportError as exc:  # pragma: no cover - exercised without dmr installed
    raise ImportError(
        "django_smart_ratelimit.integrations.dmr needs django-modern-rest "
        "(Python 3.11+, Django 5.0+). Install it with: "
        'pip install "django-smart-ratelimit[dmr]"'
    ) from exc

from django_smart_ratelimit.algorithms import LeakyBucketAlgorithm, TokenBucketAlgorithm
from django_smart_ratelimit.backends import get_backend
from django_smart_ratelimit.backends.base import (
    BaseBackend,
    abackend_hit,
    backend_hit,
)
from django_smart_ratelimit.config import get_settings
from django_smart_ratelimit.pipeline import attach_request_context

if TYPE_CHECKING:  # pragma: no cover
    from contextlib import AbstractAsyncContextManager, AbstractContextManager

    from dmr.controller import Controller
    from dmr.endpoint import Endpoint
    from dmr.metadata import EndpointMetadata
    from dmr.throttling import Rate
    from dmr.throttling.cache_keys import BaseThrottleCacheKey
    from dmr.throttling.headers import BaseResponseHeadersProvider

__all__ = ["SmartAsyncThrottle", "SmartSyncThrottle"]

logger = logging.getLogger(__name__)

_WINDOW_ALGORITHMS = ("sliding_window", "fixed_window")

# Bucket algorithm -> (class, keyword for the request cost, remaining field,
# wait field after a check, wait field in get_info()).
_BUCKETS: Dict[str, Tuple[Any, str, str, str, str]] = {
    "token_bucket": (
        TokenBucketAlgorithm,
        "tokens_requested",
        "tokens_remaining",
        "time_to_refill",
        "time_to_refill",
    ),
    "leaky_bucket": (
        LeakyBucketAlgorithm,
        "request_cost",
        "space_remaining",
        "time_until_space",
        "time_to_empty",
    ),
}
_ALGORITHMS = _WINDOW_ALGORITHMS + tuple(_BUCKETS)

#: ``backend`` argument: a backend name or dotted path for ``get_backend``,
#: a backend instance, or ``None`` for the configured backend.
BackendSpec = Union[str, BaseBackend, None]

_REPLACEABLE = frozenset(
    {
        "max_requests",
        "duration_in_seconds",
        "cache_key",
        "response_headers",
        "algorithm",
        "algorithm_config",
        "backend",
        "cost",
    }
)


class _SmartThrottle:
    """What the sync and async throttles share: arguments, checks, headers.

    The dmr base class (``SyncThrottle`` or ``AsyncThrottle``) comes after this
    one in the MRO, so ``super().__init__`` reaches dmr.
    """

    # Set by dmr's base class.
    max_requests: int
    duration_in_seconds: int
    # Set here.
    algorithm: Optional[str]
    algorithm_config: Optional[Dict[str, Any]]
    backend: BackendSpec
    cost: int
    _bucket: Any

    def __init__(
        self,
        max_requests: int,
        duration_in_seconds: Union[Rate, int],
        *,
        cache_key: Optional[BaseThrottleCacheKey] = None,
        response_headers: Optional[Iterable[BaseResponseHeadersProvider]] = None,
        algorithm: Optional[str] = None,
        algorithm_config: Optional[Dict[str, Any]] = None,
        backend: BackendSpec = None,
        cost: int = 1,
    ) -> None:
        """Create the throttle.

        Args:
            max_requests: Requests allowed per window (the bucket size for the
                bucket algorithms, unless ``algorithm_config`` sets one).
            duration_in_seconds: Window length in seconds, or a dmr ``Rate``.
            cache_key: dmr cache key (who is counted). Defaults to
                ``RemoteAddr()``. When it returns ``None`` the request is not
                checked, as in dmr.
            response_headers: dmr header providers for the 429 response.
                Defaults to ``XRateLimit()`` and ``RetryAfter()``.
            algorithm: ``None`` for the backend's window (``RATELIMIT_ALGORITHM``),
                ``"token_bucket"`` or ``"leaky_bucket"``. ``"sliding_window"`` and
                ``"fixed_window"`` are accepted when they match
                ``RATELIMIT_ALGORITHM``.
            algorithm_config: Options for the bucket algorithms, such as
                ``{"bucket_size": 20}``.
            backend: ``None`` for the configured backend, a backend name or
                dotted path (``"redis"``, ``"database"``, ``"multi"``...), or a
                backend instance.
            cost: How many requests one call counts as.
        """
        super().__init__(  # type: ignore[call-arg]
            max_requests,
            duration_in_seconds,
            cache_key=cache_key,
            response_headers=response_headers,
        )
        if algorithm is not None and algorithm not in _ALGORITHMS:
            raise ValueError(
                f"Unknown algorithm {algorithm!r}; use one of "
                f"{', '.join(_ALGORITHMS)}, or None for RATELIMIT_ALGORITHM."
            )
        if isinstance(cost, bool) or not isinstance(cost, int) or cost < 1:
            raise ValueError(f"cost must be a positive integer, got {cost!r}")
        if self.max_requests < 1 or self.duration_in_seconds < 1:
            raise ValueError(
                "max_requests and duration_in_seconds must be at least 1, got "
                f"{self.max_requests} and {self.duration_in_seconds}"
            )
        self.algorithm = algorithm
        self.algorithm_config = algorithm_config
        self.backend = backend
        self.cost = cost
        # The algorithm objects hold only their configuration, so one is built
        # here and shared by every request.
        bucket = _BUCKETS.get(algorithm or "")
        self._bucket = bucket[0](algorithm_config) if bucket else None

    def validate(
        self, controller_cls: type[Controller[Any]], metadata: EndpointMetadata
    ) -> None:
        """Check the configuration when dmr builds the controller.

        dmr's own check is about its Django cache backend, which these
        throttles do not use, so it is not called.
        """
        # A window algorithm belongs to the backend (RATELIMIT_ALGORITHM), so a
        # throttle cannot pick a different one: refuse it here rather than
        # count with the other window without saying so.
        if self.algorithm in _WINDOW_ALGORITHMS and self.backend is None:
            configured = get_settings().default_algorithm
            if configured != self.algorithm:
                raise ImproperlyConfigured(
                    f"{type(self).__name__}(algorithm={self.algorithm!r}): the "
                    "window algorithm comes from RATELIMIT_ALGORITHM, which is "
                    f"{configured!r}. Leave algorithm=None, or change "
                    "RATELIMIT_ALGORITHM."
                )

    def replace(self, **changes: Any) -> Any:
        """Return a copy with the given arguments changed; ``None`` keeps one."""
        unknown = set(changes) - _REPLACEABLE
        if unknown:
            raise TypeError(
                f"{type(self).__name__}.replace() got unexpected arguments: "
                f"{', '.join(sorted(unknown))}"
            )
        args = {name: getattr(self, name) for name in _REPLACEABLE}
        args.update((k, v) for k, v in changes.items() if v is not None)
        return type(self)(
            args.pop("max_requests"), args.pop("duration_in_seconds"), **args
        )

    #: ``copy.replace(throttle, ...)`` on Python 3.13+.
    __replace__ = replace

    # -- shared steps -------------------------------------------------------

    def _key(self, endpoint: Endpoint, controller: Controller[Any]) -> Optional[str]:
        """The storage key, or ``None`` when this request is not checked."""
        if not get_settings().enabled:
            return None
        full_key = self.full_cache_key(endpoint, controller)  # type: ignore[attr-defined]
        if full_key is None:
            return None
        # dmr's key covers the endpoint, method, identity, limit and window.
        # The algorithm is added so that two throttles differing only in
        # algorithm do not share a counter.
        return f"dmr:{self._algorithm_name()}:{full_key}"

    def _algorithm_name(self) -> str:
        return self.algorithm or get_settings().default_algorithm

    def _get_backend(self) -> BaseBackend:
        if isinstance(self.backend, BaseBackend):
            return self.backend
        return get_backend(self.backend)

    def _bucket_check(self, backend: BaseBackend, key: str) -> Tuple[bool, int, int]:
        """Run the bucket algorithm: ``(allowed, remaining, retry_after)``."""
        _, cost_arg, remaining_field, wait_field, _ = _BUCKETS[str(self.algorithm)]
        allowed, meta = self._bucket.is_allowed(
            backend,
            key,
            self.max_requests,
            self.duration_in_seconds,
            **{cost_arg: self.cost},
        )
        retry_after = 0 if allowed else self._seconds(meta.get(wait_field))
        return allowed, max(0, int(meta.get(remaining_field, 0))), retry_after

    def _window_reset(self, backend: BaseBackend, key: str) -> int:
        """Seconds until the window frees up; only needed for a 429."""
        try:
            reset_at = backend.get_reset_time(key)
        except Exception:  # the decision is made; the header is best effort
            reset_at = None
        if not reset_at:
            return self.duration_in_seconds
        return self._seconds(reset_at - time.time())

    def _usage(self, backend: BaseBackend, key: str) -> Tuple[int, int]:
        """``(remaining, reset)`` without counting a request."""
        if self._bucket is not None:
            _, _, remaining_field, _, wait_field = _BUCKETS[str(self.algorithm)]
            info = self._bucket.get_info(
                backend, key, self.max_requests, self.duration_in_seconds
            )
            remaining = info.get(remaining_field, self.max_requests)
            return max(0, int(remaining)), self._seconds(info.get(wait_field))
        count = backend.get_count(key, self.duration_in_seconds)
        remaining = max(0, self.max_requests - int(count))
        return remaining, self._window_reset(backend, key)

    def _seconds(self, value: Any) -> int:
        """Whole seconds, rounded up and kept within ``0..duration``."""
        try:
            seconds = float(value)
        except (TypeError, ValueError):
            return self.duration_in_seconds
        if not math.isfinite(seconds):
            return self.duration_in_seconds
        return max(0, min(self.duration_in_seconds, math.ceil(seconds)))

    def _finish(
        self,
        endpoint: Endpoint,
        controller: Controller[Any],
        backend: BaseBackend,
        key: str,
        allowed: bool,
        remaining: int,
        retry_after: int,
        started: float,
    ) -> None:
        """Record the decision for metrics, then raise the 429 if denied."""
        request = getattr(controller, "request", None)
        if request is not None:
            # Lets PrometheusMetricsMiddleware count dmr traffic, as for DRF.
            attach_request_context(
                request,
                key=key,
                allowed=allowed,
                backend_name=type(backend).__name__,
                limit=self.max_requests,
                remaining=remaining,
                algorithm=self._algorithm_name(),
                check_duration=time.perf_counter() - started,
            )
        if not allowed:
            raise self._too_many(endpoint, controller, remaining, retry_after)

    def _backend_failed(
        self,
        backend: Optional[BaseBackend],
        endpoint: Endpoint,
        controller: Controller[Any],
        error: Exception,
    ) -> None:
        """Allow (fail open) or deny (fail closed) when the backend errors."""
        fail_open = getattr(backend, "fail_open", None)
        if fail_open is None:
            fail_open = get_settings().fail_open
        if fail_open:
            logger.warning("Rate limit backend error, allowing request: %s", error)
            return
        logger.error("Rate limit backend error, denying request: %s", error)
        raise self._too_many(
            endpoint, controller, 0, self.duration_in_seconds
        ) from error

    def _too_many(
        self,
        endpoint: Endpoint,
        controller: Controller[Any],
        remaining: int,
        retry_after: int,
    ) -> TooManyRequestsError:
        # report_all: a 429 lists every throttle of the endpoint, as dmr's own do.
        headers = self.collect_response_headers(  # type: ignore[attr-defined]
            endpoint,
            controller,
            remaining=remaining,
            reset=retry_after,
            report_all=True,
        )
        return TooManyRequestsError(headers=headers)


class SmartSyncThrottle(_SmartThrottle, SyncThrottle):
    """dmr ``SyncThrottle`` that counts with django-smart-ratelimit.

    For sync endpoints. See :class:`_SmartThrottle` for the arguments.
    """

    def __call__(
        self,
        endpoint: Endpoint,
        controller: Controller[Any],
        lock: AbstractContextManager[Any],
    ) -> None:
        """Count this request; raise ``TooManyRequestsError`` over the limit.

        dmr's in-process ``lock`` is not taken: the backends count atomically
        themselves, as dmr's own Redis backend does.
        """
        key = self._key(endpoint, controller)
        if key is None:
            return
        started = time.perf_counter()
        backend: Optional[BaseBackend] = None
        try:
            backend = self._get_backend()
            if self._bucket is not None:
                allowed, remaining, retry_after = self._bucket_check(backend, key)
            else:
                hit = backend_hit(
                    backend, key, self.duration_in_seconds, self.max_requests, self.cost
                )
                allowed, remaining = hit.allowed, hit.remaining
                retry_after = 0 if allowed else self._window_reset(backend, key)
        except ImproperlyConfigured:
            raise
        except Exception as error:
            self._backend_failed(backend, endpoint, controller, error)
            return
        self._finish(
            endpoint, controller, backend, key, allowed, remaining, retry_after, started
        )

    def report_usage(
        self, endpoint: Endpoint, controller: Controller[Any]
    ) -> Dict[str, str]:
        """Usage headers for this throttle, without counting a request."""
        key = self._key(endpoint, controller)
        if key is None:
            return {}
        try:
            remaining, reset = self._usage(self._get_backend(), key)
        except ImproperlyConfigured:
            raise
        except Exception as error:
            logger.warning("Could not read rate limit usage: %s", error)
            return {}
        return self.collect_response_headers(
            endpoint, controller, remaining=remaining, reset=reset, report_all=False
        )


class SmartAsyncThrottle(_SmartThrottle, AsyncThrottle):
    """dmr ``AsyncThrottle`` that counts with django-smart-ratelimit.

    For async endpoints. See :class:`_SmartThrottle` for the arguments. Window
    counting uses the backend's ``ahit``; the bucket algorithms and the reset
    lookup run in a worker thread, as for ``@rate_limit`` on async views.
    """

    async def __call__(
        self,
        endpoint: Endpoint,
        controller: Controller[Any],
        lock: AbstractAsyncContextManager[Any],
    ) -> None:
        """Count this request; raise ``TooManyRequestsError`` over the limit."""
        key = self._key(endpoint, controller)
        if key is None:
            return
        started = time.perf_counter()
        backend: Optional[BaseBackend] = None
        try:
            backend = self._get_backend()
            if self._bucket is not None:
                allowed, remaining, retry_after = await sync_to_async(
                    self._bucket_check
                )(backend, key)
            else:
                hit = await abackend_hit(
                    backend, key, self.duration_in_seconds, self.max_requests, self.cost
                )
                allowed, remaining = hit.allowed, hit.remaining
                retry_after = (
                    0
                    if allowed
                    else await sync_to_async(self._window_reset)(backend, key)
                )
        except ImproperlyConfigured:
            raise
        except Exception as error:
            self._backend_failed(backend, endpoint, controller, error)
            return
        self._finish(
            endpoint, controller, backend, key, allowed, remaining, retry_after, started
        )

    async def report_usage(
        self, endpoint: Endpoint, controller: Controller[Any]
    ) -> Dict[str, str]:
        """Usage headers for this throttle, without counting a request."""
        key = self._key(endpoint, controller)
        if key is None:
            return {}
        try:
            remaining, reset = await sync_to_async(self._usage)(
                self._get_backend(), key
            )
        except ImproperlyConfigured:
            raise
        except Exception as error:
            logger.warning("Could not read rate limit usage: %s", error)
            return {}
        return self.collect_response_headers(
            endpoint, controller, remaining=remaining, reset=reset, report_all=False
        )
