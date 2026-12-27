"""
Base backend class for rate limiting storage.

This module defines the interface that all rate limiting backends
must implement.
"""

import inspect
import logging
from abc import ABC, abstractmethod
from dataclasses import dataclass
from typing import Any, Dict, List, Optional, Set, Tuple

from asgiref.sync import sync_to_async

from .._deprecation import deprecated
from ..exceptions import BackendError, CircuitBreakerOpen
from ..messages import LOG_BACKEND_OPERATION_FAILED


@dataclass(frozen=True)
class HitResult:
    """Outcome of :meth:`BaseBackend.hit`."""

    #: Whether the request fits under the limit (and was recorded).
    allowed: bool
    #: Requests in the window including this one: when denied, the admitted
    #: count plus this request's cost (so ``count > limit``).
    count: int
    #: ``max(0, limit - count)``.
    remaining: int


# Backend classes already told that they lack hit() (logged once per class).
_LEGACY_HIT_NOTIFIED: Set[type] = set()
# Backend classes already told that they lack refund().
_NO_REFUND_NOTIFIED: Set[type] = set()
_package_logger = logging.getLogger("django_smart_ratelimit")


def _notify_legacy_hit(cls: type) -> None:
    if cls in _LEGACY_HIT_NOTIFIED:
        return
    _LEGACY_HIT_NOTIFIED.add(cls)
    _package_logger.warning(
        "%s.%s does not implement hit(), so django-smart-ratelimit records "
        "rejected requests too, and on a sliding window a client that keeps "
        "retrying stays blocked. Implement hit(key, period, limit, cost) to "
        "record a request only when it fits under the limit; see "
        "https://github.com/YasserShkeir/django-smart-ratelimit/issues/99",
        cls.__module__,
        cls.__qualname__,
    )


def _incr_accepts_cost(backend: Any) -> bool:
    """Whether ``backend.incr`` takes a third (cost) argument."""
    try:
        params = inspect.signature(backend.incr).parameters.values()
    except (TypeError, ValueError):
        return False
    positional = [
        p for p in params if p.kind in (p.POSITIONAL_ONLY, p.POSITIONAL_OR_KEYWORD)
    ]
    return len(positional) >= 3 or any(p.kind == p.VAR_POSITIONAL for p in params)


def _legacy_hit(
    backend: Any, key: str, period: int, limit: int, cost: int
) -> HitResult:
    """``hit`` for a backend that only has ``incr``: counts every request."""
    _notify_legacy_hit(type(backend))
    if cost > 1 and _incr_accepts_cost(backend):
        count = backend.incr(key, period, cost)
    else:
        count = 0
        for _ in range(max(1, cost)):
            count = backend.incr(key, period)
    return HitResult(count <= limit, count, max(0, limit - count))


async def _alegacy_hit(
    backend: Any, key: str, period: int, limit: int, cost: int
) -> HitResult:
    _notify_legacy_hit(type(backend))
    if cost > 1 and _incr_accepts_cost(backend):
        count = await backend.aincr(key, period, cost)
    else:
        count = 0
        for _ in range(max(1, cost)):
            count = await backend.aincr(key, period)
    return HitResult(count <= limit, count, max(0, limit - count))


def backend_hit(
    backend: Any, key: str, period: int, limit: int, cost: int = 1
) -> HitResult:
    """Record a request on any backend: ``hit()`` when it has one, else ``incr``."""
    if isinstance(backend, BaseBackend):
        return backend.hit(key, period, limit, cost)
    return _legacy_hit(backend, key, period, limit, cost)


async def abackend_hit(
    backend: Any, key: str, period: int, limit: int, cost: int = 1
) -> HitResult:
    """Async :func:`backend_hit`."""
    if isinstance(backend, BaseBackend):
        return await backend.ahit(key, period, limit, cost)
    if hasattr(backend, "aincr"):
        return await _alegacy_hit(backend, key, period, limit, cost)
    return await sync_to_async(_legacy_hit)(backend, key, period, limit, cost)


_CB_HINT = "Call the operation directly; the Redis backends consult the circuit breaker themselves."
_HEALTH_HINT = "Use the backend's health_check() and get_circuit_breaker_status()."


logger = logging.getLogger(__name__)

