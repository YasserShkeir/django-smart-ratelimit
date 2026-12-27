"""Multi-backend support for Django Smart Ratelimit."""

import atexit
import itertools
import logging
import threading
import time
import weakref
from typing import Any, Dict, List, Optional, Set, Tuple

from .._deprecation import deprecated, suppressed
from ..exceptions import BackendError
from ..messages import LOG_BACKEND_INIT_FAILED
from .base import BaseBackend, HitResult
from .factory import BackendFactory

# Track live MultiBackend instances so their daemon health-check threads can be
# stopped at interpreter exit. A leaked daemon thread that logs to stderr during
# interpreter teardown can abort the process (_enter_buffered_busy); this lets a
# single atexit hook quiesce them all (cached or directly constructed).
_LIVE_MULTI_BACKENDS: "weakref.WeakSet" = weakref.WeakSet()


def _shutdown_all_multi_backends() -> None:
    """Stop every live MultiBackend's health thread (atexit best-effort)."""
    for backend in list(_LIVE_MULTI_BACKENDS):
        try:
            backend.shutdown()
        except Exception:  # pragma: no cover - best-effort teardown
            pass  # nosec B110 - never let teardown of one backend block others


atexit.register(_shutdown_all_multi_backends)
from .utils import (
    estimate_backend_memory_usage,
    log_backend_operation,
    validate_backend_config,
    with_retry,
)

logger = logging.getLogger(__name__)

# Calls a child may not implement (Memcached has no token bucket). A child that
# raises NotImplementedError for one is skipped, not failed or marked
# unhealthy; for any other call it is a failure, as before.
_OPTIONAL_METHODS = frozenset({"token_bucket_check", "token_bucket_info"})


@deprecated(
    "MultiBackend runs its own health checks; read MultiBackend.get_backend_status()."
)
class BackendHealthChecker:
    """Health checker for backends."""

    def __init__(self, check_interval: int = 30, timeout: int = 5):
        """
        Initialize health checker.

        Args:
            check_interval: How often to check backend health (seconds)
            timeout: Timeout for health checks (seconds)
        """
        self.check_interval = check_interval
        self.timeout = timeout
        self._last_check: Dict[str, float] = {}
        self._health_status: Dict[str, bool] = {}

    def is_healthy(self, backend_name: str, backend: BaseBackend) -> bool:
        """
        Check if backend is healthy using utilities.

        Args:
            backend_name: Name of the backend
            backend: Backend instance

        Returns:
            True if backend is healthy, False otherwise
        """
        now = time.time()
        last_check = self._last_check.get(backend_name, 0)

        # Check if we need to perform a health check
        if now - last_check < self.check_interval:
            return self._health_status.get(backend_name, True)

        # Perform health check using utility retry mechanism
        @with_retry(max_retries=2, delay=0.5)
        def _check_backend_health() -> bool:
            # Try to perform a lightweight operation
            test_key = f"_health_check_{int(now)}"
            backend.get_count(test_key)
            return True

        try:
            _check_backend_health()
            self._health_status[backend_name] = True

            log_backend_operation(
                "multi_backend_health_check",
                f"Backend {backend_name} is healthy",
                level="debug",
            )
        except Exception as e:
            self._health_status[backend_name] = False

            log_backend_operation(
                "multi_backend_health_check_error",
                f"Backend {backend_name} health check failed: {e}",
                level="warning",
            )

        self._last_check[backend_name] = now
        return self._health_status[backend_name]


