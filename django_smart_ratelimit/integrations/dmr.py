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

import hashlib
import logging
import math
import time
from contextlib import nullcontext
from typing import (
    TYPE_CHECKING,
    Any,
    Dict,
    Iterable,
    List,
    Optional,
    Tuple,
    Type,
    Union,
)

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

from django_smart_ratelimit.algorithms import (
    GCRAAlgorithm,
    LeakyBucketAlgorithm,
    TokenBucketAlgorithm,
)
from django_smart_ratelimit.backends import (
    _backend_name,
    _get_cached_backend,
    get_backend,
)
from django_smart_ratelimit.backends.base import BaseBackend, backend_hit
from django_smart_ratelimit.backends.factory import BackendFactory
from django_smart_ratelimit.backends.multi import MultiBackend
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

# Bucket algorithm -> (class, the backend method that runs it natively, keyword
# for the request cost, remaining field, wait field after a check, wait field
# in get_info()).
_BUCKETS: Dict[str, Tuple[Any, str, str, str, str, str]] = {
    "token_bucket": (
        TokenBucketAlgorithm,
        "token_bucket_check",
        "tokens_requested",
        "tokens_remaining",
        "time_to_refill",
        "time_to_refill",
    ),
    # Redis runs it as one timestamp, the others on their token bucket.
    "gcra": (
        GCRAAlgorithm,
        "token_bucket_check",
        "tokens_requested",
        "tokens_remaining",
        "time_to_refill",
        "time_to_refill",
    ),
    "leaky_bucket": (
        LeakyBucketAlgorithm,
        "leaky_bucket_check",
        "request_cost",
        "space_remaining",
        "time_until_space",
        "time_to_empty",
    ),
}

# algorithm_config keys that size a bucket from the limit; replace() drops them
# when the limit or window changes (see _SmartThrottle.replace).
_SIZE_KEYS = frozenset(
    {
        "bucket_size",
        "burst",
        "refill_rate",
        "initial_tokens",
        "bucket_capacity",
        "leak_rate",
        "initial_level",
    }
)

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


def _has_native_bucket(backend_cls: Type[BaseBackend], algorithm: str) -> bool:
    """Whether a backend class runs a bucket algorithm itself, atomically."""
    native = _BUCKETS[algorithm][1]
    return getattr(backend_cls, native, None) is not getattr(BaseBackend, native, None)


def _runs_bucket(
    backend_cls: Type[BaseBackend], algorithm: str, backend: BackendSpec = None
) -> bool:
    """Whether a backend class can run a bucket algorithm.

    ``backend`` is the throttle's ``backend`` argument: for a multi backend,
    the bucket runs on its first child that has it natively, so at least one
    of its children must.
    """
    if issubclass(backend_cls, MultiBackend) and _has_native_bucket(
        backend_cls, algorithm
    ):
        return any(
            _has_native_bucket(child, algorithm) for child in _multi_children(backend)
        )
    # Without a native method the algorithm keeps its state with get()/set().
    return _has_native_bucket(backend_cls, algorithm) or (
        backend_cls.get is not BaseBackend.get
        and backend_cls.set is not BaseBackend.set
    )


def _multi_children(backend: BackendSpec) -> List[Type[BaseBackend]]:
    """The classes of a multi backend's children, without building any.

    For an instance, its own; otherwise those ``get_backend`` would build:
    ``RATELIMIT_MULTI_BACKENDS``, or the ``backends`` of
    ``RATELIMIT_BACKEND_CONFIG`` for a multi backend named in
    ``RATELIMIT_BACKEND``.
    """
    if isinstance(backend, MultiBackend):
        return [type(child) for _, child in backend.backends]
    settings = get_settings()
    configs = settings.multi_backends
    name = _backend_name(backend if isinstance(backend, str) else None)
    if name != "multi" and name == settings.backend_class:
        configs = settings.backend_config.get("backends", configs)
    classes = []
    for config in configs or []:
        try:
            classes.append(
                BackendFactory.get_backend_class(
                    config.get("type") or config.get("backend")
                )
            )
        except (ImportError, AttributeError, ValueError, TypeError):
            continue  # the multi backend skips a child it cannot build, too
    return classes