try:
    from ..circuit_breaker import (
        CircuitBreaker,
        CircuitBreakerConfig,
        CircuitBreakerError,
        circuit_breaker_registry,
        get_circuit_breaker_config_from_settings,
    )

    CIRCUIT_BREAKER_AVAILABLE = True
except ImportError:
    CIRCUIT_BREAKER_AVAILABLE = False


class ErrorHandlingMixin:
    """Mixin for standardized error handling in backends."""

    def __init__(self, fail_open: bool = False, **kwargs: Any) -> None:
        """Initialize the error handling mixin."""
        self.fail_open = fail_open
        super().__init__()

    def _handle_backend_error(
        self,
        operation: str,
        key: str,
        exception: Exception,
        default_allowed: Optional[bool] = None,
    ) -> Tuple[bool, Dict[str, Any]]:
        """
        Handle backend errors consistently.

        Args:
            operation: Name of the operation that failed
            key: The rate limit key
            exception: The caught exception
            default_allowed: Override fail_open for this call

        Returns:
            Tuple of (allowed, metadata) based on fail_open setting
        """
        allowed = default_allowed if default_allowed is not None else self.fail_open

        logger.error(
            LOG_BACKEND_OPERATION_FAILED.format(
                backend=self.__class__.__name__,
                operation=operation,
                error=exception,
            ),
            exc_info=True,
            extra={
                "backend": self.__class__.__name__,
                "operation": operation,
                "key": key,
                "fail_open": allowed,
            },
        )

        if allowed:
            return True, {"error": str(exception), "fail_open": True}

        raise BackendError(str(exception), original_exception=exception) from exception