class MultiBackend(BaseBackend):
    """
    Multi-backend support with fallback mechanism.

    This backend allows using multiple backends with automatic fallback
    when the primary backend fails.

    Counter-accuracy caveat (important for rate limiting):
        Each configured backend keeps its OWN independent counter -- they are not
        synchronized. As a result, accuracy is only approximate across a failover:

        * Failing over to a healthy secondary gives the client that secondary's
          (typically fresh) counter, so a limit can be briefly under-counted
          (more traffic allowed) right after a primary outage.
        * A primary whose write lands and *then* raises will be retried on the
          secondary, counting that one request twice (a possible false 429).

        For strict accuracy under failover, point all entries at backends that
        share storage (e.g. the same Redis/replica set), or use a single backend.
        A future release may add increment replication / a shared distributed
        counter; until then this approximation is by design, not a bug.
    """

    def __init__(
        self,
        enable_circuit_breaker: bool = True,
        circuit_breaker_config: Optional[Dict[str, Any]] = None,
        fail_open: Optional[bool] = None,
        **kwargs: Any,
    ) -> None:
        """
        Initialize multi-backend with configuration validation.

        Args:
            enable_circuit_breaker: Whether to enable circuit breaker protection
            circuit_breaker_config: Custom circuit breaker configuration
            fail_open: Whether to fail open on all backend failures
                (``None``, the default, reads ``RATELIMIT_FAIL_OPEN``)
            **kwargs: Configuration options including:
                - backends: List of backend configurations
                - fallback_strategy: How to handle fallbacks
                  ("first_healthy", "round_robin")
                - health_check_interval: How often to check backend health
                - health_check_timeout: Timeout for health checks
        """
        # Initialize parent class with circuit breaker. Like the other
        # backends, fall back to RATELIMIT_FAIL_OPEN (it used to be ignored).
        from django_smart_ratelimit.config import get_settings as _get_settings

        super().__init__(
            enable_circuit_breaker=enable_circuit_breaker,
            circuit_breaker_config=circuit_breaker_config,
            fail_open=(_get_settings().fail_open if fail_open is None else fail_open),
            **kwargs,
        )

        # Validate configuration using utility
        validate_backend_config(kwargs, backend_type="multi")

        self.backends: List[Tuple[str, BaseBackend]] = []
        from django_smart_ratelimit.config import get_settings

        settings = get_settings()

        self.fallback_strategy = kwargs.get(
            "fallback_strategy",
            settings.multi_backend_strategy,
        )
        # Internal use of the deprecated class: no warning for MultiBackend users.
        with suppressed():
            self.health_checker = BackendHealthChecker(
                check_interval=kwargs.get(
                    "health_check_interval",
                    settings.health_check_interval,
                ),
                timeout=kwargs.get(
                    "health_check_timeout",
                    settings.health_check_timeout,
                ),
            )

        # Initialize backends from configuration
        backend_configs = kwargs.get(
            "backends",
            settings.multi_backends,
        )

        if not backend_configs:
            raise ValueError(
                "Multi-backend requires at least one backend configuration"
            )

        for backend_config in backend_configs:
            try:
                # Support both 'type' and 'backend' for backward compatibility
                backend_type = backend_config.get("type") or backend_config.get(
                    "backend"
                )
                backend_name = backend_config.get("name", backend_type or "unnamed")
                backend_options = backend_config.get(
                    "options", {}
                ) or backend_config.get("config", {})

                if not backend_type:
                    raise ValueError(
                        f"Backend {backend_name} missing 'type' configuration"
                    )

                backend_instance = BackendFactory.create_backend(
                    backend_type, **backend_options
                )
                # A child that failed open would answer "allowed" during an
                # outage and never let the next one take over: children raise,
                # and this backend applies fail-open once every child failed.
                # Set after construction, which still uses fail-open to decide
                # whether a server that is down at startup is fatal.
                backend_instance.fail_open = False
                self.backends.append((backend_name, backend_instance))

                log_backend_operation(
                    "multi_backend_init",
                    f"Initialized backend {backend_name} ({backend_type})",
                    level="info",
                )

            except Exception as e:
                log_backend_operation(
                    "multi_backend_init_error",
                    LOG_BACKEND_INIT_FAILED.format(backend=backend_config, error=e),
                    level="error",
                )
                # Continue with other backends rather than failing completely
                continue

        if not self.backends:
            raise ValueError("No backends were successfully initialized")

        log_backend_operation(
            "multi_backend_init_complete",
            f"Multi-backend initialized with {len(self.backends)} backends, "
            f"strategy: {self.fallback_strategy}",
            level="info",
        )

        # Thread safety
        self._lock = threading.RLock()
        self._backend_cycle = itertools.cycle(self.backends)
        self._backend_health: Dict[int, bool] = {id(b[1]): True for b in self.backends}
        self._shutdown = threading.Event()
        self._health_thread: Optional[threading.Thread] = None

        # Start health check thread
        self.health_check_interval = kwargs.get(
            "health_check_interval",
            settings.health_check_interval,
        )
        if self.health_check_interval > 0:
            self._start_health_check(self.health_check_interval)

        # Register for atexit cleanup so the daemon health thread is stopped
        # before interpreter teardown.
        _LIVE_MULTI_BACKENDS.add(self)

    def shutdown(self) -> None:
        """Stop the background health-check thread and join it.

        Invoked by ``clear_backend_cache()`` and by the module ``atexit`` hook.
        Without it the daemon health thread runs until interpreter exit and can
        write to stderr during teardown, occasionally aborting the process with
        ``_enter_buffered_busy``. Safe to call more than once.
        """
        self._shutdown.set()
        thread = getattr(self, "_health_thread", None)
        if thread is not None and thread.is_alive():
            thread.join(timeout=2)

    def _start_health_check(self, interval: int = 30) -> None:
        """Start background health check thread."""

        def check_health() -> None:
            while not self._shutdown.is_set():
                for name, backend in self.backends:
                    try:
                        # Simple ping/check
                        backend.get_count("health:check")
                        self._mark_healthy(backend)
                        log_backend_operation(
                            "multi_backend_health_check",
                            f"Backend {name} is healthy",
                            level="debug",
                        )
                    except Exception as e:
                        self._mark_unhealthy(backend)
                        log_backend_operation(
                            "multi_backend_health_check_error",
                            f"Backend {name} health check failed: {e}",
                            level="warning",
                        )

                self._shutdown.wait(interval)

        self._health_thread = threading.Thread(target=check_health, daemon=True)
        self._health_thread.start()

    def _mark_unhealthy(self, backend: BaseBackend) -> None:
        """Mark a backend as unhealthy."""
        with self._lock:
            self._backend_health[id(backend)] = False

    def _mark_healthy(self, backend: BaseBackend) -> None:
        """Mark a backend as healthy."""
        with self._lock:
            self._backend_health[id(backend)] = True

    def _get_healthy_backends(self) -> List[Tuple[str, BaseBackend]]:
        """Get list of healthy backends."""
        with self._lock:
            return [
                (name, b)
                for name, b in self.backends
                if self._backend_health.get(id(b), True)
            ]

    def _get_ordered_backends(self) -> List[Tuple[str, BaseBackend]]:
        """
        Get backends in order based on strategy.

        Returns:
            List of (name, backend) tuples in the order they should be tried
        """
        if self.fallback_strategy == "round_robin":
            primary = None
            with self._lock:
                # Find next healthy backend
                for _ in range(len(self.backends)):
                    candidate = next(self._backend_cycle)
                    _, backend = candidate
                    if self._backend_health.get(id(backend), True):
                        primary = candidate
                        break

            # If no healthy backend found, default to the first one
            # Note: We don't advance cycle if we fall back to index 0,
            # but we already advanced it in the loop.
            if primary is None:
                primary = self.backends[0]

            # Rotate list to start with primary
            try:
                start_index = self.backends.index(primary)
            except ValueError:
                start_index = 0

            return self.backends[start_index:] + self.backends[:start_index]

        # Default: first_healthy (linear order)
        return self.backends

    def _execute_with_fallback(
        self, method_name: str, *args: Any, **kwargs: Any
    ) -> Any:
        """
        Execute method with fallback to healthy backends using utilities.

        Args:
            method_name: Name of the method to execute
            *args: Positional arguments for the method
            **kwargs: Keyword arguments for the method

        Returns:
            Result from the method execution

        Raises:
            Exception: If all backends fail
        """
        start_time = time.time()
        last_exception = None
        attempted_backends = []
        # Children without an optional call (see _OPTIONAL_METHODS).
        unsupported: Set[int] = set()
        optional = method_name in _OPTIONAL_METHODS

        ordered_backends = self._get_ordered_backends()
        for name, backend in ordered_backends:
            # Check thread-safe health status
            is_healthy = self._backend_health.get(id(backend), True)

            # If interval is 0, force synchronous check (for testing)
            if self.health_check_interval == 0:
                try:
                    backend.get_count("health:check")
                    self._mark_healthy(backend)
                    is_healthy = True
                except Exception:
                    self._mark_unhealthy(backend)
                    is_healthy = False

            if not is_healthy:
                continue

            try:
                method = getattr(backend, method_name)
                result = method(*args, **kwargs)

                log_backend_operation(
                    "multi_backend_execute_success",
                    f"Successfully executed {method_name} on backend {name}",
                    duration=time.time() - start_time,
                    level="debug",
                )

                return result
            except Exception as e:
                if optional and isinstance(e, NotImplementedError):
                    unsupported.add(id(backend))
                    continue
                log_backend_operation(
                    "multi_backend_execute_error",
                    f"Backend {name} failed for {method_name}: {e}",
                    level="warning",
                )
                # Also log to the multi-backend's logger for test compatibility
                logger.warning(f"Backend {name} failed for {method_name}: {e}")
                attempted_backends.append(name)
                last_exception = e
                # Mark backend as unhealthy
                self._mark_unhealthy(backend)
                continue

        if not attempted_backends and not unsupported:
            # Every backend was marked unhealthy, so none was tried. One
            # transient error used to make every call fail until the next health
            # check; try them anyway, in order. (Not when a healthy child lacks
            # an optional call: the caller then counts in windows on it.)
            for name, backend in ordered_backends:
                if id(backend) in unsupported:
                    continue
                try:
                    result = getattr(backend, method_name)(*args, **kwargs)
                except Exception as e:
                    if optional and isinstance(e, NotImplementedError):
                        unsupported.add(id(backend))
                        continue
                    attempted_backends.append(name)
                    last_exception = e
                    continue
                self._mark_healthy(backend)
                return result

        # All backends failed
        error_msg = (
            f"All backends failed for {method_name}. Attempted: {attempted_backends}"
        )

        log_backend_operation(
            "multi_backend_execute_all_failed",
            error_msg,
            duration=time.time() - start_time,
            level="error",
        )

        if unsupported:
            # Some child lacks this optional call and every child that has it
            # failed or is unhealthy: say so, as a single backend would, so the
            # caller counts in windows on the children that still work, instead
            # of failing open or closed here.
            raise NotImplementedError(
                f"No working backend supports {method_name}"
            ) from last_exception

        if last_exception:
            # Use the mixin's error handling
            # We use the key from args if available (usually the first arg)
            key = args[0] if args else "unknown"
            allowed, meta = self._handle_backend_error(method_name, key, last_exception)

            if allowed:
                # Return a "success" value appropriate for the method
                if method_name == "incr":
                    return 0  # Same fail-open count as every other backend
                elif method_name == "hit":
                    limit_arg = args[2] if len(args) > 2 else 0
                    return HitResult(True, 0, limit_arg)
                elif method_name == "get_count":
                    return 0  # Assume 0 count
                elif method_name == "get_reset_time":
                    return None
                elif method_name == "token_bucket_check":
                    # Return success tuple for token bucket
                    return True, {"error": str(last_exception), "fail_open": True}
                elif method_name == "token_bucket_info":
                    # Return empty info
                    return {}
                elif method_name == "increment":
                    # increment() returns (current_count, remaining). Allow one
                    # request and compute remaining from the limit arg so callers
                    # that unpack the tuple don't crash on fail-open.
                    limit_arg = args[2] if len(args) > 2 else 0
                    return (1, max(0, limit_arg - 1))
                elif method_name == "cleanup_expired":
                    # Declared to return an int count of cleaned entries.
                    return 0
                return None

            raise last_exception
        # Only reachable with no backends configured; BackendError, unlike the
        # RuntimeError it replaces, goes through the usual error handling.
        raise BackendError(error_msg)

    def incr(self, key: str, period: int) -> int:
        """
        Increment rate limit counter with fallback.

        Args:
            key: Rate limit key
            period: Time period in seconds

        Returns:
            Current count after increment
        """
        return self._execute_with_fallback("incr", key, period)

    def hit(self, key: str, period: int, limit: int, cost: int = 1) -> HitResult:
        """Record ``cost`` only if it fits under ``limit``, with fallback.

        Each child records it through its own hit() (see BaseBackend.hit).
        """
        if self._incr_overridden(MultiBackend):
            return super().hit(key, period, limit, cost)
        result: HitResult = self._execute_with_fallback("hit", key, period, limit, cost)
        return result

    def refund(
        self,
        key: str,
        period: int,
        cost: int = 1,
        charged_at: Optional[float] = None,
    ) -> bool:
        """Give back ``cost`` units on the child in use now.

        After a failover that is not the child that was charged, whose own
        count then expires with its window.
        """
        return bool(
            self._execute_with_fallback("refund", key, period, cost, charged_at)
        )

    def token_bucket_check(
        self,
        key: str,
        bucket_size: int,
        refill_rate: float,
        initial_tokens: int,
        tokens_requested: int,
    ) -> Tuple[bool, Dict[str, Any]]:
        """Token bucket check on the first child that can, with fallback."""
        result: Tuple[bool, Dict[str, Any]] = self._execute_with_fallback(
            "token_bucket_check",
            key,
            bucket_size,
            refill_rate,
            initial_tokens,
            tokens_requested,
        )
        return result

    def token_bucket_info(
        self, key: str, bucket_size: int, refill_rate: float
    ) -> Dict[str, Any]:
        """Token bucket state from the first child that can, with fallback."""
        info: Dict[str, Any] = self._execute_with_fallback(
            "token_bucket_info", key, bucket_size, refill_rate
        )
        return info

    def get_count(self, key: str, period: int = 60) -> int:
        """
        Get current count with fallback.

        Args:
            key: Rate limit key
            period: Time period in seconds (default: 60)

        Returns:
            Current count
        """
        return self._execute_with_fallback("get_count", key, period)

    def get_reset_time(self, key: str) -> Optional[int]:
        """
        Get reset time with fallback.

        Args:
            key: Rate limit key

        Returns:
            Unix timestamp when key expires, or None if key doesn't exist
        """
        return self._execute_with_fallback("get_reset_time", key)

    def reset(self, key: str) -> None:
        """
        Reset rate limit counter with fallback.

        Args:
            key: Rate limit key
        """
        return self._execute_with_fallback("reset", key)

    def increment(self, key: str, window_seconds: int, limit: int) -> Tuple[int, int]:
        """
        Increment rate limit counter with fallback (legacy method).

        Args:
            key: Rate limit key
            window_seconds: Window size in seconds
            limit: Rate limit

        Returns:
            Tuple of (current_count, remaining_count)
        """
        return self._execute_with_fallback("increment", key, window_seconds, limit)

    def cleanup_expired(self) -> int:
        """
        Clean up expired entries with fallback.

        Returns:
            Number of cleaned up entries
        """
        return self._execute_with_fallback("cleanup_expired")

    def get_backend_status(self) -> Dict[str, Dict[str, Any]]:
        """
        Get status of all backends.

        Returns:
            Dictionary with backend status information
        """
        status = {}
        for name, backend in self.backends:
            is_healthy = self._backend_health.get(id(backend), True)
            status[name] = {
                "healthy": is_healthy,
                "backend_class": backend.__class__.__name__,
                "last_check": self.health_checker._last_check.get(name, 0),
            }
        return status

    def get_stats(self) -> Dict[str, Any]:
        """
        Get statistics from all backends.

        Returns:
            Dictionary with backend statistics
        """
        stats = {
            "total_backends": len(self.backends),
            "healthy_backends": sum(
                1
                for name, backend in self.backends
                if self._backend_health.get(id(backend), True)
            ),
            "fallback_strategy": self.fallback_strategy,
            "backends": self.get_backend_status(),
        }
        return stats

    def health_check(self) -> Dict[str, Any]:
        """
        Check the health of all backends using backend utilities.

        Returns:
            Dictionary with health status information for all backends
        """
        start_time = time.time()
        backend_statuses = {}
        healthy_count = 0
        total_count = len(self.backends)

        for name, backend in self.backends:
            try:
                # Check if backend has its own health_check method
                if hasattr(backend, "health_check"):
                    backend_health = backend.health_check()
                else:
                    # Use our health checker
                    is_healthy = self.health_checker.is_healthy(name, backend)
                    backend_health = {
                        "status": "healthy" if is_healthy else "unhealthy",
                        "backend_class": backend.__class__.__name__,
                        "last_check": self.health_checker._last_check.get(name, 0),
                    }

                backend_statuses[name] = backend_health

                if backend_health.get("status") == "healthy":
                    healthy_count += 1

            except Exception as e:
                backend_statuses[name] = {
                    "status": "unhealthy",
                    "error": str(e),
                    "backend_class": backend.__class__.__name__,
                }

        # Overall health status
        overall_status = "healthy" if healthy_count > 0 else "unhealthy"

        # Estimate memory usage using utility
        memory_data = {
            "backend_count": total_count,
            "healthy_count": healthy_count,
            "backend_statuses": backend_statuses,
        }

        memory_usage = estimate_backend_memory_usage(memory_data, backend_type="multi")

        health_data = {
            "status": overall_status,
            "response_time": time.time() - start_time,
            "backend_type": "multi",
            "total_backends": total_count,
            "healthy_backends": healthy_count,
            "fallback_strategy": self.fallback_strategy,
            "backends": backend_statuses,
            "estimated_memory_usage": memory_usage,
        }

        log_backend_operation(
            "multi_backend_health_check",
            f"Health check complete: {healthy_count}/{total_count} backends healthy",
            duration=health_data["response_time"],
        )

        return health_data
