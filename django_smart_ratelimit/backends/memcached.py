"""Memcached backend for rate limiting.

A lightweight, dependency-light backend built on Memcached's atomic ``incr`` and
``add`` operations. It implements clock-aligned **fixed-window** counting, which
is Memcached's natural fit (there is no server-side scripting, so sliding-window
and bucket algorithms fall back to window counting via ``incr``).

Enable it with::

    RATELIMIT_BACKEND = "memcached"   # or the dotted path to MemcachedBackend
    RATELIMIT_MEMCACHED = {
        "HOST": "127.0.0.1",
        "PORT": 11211,
        # ...or several nodes (consistent-hashed via pymemcache.HashClient):
        # "SERVERS": ["10.0.0.1:11211", "10.0.0.2:11211"],
        "CONNECT_TIMEOUT": 1,
        "TIMEOUT": 1,
        # Optional: cap on pooled connections per server (default: unbounded).
        # "MAX_POOL_SIZE": 32,
    }

Requires the optional ``pymemcache`` dependency
(``pip install django-smart-ratelimit[memcached]``).
"""

import hashlib
import time
from typing import Any, Dict, List, Optional, Set, Tuple

from .base import BaseBackend, HitResult
from .utils import (
    get_current_timestamp,
    get_time_bucket_key_suffix,
    log_backend_operation,
    normalize_key,
)

try:
    from pymemcache.client.base import Client as _MemcacheClient
    from pymemcache.client.base import PooledClient as _MemcachePooledClient
    from pymemcache.client.hash import HashClient as _MemcacheHashClient
except ImportError:  # pragma: no cover - optional dependency
    _MemcacheClient = None
    _MemcachePooledClient = None
    _MemcacheHashClient = None

# Memcached reads an expiry above 30 days as an absolute Unix timestamp.
_MAX_RELATIVE_EXPIRE = 30 * 24 * 3600


def _expire_for(period: int) -> int:
    """Return the ``expire`` value memcached reads as ``period`` seconds."""
    if period > _MAX_RELATIVE_EXPIRE:
        return int(time.time()) + period
    return period


def _safe_memcached_key(key: str) -> str:
    """Return a Memcached-safe key (ASCII, no spaces/control chars, <=250 bytes).

    Rate-limit keys are normally short and safe; this guards the rare long,
    whitespace-containing or non-ASCII key (a header or query value, a unicode
    username) by replacing spaces and hashing anything pymemcache would reject.
    """
    key = key.replace(" ", "_")
    if not key.isascii() or len(key) > 250 or any(ord(c) < 33 for c in key):
        digest = hashlib.sha256(key.encode("utf-8")).hexdigest()
        return f"rl:{digest}"
    return key