def _has_native_ahit(backend: BaseBackend) -> bool:
    """Whether ``ahit`` is really async (else it runs ``hit`` in a thread)."""
    cls = type(backend)
    return cls.ahit is not BaseBackend.ahit or (
        cls.hit is BaseBackend.hit and cls.aincr is not BaseBackend.aincr
    )


class _SmartThrottle:
    """What the sync and async throttles share: arguments, checks, headers.

    The dmr base class (``SyncThrottle`` or ``AsyncThrottle``) comes after this
    one in the MRO, so ``super().__init__`` reaches dmr.
    """

    # Set by dmr's base class.
    max_requests: int
    duration_in_seconds: int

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
            max_requests: Requests allowed per window. For the bucket
                algorithms it is the default bucket size, refilled (or
                drained) once per window.
            duration_in_seconds: Window length in seconds, or a dmr ``Rate``.
            cache_key: dmr cache key (who is counted). Defaults to
                ``RemoteAddr()``. When it returns ``None`` the request is not
                checked, as in dmr.
            response_headers: dmr header providers for the 429 response.
                Defaults to ``XRateLimit()`` and ``RetryAfter()``.
            algorithm: ``None`` to count with the backend's window
                (``RATELIMIT_ALGORITHM``), ``"token_bucket"`` or
                ``"leaky_bucket"``.
            algorithm_config: Options for the bucket algorithm, e.g.
                ``{"bucket_size": 20}`` (token bucket) or
                ``{"bucket_capacity": 20}`` (leaky bucket).
            backend: ``None`` for the configured backend, a backend name or
                dotted path (``"redis"``, ``"database"``...), or a backend
                instance.
            cost: How many requests one call counts as.
        """
        super().__init__(  # type: ignore[call-arg]
            max_requests,
            duration_in_seconds,
            cache_key=cache_key,
            response_headers=response_headers,
        )
        if algorithm is not None and algorithm not in _BUCKETS:
            raise ValueError(
                f"Unknown algorithm {algorithm!r}: use None for the backend's "
                f"window (RATELIMIT_ALGORITHM), or one of {', '.join(_BUCKETS)}."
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
        self._bucket: Any = bucket[0](algorithm_config) if bucket else None
        # dmr's key covers the endpoint, method, identity, limit and window.
        # This prefix covers the rest of what makes two throttles different,
        # so that they never share a counter.
        options = repr((algorithm, cost, sorted((algorithm_config or {}).items())))
        digest = hashlib.sha256(options.encode()).hexdigest()[:12]
        self._key_prefix = f"dmr:{algorithm or 'window'}:{digest}:"

    def validate(
        self, controller_cls: type[Controller[Any]], metadata: EndpointMetadata
    ) -> None:
        """Check the backend when dmr builds the controller, without connecting.

        dmr's own check is about its Django cache backend, which these
        throttles do not use, so it is not called.
        """
        if isinstance(self.backend, BaseBackend):
            backend_cls: Type[BaseBackend] = type(self.backend)
        else:
            name = _backend_name(self.backend)
            try:
                backend_cls = BackendFactory.get_backend_class(name)
            except (ImportError, AttributeError, ValueError) as error:
                raise ImproperlyConfigured(
                    f"{type(self).__name__}: unknown backend {name!r}: {error}"
                ) from error
        if self.algorithm is not None and not _runs_bucket(
            backend_cls, self.algorithm, self.backend
        ):
            children = (
                " (none of its backends can)"
                if issubclass(backend_cls, MultiBackend)
                else ""
            )
            raise ImproperlyConfigured(
                f"{type(self).__name__}(algorithm={self.algorithm!r}): the "
                f"{backend_cls.__name__} backend cannot run it{children}. Use a "
                "backend that does (see the django-modern-rest page of the "
                "docs), or algorithm=None."
            )

    def replace(self, **changes: Any) -> Any:
        """Return a copy with the given arguments changed; ``None`` keeps one.

        When ``max_requests`` or ``duration_in_seconds`` changes and
        ``algorithm_config`` is not given, the bucket sizes and rates in
        ``algorithm_config`` are dropped, so the bucket follows the new limit.
        dmr's test helpers rely on this to shrink a throttle.
        """
        unknown = set(changes) - _REPLACEABLE
        if unknown:
            raise TypeError(
                f"{type(self).__name__}.replace() got unexpected arguments: "
                f"{', '.join(sorted(unknown))}"
            )
        args = {name: getattr(self, name) for name in _REPLACEABLE}
        changes = {k: v for k, v in changes.items() if v is not None}
        resized = {"max_requests", "duration_in_seconds"} & set(changes)
        if resized and "algorithm_config" not in changes and self.algorithm_config:
            args["algorithm_config"] = {
                k: v for k, v in self.algorithm_config.items() if k not in _SIZE_KEYS
            }
        args.update(changes)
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
        return None if full_key is None else self._key_prefix + full_key

    def _get_backend(self) -> BaseBackend:
        if isinstance(self.backend, BaseBackend):
            return self.backend
        return get_backend(self.backend)

    def _window_check(self, backend: BaseBackend, key: str) -> Tuple[bool, int, int]:
        """Count with the backend's window: ``(allowed, remaining, retry_after)``."""
        hit = backend_hit(
            backend, key, self.duration_in_seconds, self.max_requests, self.cost
        )
        retry_after = 0 if hit.allowed else self._window_reset(backend, key)
        return hit.allowed, hit.remaining, retry_after

    def _window_reset(self, backend: BaseBackend, key: str) -> int:
        """Seconds until the window frees up; only needed for a 429."""
        try:
            reset_at = backend.get_reset_time(key)
        except Exception:  # the decision is made; the header is best effort
            reset_at = None
        if not reset_at:
            return self.duration_in_seconds
        return self._seconds(reset_at - time.time(), cap=self.duration_in_seconds)

    def _bucket_guard(self, backend: BaseBackend, lock: Any) -> Any:
        """Return dmr's per-endpoint lock when the bucket is not atomic.

        Without a native method the algorithm reads the bucket with get() and
        writes it back with set(); the lock keeps two requests of one process
        from interleaving there, as it does for dmr's Django cache backend.
        """
        if _has_native_bucket(type(backend), str(self.algorithm)):
            return nullcontext()
        return lock

    def _bucket_check(self, backend: BaseBackend, key: str) -> Tuple[bool, int, int]:
        """Run the bucket algorithm: ``(allowed, remaining, retry_after)``."""
        _, _, cost_arg, remaining_field, wait_field, _ = _BUCKETS[str(self.algorithm)]
        try:
            allowed, meta = self._bucket.is_allowed(
                backend,
                key,
                self.max_requests,
                self.duration_in_seconds,
                **{cost_arg: self.cost},
            )
        except NotImplementedError:
            # The backend could not run it after all, such as a MongoDB server
            # before 4.2 (it logs why): count in windows, as @rate_limit does,
            # rather than failing open or closed on every request.
            return self._window_check(backend, key)
        retry_after = 0 if allowed else self._seconds(meta.get(wait_field))
        return allowed, self._remaining(meta.get(remaining_field, 0)), retry_after

    def _usage(self, backend: BaseBackend, key: str) -> Tuple[int, int]:
        """``(remaining, reset)`` without counting a request."""
        if self._bucket is not None:
            _, _, _, remaining_field, _, wait_field = _BUCKETS[str(self.algorithm)]
            try:
                info = self._bucket.get_info(
                    backend, key, self.max_requests, self.duration_in_seconds
                )
            except NotImplementedError:
                pass  # counting in windows for now: report the window
            else:
                remaining = info.get(remaining_field, self.max_requests)
                return self._remaining(remaining), self._seconds(info.get(wait_field))
        count = backend.get_count(key, self.duration_in_seconds)
        return self._remaining(self.max_requests - int(count)), self._window_reset(
            backend, key
        )

    def _remaining(self, value: Any) -> int:
        # A bucket larger than max_requests would otherwise report more
        # remaining than the X-RateLimit-Limit header next to it.
        return max(0, min(self.max_requests, int(value)))

    def _seconds(self, value: Any, cap: Optional[int] = None) -> int:
        """Whole seconds, rounded up, at least 0 and at most ``cap``."""
        try:
            seconds = float(value)
        except (TypeError, ValueError):
            return self.duration_in_seconds
        if not math.isfinite(seconds):
            return self.duration_in_seconds
        seconds = max(0, math.ceil(seconds))
        return seconds if cap is None else min(cap, seconds)

    def _finish(
        self,
        endpoint: Endpoint,
        controller: Controller[Any],
        backend: BaseBackend,
        key: str,
        decision: Tuple[bool, int, int],
        started: float,
    ) -> None:
        """Record the decision for metrics, then raise the 429 if denied."""
        allowed, remaining, retry_after = decision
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
                algorithm=self.algorithm
                or getattr(backend, "_algorithm", None)
                or getattr(backend, "algorithm", None)
                or get_settings().default_algorithm,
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

        dmr's in-process ``lock`` is taken only for a bucket the backend does
        not run atomically itself (see ``_bucket_guard``).
        """
        key = self._key(endpoint, controller)
        if key is None:
            return
        started = time.perf_counter()
        backend: Optional[BaseBackend] = None
        try:
            backend = self._get_backend()
            if self._bucket is None:
                decision = self._window_check(backend, key)
            else:
                with self._bucket_guard(backend, lock):
                    decision = self._bucket_check(backend, key)
        except Exception as error:
            self._backend_failed(backend, endpoint, controller, error)
            return
        self._finish(endpoint, controller, backend, key, decision, started)

    def report_usage(
        self, endpoint: Endpoint, controller: Controller[Any]
    ) -> Dict[str, str]:
        """Usage headers for this throttle, without counting a request."""
        key = self._key(endpoint, controller)
        if key is None:
            return {}
        try:
            remaining, reset = self._usage(self._get_backend(), key)
        except Exception as error:
            logger.warning("Could not read rate limit usage: %s", error)
            return {}
        return self.collect_response_headers(
            endpoint, controller, remaining=remaining, reset=reset, report_all=False
        )


class SmartAsyncThrottle(_SmartThrottle, AsyncThrottle):
    """dmr ``AsyncThrottle`` that counts with django-smart-ratelimit.

    For async endpoints. See :class:`_SmartThrottle` for the arguments. Nothing
    that can block runs on the event loop: a backend with a native ``ahit``
    (async Redis) is awaited, anything else runs in one worker thread per
    request, as for ``@rate_limit`` on async views.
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
            backend = await self._aget_backend()
            if self._bucket is not None:
                async with self._bucket_guard(backend, lock):
                    decision = await sync_to_async(self._bucket_check)(backend, key)
            elif _has_native_ahit(backend):
                hit = await backend.ahit(
                    key, self.duration_in_seconds, self.max_requests, self.cost
                )
                retry_after = (
                    0
                    if hit.allowed
                    else await sync_to_async(self._window_reset)(backend, key)
                )
                decision = (hit.allowed, hit.remaining, retry_after)
            else:
                decision = await sync_to_async(self._window_check)(backend, key)
        except Exception as error:
            self._backend_failed(backend, endpoint, controller, error)
            return
        self._finish(endpoint, controller, backend, key, decision, started)

    async def report_usage(
        self, endpoint: Endpoint, controller: Controller[Any]
    ) -> Dict[str, str]:
        """Usage headers for this throttle, without counting a request."""
        key = self._key(endpoint, controller)
        if key is None:
            return {}
        try:
            backend = await self._aget_backend()
            remaining, reset = await sync_to_async(self._usage)(backend, key)
        except Exception as error:
            logger.warning("Could not read rate limit usage: %s", error)
            return {}
        return self.collect_response_headers(
            endpoint, controller, remaining=remaining, reset=reset, report_all=False
        )

    async def _aget_backend(self) -> BaseBackend:
        """The backend, built in a thread the first time (building can connect)."""
        if isinstance(self.backend, BaseBackend):
            return self.backend
        backend = _get_cached_backend(self.backend)
        if backend is None:
            backend = await sync_to_async(get_backend)(self.backend)
        return backend