class BaseBackend(ErrorHandlingMixin, ABC):
    """
    Abstract base class for rate limiting backends.

    All backends must implement the incr and reset methods to provide
    atomic operations for rate limiting counters.
    """

    def __init__(
        self,
        enable_circuit_breaker: bool = True,
        circuit_breaker_config: Optional[Dict[str, Any]] = None,
        fail_open: bool = False,
        **kwargs: Any,
    ):
        """
        Initialize backend with optional circuit breaker.

        Args:
            enable_circuit_breaker: Whether to enable circuit breaker protection
            circuit_breaker_config: Custom circuit breaker configuration
            fail_open: Whether to fail open on backend errors
        """
        super().__init__(fail_open=fail_open, **kwargs)
        self._circuit_breaker: Optional[CircuitBreaker] = None

        if enable_circuit_breaker and CIRCUIT_BREAKER_AVAILABLE:
            self._setup_circuit_breaker(circuit_breaker_config)

    def _setup_circuit_breaker(
        self, custom_config: Optional[Dict[str, Any]] = None
    ) -> None:
        """Set up circuit breaker for this backend."""
        # Get default configuration from settings
        config_dict = get_circuit_breaker_config_from_settings()

        # Override with custom configuration if provided
        if custom_config:
            config_dict.update(custom_config)

        # Set backend-specific name with instance ID for uniqueness
        backend_name = (
            f"{self.__class__.__module__}.{self.__class__.__name__}_{id(self)}"
        )
        config_dict["name"] = backend_name

        # Create circuit breaker configuration
        config = CircuitBreakerConfig(**config_dict)

        # Get or create circuit breaker from registry
        self._circuit_breaker = circuit_breaker_registry.get_or_create(
            backend_name, config
        )

    def _call_with_circuit_breaker(self, func: Any, *args: Any, **kwargs: Any) -> Any:
        """
        Call function with circuit breaker protection.

        Args:
            func: Function to call
            *args: Positional arguments
            **kwargs: Keyword arguments

        Returns:
            Function result

        Raises:
            CircuitBreakerOpen: When circuit breaker is open
            Any exception raised by the function
        """
        if self._circuit_breaker:
            try:
                return self._circuit_breaker.call(func, *args, **kwargs)
            except CircuitBreakerError as e:
                raise CircuitBreakerOpen(str(e)) from e
        else:
            return func(*args, **kwargs)

    def get_circuit_breaker_status(self) -> Optional[Dict[str, Any]]:
        """Get circuit breaker status for this backend."""
        if self._circuit_breaker:
            return self._circuit_breaker.get_status()
        return None

    def reset_circuit_breaker(self) -> None:
        """Manually reset circuit breaker for this backend."""
        if self._circuit_breaker:
            self._circuit_breaker.reset()

    @abstractmethod
    def incr(self, _key: str, _period: int) -> int:
        """
        Increment the counter for the given key within the time period.

        This method should atomically:
        1. Increment the counter for the key
        2. Set expiration if this is the first increment
        3. Return the current count

        Args:
            key: The rate limit key
            period: Time period in seconds

        Returns:
            Current count after increment
        """

    def increment(self, key: str, window_seconds: int, limit: int) -> Tuple[int, int]:
        """
        Increment rate limit counter and return remaining tokens.

        Default implementation using incr(). Subclasses can override
        for more efficient or atomic implementations.

        Args:
            key: Rate limit key
            window_seconds: Window size in seconds
            limit: Rate limit

        Returns:
            Tuple of (current_count, remaining_count)
        """
        current_count = self.incr(key, window_seconds)
        remaining = max(0, limit - current_count)
        return current_count, remaining

    def hit(self, key: str, period: int, limit: int, cost: int = 1) -> HitResult:
        """Record a request of ``cost`` units only if it fits under ``limit``.

        The rate-limit check: the decorator, middleware and DRF throttles call
        it. Unlike :meth:`incr`, a rejected request is not recorded, so a
        client that keeps retrying while blocked is let back in when the
        window clears (issue #99).

        The built-in backends implement it atomically. This default, for
        backends that implement only :meth:`incr`, keeps their old behaviour:
        it records every request, and logs once per class that ``hit()``
        should be implemented.
        """
        return _legacy_hit(self, key, period, limit, cost)

    async def ahit(self, key: str, period: int, limit: int, cost: int = 1) -> HitResult:
        """Async :meth:`hit`."""
        cls = type(self)
        if cls.hit is BaseBackend.hit and cls.aincr is not BaseBackend.aincr:
            # A backend with only a native aincr(): keep using it.
            return await _alegacy_hit(self, key, period, limit, cost)
        return await sync_to_async(self.hit)(key, period, limit, cost)

    def refund(
        self,
        key: str,
        period: int,
        cost: int = 1,
        charged_at: Optional[float] = None,
    ) -> bool:
        """Give back ``cost`` units that :meth:`hit` recorded in a window.

        Args:
            key: The key given to :meth:`hit`.
            period: The period given to :meth:`hit`.
            cost: Units to give back.
            charged_at: When they were recorded (default: now). A charge whose
                window has ended needs no refund and gets none.

        Returns:
            Whether anything was given back. This default, for backends that do
            not implement it, gives nothing back and logs so once per class.
        """
        cls = type(self)
        if cls not in _NO_REFUND_NOTIFIED:
            _NO_REFUND_NOTIFIED.add(cls)
            _package_logger.warning(
                "%s.%s does not implement refund(): requests stay charged.",
                cls.__module__,
                cls.__qualname__,
            )
        return False

    async def arefund(
        self,
        key: str,
        period: int,
        cost: int = 1,
        charged_at: Optional[float] = None,
    ) -> bool:
        """Async :meth:`refund`."""
        return await sync_to_async(self.refund)(key, period, cost, charged_at)

    def _incr_overridden(self, native: type) -> bool:
        """Whether a subclass of built-in ``native`` overrides incr() only.

        Its native hit() would bypass that incr(), so it uses the incr-based
        default instead.
        """
        cls = type(self)
        return cls.incr is not getattr(native, "incr") and cls.hit is getattr(
            native, "hit"
        )

    @abstractmethod
    def reset(self, _key: str) -> None:
        """
        Reset the counter for the given key.

        Args:
            key: The rate limit key to reset
        """

    @abstractmethod
    def get_count(self, _key: str, _period: int = 60) -> int:
        """
        Get the current count for the given key.

        Args:
            key: The rate limit key
            period: Time period in seconds (default: 60)

        Returns:
            Current count (0 if key doesn't exist)
        """

    @abstractmethod
    def get_reset_time(self, _key: str) -> Optional[int]:
        """
        Get the timestamp when the key will reset.

        Args:
            key: The rate limit key

        Returns:
            Unix timestamp when key expires, or None if key doesn't exist
        """

    # Token Bucket Algorithm Support

    def token_bucket_check(
        self,
        _key: str,
        _bucket_size: int,
        _refill_rate: float,
        _initial_tokens: int,
        _tokens_requested: int,
    ) -> Tuple[bool, Dict[str, Any]]:
        """
        Token bucket rate limit check.

        This method should atomically:
        1. Calculate current tokens based on refill rate and time elapsed
        2. Check if enough tokens are available for the request
        3. Consume tokens if available
        4. Return availability status and metadata

        Args:
            key: The rate limit key
            bucket_size: Maximum number of tokens in the bucket
            refill_rate: Rate at which tokens are added (tokens per second)
            initial_tokens: Initial number of tokens when bucket is created
            tokens_requested: Number of tokens requested for this operation

        Returns:
            Tuple of (is_allowed, metadata_dict) where metadata contains:
            - tokens_remaining: Current tokens after operation
            - tokens_requested: Number of tokens requested
            - bucket_size: Maximum bucket capacity
            - refill_rate: Rate of token refill
            - time_to_refill: Time until bucket is full (if applicable)

        Note:
            Backends should implement this method for atomic token bucket operations.
            If not implemented, the algorithm will fall back to a generic
            implementation.
        """
        raise NotImplementedError(
            "Token bucket operations not implemented for this backend"
        )

    def token_bucket_info(
        self, _key: str, _bucket_size: int, _refill_rate: float
    ) -> Dict[str, Any]:
        """
        Get token bucket information without consuming tokens.

        Args:
            key: The rate limit key
            bucket_size: Maximum number of tokens in the bucket
            refill_rate: Rate at which tokens are added (tokens per second)

        Returns:
            Dictionary with current bucket state:
            - tokens_remaining: Current available tokens
            - bucket_size: Maximum bucket capacity
            - refill_rate: Rate of token refill
            - time_to_refill: Time until bucket is full
            - last_refill: Timestamp of last refill calculation
        """
        raise NotImplementedError("Token bucket info not implemented for this backend")

    def check_rate_limit(
        self,
        key: str,
        limit: int,
        period: int,
    ) -> Tuple[bool, Dict[str, Any]]:
        """
        Check rate limit.

        Args:
            key: Rate limit key
            limit: Allowed requests
            period: Time window in seconds

        Returns:
            Tuple (allowed, Check metadata)
        """
        try:
            result = self.hit(key, period, limit)
            return result.allowed, {
                "count": result.count,
                "remaining": result.remaining,
            }
        except Exception as e:
            return self._handle_backend_error("check_rate_limit", key, e)

    def check_batch(
        self,
        checks: List[Dict[str, Any]],
    ) -> List[Tuple[bool, Dict]]:
        """
        Check multiple rate limits at once.

        Args:
            checks: List of dicts, each containing:
                - key: Rate limit key
                - limit: Rate limit count
                - period: Time period in seconds

        Returns:
            List of (allowed, metadata) tuples, one for each check
        """
        # Default implementation: sequential checks
        results = []
        for check in checks:
            result = self.hit(check["key"], check["period"], check["limit"])
            results.append((result.allowed, {"count": result.count}))
        return results

    # Async methods (default implementations use sync_to_async)

    async def aincr(self, key: str, period: int) -> int:
        """
        Async version of incr.
        """
        return await sync_to_async(self.incr)(key, period)

    async def aget_count(self, key: str, period: int = 60) -> int:
        """
        Async version of get_count.
        """
        return await sync_to_async(self.get_count)(key, period)

    async def aget_reset_time(self, key: str) -> Optional[int]:
        """
        Async version of get_reset_time.
        """
        return await sync_to_async(self.get_reset_time)(key)

    async def areset(self, key: str) -> None:
        """
        Async version of reset.
        """
        await sync_to_async(self.reset)(key)

    async def acheck_batch(
        self,
        checks: List[Dict[str, Any]],
    ) -> List[Tuple[bool, Dict]]:
        """
        Async version of check_batch.
        """
        return await sync_to_async(self.check_batch)(checks)

    async def acheck_rate_limit(
        self,
        key: str,
        limit: int,
        period: int,
    ) -> Tuple[bool, Dict[str, Any]]:
        """
        Check rate limit asynchronously.

        Args:
            key: Rate limit key
            limit: Allowed requests
            period: Time window in seconds

        Returns:
            Tuple (allowed, Check metadata)
        """
        try:
            result = await self.ahit(key, period, limit)
            return result.allowed, {
                "count": result.count,
                "remaining": result.remaining,
            }
        except Exception as e:
            return self._handle_backend_error("acheck_rate_limit", key, e)

    # Generic storage methods for algorithm implementations

    def get(self, _key: str) -> Any:
        """
        Get value for a key.

        Args:
            key: Storage key

        Returns:
            Value associated with key, or None if not found
        """
        raise NotImplementedError("Generic get not implemented for this backend")

    def set(self, _key: str, _value: Any, _expiration: Optional[int] = None) -> bool:
        """
        Set value for a key with optional expiration.

        Args:
            key: Storage key
            value: Value to store
            expiration: Optional expiration time in seconds

        Returns:
            True if successful, False otherwise
        """
        raise NotImplementedError("Generic set not implemented for this backend")

    def delete(self, _key: str) -> bool:
        """
        Delete a key.

        Args:
            key: Storage key to delete

        Returns:
            True if key was deleted, False if key didn't exist
        """
        raise NotImplementedError("Generic delete not implemented for this backend")

    # Circuit breaker enhanced methods
    # These methods provide circuit breaker protection for the abstract methods

    @deprecated(_CB_HINT)
    def incr_with_circuit_breaker(self, key: str, period: int) -> int:
        """
        Increment counter with circuit breaker protection.

        Args:
            key: The rate limit key
            period: Time period in seconds

        Returns:
            Current count after increment

        Raises:
            CircuitBreakerError: When circuit breaker is open
        """
        return self._call_with_circuit_breaker(self.incr, key, period)

    @deprecated(_CB_HINT)
    def reset_with_circuit_breaker(self, key: str) -> None:
        """
        Reset counter with circuit breaker protection.

        Args:
            key: The rate limit key to reset

        Raises:
            CircuitBreakerError: When circuit breaker is open
        """
        return self._call_with_circuit_breaker(self.reset, key)

    @deprecated(_CB_HINT)
    def get_count_with_circuit_breaker(self, key: str) -> int:
        """
        Get count with circuit breaker protection.

        Args:
            key: The rate limit key

        Returns:
            Current count (0 if key doesn't exist)

        Raises:
            CircuitBreakerError: When circuit breaker is open
        """
        return self._call_with_circuit_breaker(self.get_count, key)

    @deprecated(_CB_HINT)
    def get_reset_time_with_circuit_breaker(self, key: str) -> Optional[int]:
        """
        Get reset time with circuit breaker protection.

        Args:
            key: The rate limit key

        Returns:
            Unix timestamp when key expires, or None if key doesn't exist

        Raises:
            CircuitBreakerError: When circuit breaker is open
        """
        return self._call_with_circuit_breaker(self.get_reset_time, key)

    @deprecated(_CB_HINT)
    def token_bucket_check_with_circuit_breaker(
        self,
        key: str,
        bucket_size: int,
        refill_rate: float,
        initial_tokens: int,
        tokens_requested: int,
    ) -> Tuple[bool, Dict[str, Any]]:
        """
        Token bucket check with circuit breaker protection.

        Args:
            key: The rate limit key
            bucket_size: Maximum number of tokens in the bucket
            refill_rate: Rate at which tokens are added (tokens per second)
            initial_tokens: Initial number of tokens when bucket is created
            tokens_requested: Number of tokens requested for this operation

        Returns:
            Tuple of (is_allowed, metadata_dict)

        Raises:
            CircuitBreakerError: When circuit breaker is open
        """
        return self._call_with_circuit_breaker(
            self.token_bucket_check,
            key,
            bucket_size,
            refill_rate,
            initial_tokens,
            tokens_requested,
        )

    @deprecated(_HEALTH_HINT)
    def is_circuit_breaker_enabled(self) -> bool:
        """Check if circuit breaker is enabled for this backend."""
        return self._circuit_breaker is not None

    @deprecated(_HEALTH_HINT)
    def get_backend_health_status(self) -> Dict[str, Any]:
        """
        Get comprehensive health status for this backend.

        Returns:
            Dictionary containing backend and circuit breaker status
        """
        status = {
            "backend_class": f"{self.__class__.__module__}.{self.__class__.__name__}",
            "circuit_breaker_enabled": self._circuit_breaker is not None,
            "circuit_breaker_available": CIRCUIT_BREAKER_AVAILABLE,
        }

        # Add circuit breaker status if available
        cb_status = self.get_circuit_breaker_status()
        if cb_status:
            status["circuit_breaker"] = cb_status

        return status