class MemcachedBackend(BaseBackend):
    """Memcached fixed-window rate-limit backend (optional ``pymemcache``)."""

    name = "memcached"

    def __init__(
        self,
        algorithm: str = "fixed_window",
        fail_open: Optional[bool] = None,
        enable_circuit_breaker: bool = True,
        circuit_breaker_config: Optional[Dict[str, Any]] = None,
        **kwargs: Any,
    ) -> None:
        """Build the Memcached client from ``RATELIMIT_MEMCACHED`` settings."""
        if _MemcacheClient is None:
            from django.core.exceptions import ImproperlyConfigured

            raise ImproperlyConfigured(
                "The Memcached backend requires the 'pymemcache' package "
                "(pip install django-smart-ratelimit[memcached])."
            )

        from django_smart_ratelimit.config import get_settings

        settings = get_settings()
        super().__init__(
            enable_circuit_breaker=enable_circuit_breaker,
            circuit_breaker_config=circuit_breaker_config,
            fail_open=settings.fail_open if fail_open is None else fail_open,
            **kwargs,
        )

        self._algorithm = algorithm or settings.default_algorithm
        self._key_prefix = settings.key_prefix

        from django.conf import settings as django_settings

        config = getattr(django_settings, "RATELIMIT_MEMCACHED", {})
        self._client = self._build_client(config)
        # Window lengths seen by incr(), so reset() can clear each window.
        self._periods: Set[int] = {60}

    @staticmethod
    def _parse_server(server: Any) -> Any:
        """Normalize a ``"host:port"`` string to a ``(host, port)`` tuple."""
        if isinstance(server, (tuple, list)):
            return (server[0], int(server[1]))
        if isinstance(server, str) and ":" in server:
            host, port = server.rsplit(":", 1)
            return (host, int(port))
        return server

    def _build_client(self, config: Dict[str, Any]) -> Any:
        """Create a thread-safe client: pooled, for one server or several.

        One backend instance serves every thread of the process, and a plain
        pymemcache ``Client`` is a single socket: under concurrent requests
        replies were read by the wrong caller (counts lost, "NOT_STORED" read
        as a number). pymemcache documents ``PooledClient`` as the thread-safe
        client; ``HashClient(use_pooling=True)`` pools per node.
        """
        connect_timeout = config.get("CONNECT_TIMEOUT", 1)
        timeout = config.get("TIMEOUT", 1)
        max_pool_size = config.get("MAX_POOL_SIZE")
        servers = config.get("SERVERS")
        # default_noreply=False is REQUIRED: rate limiting relies on add()
        # returning whether the key was actually created (with the pymemcache
        # default of True, storage commands are fire-and-forget and add() always
        # reports success, which would pin every window's counter at 1).
        if servers:
            return _MemcacheHashClient(
                [self._parse_server(s) for s in servers],
                connect_timeout=connect_timeout,
                timeout=timeout,
                ignore_exc=False,
                default_noreply=False,
                use_pooling=True,
                max_pool_size=max_pool_size,
            )
        host = config.get("HOST", "127.0.0.1")
        port = int(config.get("PORT", 11211))
        return _MemcachePooledClient(
            (host, port),
            connect_timeout=connect_timeout,
            timeout=timeout,
            default_noreply=False,
            max_pool_size=max_pool_size,
        )

    def _window_key(self, key: str, period: int) -> str:
        """Build the clock-aligned, Memcached-safe key for ``key``'s window."""
        normalized = normalize_key(key, self._key_prefix)
        normalized += get_time_bucket_key_suffix(period)
        return _safe_memcached_key(normalized)

    def incr(self, key: str, period: int) -> int:
        """Increment and return the counter for ``key`` within ``period``."""
        suffix = get_time_bucket_key_suffix(period)
        mkey = _safe_memcached_key(normalize_key(key, self._key_prefix) + suffix)
        # A clock-aligned key (``suffix``) changes at the window boundary, so its
        # TTL only has to outlive the window. Memcached counts expiry in whole
        # ticks of its own clock, so a TTL of exactly ``period`` could end the
        # counter up to a second early, inside the window. An unaligned key's
        # TTL is the window itself and stays ``period``.
        expire = _expire_for(period + 1 if suffix else period)
        self._periods.add(period)
        try:
            # add() is atomic and only succeeds when the key does not yet exist,
            # which makes the first request in a window deterministically 1; all
            # others go through the atomic incr().
            if self._client.add(mkey, b"1", expire=expire):
                return 1
            for _ in range(3):
                result = self._client.incr(mkey, 1)
                if result is not None:
                    return int(result)
                # The key expired between add() and incr() (rare). Re-seed it;
                # if another writer re-seeded it first, add() fails and the
                # next pass increments their counter instead of reporting 1.
                if self._client.add(mkey, b"1", expire=expire):
                    return 1
            return 1
        except Exception as e:
            log_backend_operation(
                "incr",
                f"memcached backend increment failed for key {key}: {e}",
                level="error",
            )
            # Raises BackendError unless the backend fails open.
            self._handle_backend_error("incr", key, e)
            return 0

    def hit(self, key: str, period: int, limit: int, cost: int = 1) -> HitResult:
        """Record ``cost`` only if it fits under ``limit`` (see BaseBackend.hit).

        Increments, then takes the cost back off when over the limit, so a
        rejected request is not counted (issue #99).
        """
        if self._incr_overridden(MemcachedBackend):
            return super().hit(key, period, limit, cost)
        mkey = self._window_key(key, period)
        try:
            count = 0
            for _ in range(max(1, cost)):
                count = self.incr(key, period)
            if count > limit:
                self._client.decr(mkey, max(1, cost))
        except Exception as e:
            log_backend_operation(
                "hit", f"memcached backend hit failed for key {key}: {e}", level="error"
            )
            # Raises BackendError unless the backend fails open.
            self._handle_backend_error("hit", key, e)
            return HitResult(True, 0, limit)
        return HitResult(count <= limit, count, max(0, limit - count))

    def refund(
        self,
        key: str,
        period: int,
        cost: int = 1,
        charged_at: Optional[float] = None,
    ) -> bool:
        """Give back ``cost`` units (see BaseBackend.refund)."""
        if charged_at is not None and charged_at < time.time() // period * period:
            return False
        try:
            # decr() stops at zero, and returns None for a missing counter.
            return self._client.decr(self._window_key(key, period), cost) is not None
        except Exception as e:
            # Raises BackendError unless the backend fails open.
            self._handle_backend_error("refund", key, e)
            return False

    def get_count(self, key: str, period: int = 60) -> int:
        """Return the current counter for ``key`` (0 if absent)."""
        mkey = self._window_key(key, period)
        try:
            raw = self._client.get(mkey)
            return int(raw) if raw is not None else 0
        except Exception as e:
            log_backend_operation(
                "get_count",
                f"memcached backend get_count failed for key {key}: {e}",
                level="error",
            )
            return 0

    def reset(self, key: str) -> None:
        """Clear ``key``'s counter for the current window."""
        # Reset the unaligned key and the current window of every window length
        # this backend has counted (it used to clear the 60 s window only), so a
        # reset works regardless of the period and the align-window setting.
        normalized = normalize_key(key, self._key_prefix)
        candidates = {_safe_memcached_key(normalized)}
        candidates.update(self._window_key(key, p) for p in list(self._periods))
        try:
            for mkey in candidates:
                self._client.delete(mkey)
        except Exception as e:
            log_backend_operation(
                "reset",
                f"memcached backend reset failed for key {key}: {e}",
                level="error",
            )

    def get_reset_time(self, key: str) -> Optional[int]:
        """Return ``None``: Memcached does not expose a queryable TTL.

        The decorator/middleware compute ``Retry-After`` / ``X-RateLimit-Reset``
        from the configured rate when this is ``None``.
        """
        return None

    def health_check(self) -> Dict[str, Any]:
        """Ping Memcached and report reachability."""
        info: Dict[str, Any] = {"backend": "memcached", "algorithm": self._algorithm}
        try:
            probe = _safe_memcached_key(
                normalize_key("__healthcheck__", self._key_prefix)
            )
            self._client.set(probe, b"1", expire=5)
            ok = self._client.get(probe) == b"1"
            self._client.delete(probe)
            info["healthy"] = bool(ok)
            info["timestamp"] = time.time()
        except Exception as e:  # pragma: no cover - depends on a live server
            info["healthy"] = False
            info["error"] = str(e)
        return info

    def check_batch(
        self, checks: List[Dict[str, Any]]
    ) -> List[Tuple[bool, Dict[str, Any]]]:
        """Evaluate several limits sequentially (no server-side batching)."""
        results: List[Tuple[bool, Dict[str, Any]]] = []
        for check in checks:
            key = check["key"]
            limit = int(check["limit"])
            period = int(check.get("period", 60))
            result = self.hit(key, period, limit)
            results.append(
                (
                    result.allowed,
                    {
                        "count": result.count,
                        "limit": limit,
                        "remaining": result.remaining,
                    },
                )
            )
        return results

    def get_current_timestamp(self) -> float:
        """Expose the shared timestamp helper (used by some algorithms)."""
        return get_current_timestamp()
