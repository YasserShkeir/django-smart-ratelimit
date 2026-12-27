"""
Redis backend for rate limiting using sliding window algorithm.

This backend uses Redis with Lua scripts to implement atomic sliding window
rate limiting with high performance and accuracy.
"""

import hashlib
import logging
import threading
import time
import uuid
from typing import Any, Callable, Dict, List, Optional, Set, Tuple
from urllib.parse import urlsplit

from django.core.exceptions import ImproperlyConfigured

from ..exceptions import BackendConnectionError, BackendError, CircuitBreakerError
from ..messages import ERROR_BACKEND_UNAVAILABLE
from .base import BaseBackend, HitResult, _alegacy_hit
from .utils import (
    calculate_expiry,
    deserialize_data,
    estimate_backend_memory_usage,
    format_lua_script,
    format_token_bucket_metadata,
    get_current_timestamp,
    get_time_bucket_key_suffix,
    log_backend_operation,
    normalize_key,
    serialize_data,
    validate_backend_config,
    window_counter_count,
    window_counter_reset,
    window_counter_state,
    with_retry,
)

try:
    import redis
    from redis.connection import ConnectionPool
except ImportError:
    redis = None
    ConnectionPool = None


logger = logging.getLogger(__name__)

# The "limit" incr() passes to the window scripts: it records every request.
_NO_LIMIT = 2**52

# Connection options RedisBackend is given but does not use until 5.0 (it
# connects to RATELIMIT_REDIS), and the ones it has already warned about.
_CONNECTION_OPTIONS = ("host", "port", "db", "password")
_warned_connection_options: Set[Tuple[str, str, str]] = set()
_warned_connection_options_lock = threading.Lock()


def _connection_in_use(url: Optional[str], config: Dict[str, Any]) -> Dict[str, Any]:
    """The host, port, db and password the backend connects with."""
    if not url:
        return {k: config.get(k) for k in _CONNECTION_OPTIONS}
    try:
        parts = urlsplit(url)
        db = int(parts.path.strip("/") or 0)
        return {
            "host": parts.hostname,
            "port": parts.port or 6379,
            "db": db,
            "password": parts.password,
        }
    except ValueError:
        return {}


def _window_counter_count(state: Any, period: int) -> int:
    """The rounded-up estimate of a stored sliding window counter."""
    if not state[0]:
        return 0
    index, count, previous = (int(value) for value in state)
    now = get_current_timestamp()
    estimate = window_counter_state(index, count, previous, period, now)[3]
    return window_counter_count(estimate)


def _window_counter_reset(state: Any) -> Optional[int]:
    """When a stored sliding window counter lets one more request in."""
    if not state[0]:
        return None
    index, count, previous, period = (int(value) for value in state)
    now = get_current_timestamp()
    return window_counter_reset(index, count, previous, period, now)


def _token_bucket_result(
    result: Any, tokens_requested: int
) -> Tuple[bool, Dict[str, Any]]:
    """What TOKEN_BUCKET_SCRIPT returned, as ``(is_allowed, metadata)``."""
    # Fractional values come back scaled by 1000: Redis truncates Lua numbers
    # to integers, which turned a refill rate below 1/s into 0.
    return bool(result[0]), format_token_bucket_metadata(
        tokens_remaining=int(result[1]) / 1000,
        tokens_requested=tokens_requested,
        bucket_size=int(result[2]),
        refill_rate=int(result[3]) / 1000,
        time_to_refill=int(result[4]) / 1000,
    )


def _token_bucket_state(result: Any) -> Dict[str, Any]:
    """What TOKEN_BUCKET_INFO_SCRIPT returned (scaled likewise), as metadata."""
    return format_token_bucket_metadata(
        tokens_remaining=int(result[0]) / 1000,
        bucket_size=int(result[1]),
        refill_rate=int(result[2]) / 1000,
        time_to_refill=int(result[3]) / 1000,
        last_refill=int(result[4]) / 1000,
    )


def _server_label(url: Optional[str], config: Dict[str, Any]) -> str:
    """The server a connection goes to, without its credentials."""
    if not url:
        return f"{config.get('host')}:{config.get('port')}/{config.get('db')}"
    try:
        parts = urlsplit(url)
        host = parts.hostname or ""
        if ":" in host:
            host = f"[{host}]"
        port = f":{parts.port}" if parts.port else ""
    except ValueError:
        return "the url in RATELIMIT_REDIS"
    return f"{parts.scheme}://{host}{port}{parts.path}"


class RedisBackend(BaseBackend):
    """
    Redis backend implementation using sliding window algorithm.

    This backend uses a Lua script to atomically manage sliding window
    counters with automatic cleanup of expired entries.
    """

    # Class-level connection pool for reusing connections across instances
    _pools: Dict[str, Any] = {}
    _pools_lock = threading.Lock()

    # Lua script for sliding window rate limiting. Records ``cost`` entries
    # only when they fit under ``limit``; returns the count including this
    # request either way, so ``result > limit`` means rejected (and nothing
    # was recorded). ``token`` makes the members unique: Redis < 7 reseeds
    # math.random() per script, so two hits at the same timestamp collided.
    SLIDING_WINDOW_SCRIPT = """
        local key = KEYS[1]
        local window = tonumber(ARGV[1])
        local limit = tonumber(ARGV[2])
        local now = tonumber(ARGV[3])
        local cost = tonumber(ARGV[4]) or 1
        local token = ARGV[5] or (now .. ':' .. math.random())

        -- Remove expired entries
        redis.call('ZREMRANGEBYSCORE', key, 0, now - window)

        -- Get current count
        local current = redis.call('ZCARD', key)

        if current + cost <= limit then
            for i = 1, cost do
                redis.call('ZADD', key, now, token .. ':' .. i)
            end
            -- Set expiration
            redis.call('EXPIRE', key, window)
        end
        return current + cost
    """

    # Lua script for fixed window rate limiting
    # (simpler, more memory efficient)
    FIXED_WINDOW_SCRIPT = """
        local key = KEYS[1]
        local window = tonumber(ARGV[1])
        local limit = tonumber(ARGV[2])
        local now = tonumber(ARGV[3])
        local cost = tonumber(ARGV[4]) or 1

        -- Get current count
        local current = redis.call('GET', key)
        if current == false then
            current = 0
        else
            current = tonumber(current)
        end

        -- A request over the limit is not counted (issue #99).
        if current + cost > limit then
            return current + cost
        end

        -- Increment and set expiration
        local new_count = redis.call('INCRBY', key, cost)
        if new_count == cost then
            redis.call('EXPIRE', key, window)
        end

        return new_count
    """

    # Sliding window counter: one hash with the counts of the current
    # clock-aligned window (c) and the one before it (p). See
    # utils.window_counter_state(), which does the same in Python. ``cost`` is
    # only added when it fits. Returns the rounded-up estimate with ``cost``.
    WINDOW_COUNTER_SCRIPT = """
        local key = KEYS[1]
        local window = tonumber(ARGV[1])
        local limit = tonumber(ARGV[2])
        local now = tonumber(ARGV[3])
        local cost = tonumber(ARGV[4]) or 1

        local data = redis.call('HMGET', key, 'i', 'c', 'p', 'w')
        local current = math.floor(now / window)
        local index = tonumber(data[1]) or current
        local count = tonumber(data[2]) or 0
        local previous = tonumber(data[3]) or 0
        if data[4] and tonumber(data[4]) ~= window then
            index, count, previous = current, 0, 0
        end
        if current > index then
            if current == index + 1 then previous = count else previous = 0 end
            index, count = current, 0
        end
        local elapsed = math.max(0, now / window - index)
        local estimate = previous * (1 - elapsed) + count

        -- As utils.window_counter_count().
        local total = math.ceil(estimate + cost - 0.000001)
        if total <= limit then
            redis.call('HMSET', key, 'i', index, 'c', count + cost,
                       'p', previous, 'w', window)
            redis.call('EXPIRE', key, window * 2)
        end
        return total
    """

    # Refund ``cost`` from the window counter that was charged at ARGV[3].
    WINDOW_COUNTER_REFUND_SCRIPT = """
        local key = KEYS[1]
        local window = tonumber(ARGV[1])
        local cost = tonumber(ARGV[2])
        local charged = math.floor(tonumber(ARGV[3]) / window)

        local data = redis.call('HMGET', key, 'i', 'c', 'p', 'w')
        if not data[1] or tonumber(data[4]) ~= window then return 0 end
        local index = tonumber(data[1])
        local field
        if charged == index then
            field = 'c'
        elseif charged == index - 1 then
            field = 'p'
        else
            return 0
        end
        local count = tonumber(redis.call('HGET', key, field))
        local back = math.min(cost, count)
        if back > 0 then redis.call('HINCRBY', key, field, -back) end
        return back
    """

    # Refund ``cost`` entries of a sliding window: the latest ones recorded no
    # later than the charge.
    SLIDING_WINDOW_REFUND_SCRIPT = """
        local members = redis.call('ZREVRANGEBYSCORE', KEYS[1], ARGV[3],
                                   '(' .. ARGV[1], 'LIMIT', 0, ARGV[2])
        for _, member in ipairs(members) do
            redis.call('ZREM', KEYS[1], member)
        end
        return #members
    """

    # Refund ``cost`` from a fixed window's counter, unless the window (which
    # the TTL dates) began after the charge. The TTL counts whole seconds.
    FIXED_WINDOW_REFUND_SCRIPT = """
        local count = tonumber(redis.call('GET', KEYS[1]) or 0)
        local began = tonumber(ARGV[4]) + redis.call('TTL', KEYS[1]) - ARGV[1]
        if count <= 0 or tonumber(ARGV[3]) < began - 1 then return 0 end
        local back = math.min(tonumber(ARGV[2]), count)
        redis.call('DECRBY', KEYS[1], back)
        return back
    """

    # GCRA: one timestamp per key, the theoretical arrival time (see
    # algorithms/gcra.py). A rejected request writes nothing. Returns
    # {allowed, tokens left, seconds to wait or until full}, scaled by 1000.
    GCRA_SCRIPT = """
        local key = KEYS[1]
        local burst = tonumber(ARGV[1])
        local interval = 1 / tonumber(ARGV[2])
        local cost = tonumber(ARGV[3])
        local now = tonumber(ARGV[4])

        local tat = math.max(tonumber(redis.call('GET', key) or now), now)
        local new_tat = tat + cost * interval
        local wait = new_tat - burst * interval - now

        -- Timestamps are stored to the microsecond.
        if wait > 0.000001 then
            local left = burst - (tat - now) / interval
            return {0, math.floor(left * 1000 + 0.5), math.ceil(wait * 1000)}
        end
        if new_tat > now then
            redis.call('SET', key, string.format('%.6f', new_tat),
                       'EX', math.ceil(new_tat - now) + 1)
        else
            redis.call('DEL', key)
        end
        local ahead = math.max(0, new_tat - now)
        return {1, math.floor((burst - ahead / interval) * 1000 + 0.5),
                math.ceil(ahead * 1000)}
    """

    # Lua script for token bucket algorithm
    TOKEN_BUCKET_SCRIPT = """
        local key = KEYS[1]
        local bucket_size = tonumber(ARGV[1])
        local refill_rate = tonumber(ARGV[2])
        local initial_tokens = tonumber(ARGV[3])
        local tokens_requested = tonumber(ARGV[4])
        local current_time = tonumber(ARGV[5])

        -- Get current bucket state
        local bucket_data = redis.call('HMGET', key, 'tokens', 'last_refill')
        local current_tokens = tonumber(bucket_data[1]) or initial_tokens
        local last_refill = tonumber(bucket_data[2]) or current_time

        -- Calculate tokens to add based on time elapsed
        local time_elapsed = current_time - last_refill
        local tokens_to_add = time_elapsed * refill_rate
        current_tokens = math.min(bucket_size, current_tokens + tokens_to_add)

        -- Expiration: time for a full refill + buffer. A non-positive
        -- refill_rate means the bucket never refills; use a fixed TTL and do
        -- NOT divide by zero (which yields inf and a Redis "value is not an
        -- integer or out of range" error on EXPIRE).
        local expiration
        if refill_rate > 0 then
            expiration = math.ceil(bucket_size / refill_rate) + 60
        else
            expiration = 3600
        end

        -- Check if request can be served
        if current_tokens >= tokens_requested then
            -- Consume tokens
            local remaining_tokens = current_tokens - tokens_requested
            redis.call('HMSET', key, 'tokens', remaining_tokens, 'last_refill',
                      current_time)
            redis.call('EXPIRE', key, expiration)

            -- Return success with metadata (time_to_refill is 0 when the
            -- bucket does not refill).
            local time_to_refill = 0
            if refill_rate > 0 then
                time_to_refill = (bucket_size - remaining_tokens) / refill_rate
            end
            return {1, math.floor(remaining_tokens * 1000 + 0.5), bucket_size,
                    math.floor(refill_rate * 1000 + 0.5),
                    math.floor(time_to_refill * 1000 + 0.5)}
        else
            -- Update last_refill time even if request is denied
            redis.call('HMSET', key, 'tokens', current_tokens, 'last_refill',
                      current_time)
            redis.call('EXPIRE', key, expiration)

            -- Return failure with metadata
            local time_to_refill = 0
            if refill_rate > 0 then
                time_to_refill = (tokens_requested - current_tokens) / refill_rate
            end
            return {0, math.floor(current_tokens * 1000 + 0.5), bucket_size,
                    math.floor(refill_rate * 1000 + 0.5),
                    math.floor(time_to_refill * 1000 + 0.5)}
        end
    """  # nosec B105

    # Lua script for token bucket info (without consuming tokens)
    TOKEN_BUCKET_INFO_SCRIPT = """
        local key = KEYS[1]
        local bucket_size = tonumber(ARGV[1])
        local refill_rate = tonumber(ARGV[2])
        local current_time = tonumber(ARGV[3])

        -- Get current bucket state
        local bucket_data = redis.call('HMGET', key, 'tokens', 'last_refill')
        local current_tokens = tonumber(bucket_data[1]) or bucket_size
        local last_refill = tonumber(bucket_data[2]) or current_time

        -- Calculate current tokens without updating state
        local time_elapsed = current_time - last_refill
        local tokens_to_add = time_elapsed * refill_rate
        current_tokens = math.min(bucket_size, current_tokens + tokens_to_add)

        -- Return current state (time_to_refill is 0 when the bucket does not
        -- refill, avoiding a divide-by-zero / inf metadata value).
        local time_to_refill = 0
        if refill_rate > 0 then
            time_to_refill = math.max(0, (bucket_size - current_tokens) / refill_rate)
        end
        return {math.floor(current_tokens * 1000 + 0.5), bucket_size,
                math.floor(refill_rate * 1000 + 0.5),
                math.floor(time_to_refill * 1000 + 0.5),
                math.floor(last_refill * 1000 + 0.5)}
    """  # nosec B105

    # Lua script for an atomic leaky bucket check. The bucket
    # leaks at ``leak_rate`` units/second; a request of ``cost`` is admitted when
    # it fits under ``capacity``. Fractional values are returned scaled by 1000
    # (Redis truncates Lua numbers to integers on return); ``-1`` for the time
    # field is a sentinel meaning "never" (leak_rate <= 0).
    LEAKY_BUCKET_SCRIPT = """
        local key = KEYS[1]
        local capacity = tonumber(ARGV[1])
        local leak_rate = tonumber(ARGV[2])
        local cost = tonumber(ARGV[3])
        local now = tonumber(ARGV[4])

        local data = redis.call('HMGET', key, 'level', 'last_leak')
        local level = tonumber(data[1]) or 0
        local last_leak = tonumber(data[2]) or now

        local elapsed = now - last_leak
        if elapsed < 0 then elapsed = 0 end
        level = level - (elapsed * leak_rate)
        if level < 0 then level = 0 end

        local expiration
        if leak_rate > 0 then
            expiration = math.ceil(capacity / leak_rate) + 60
        else
            expiration = 3600
        end

        local new_level = level + cost
        local allowed
        local stored
        if new_level <= capacity then
            allowed = 1
            stored = new_level
        else
            allowed = 0
            stored = level
        end
        redis.call('HMSET', key, 'level', stored, 'last_leak', now)
        redis.call('EXPIRE', key, expiration)

        local tus
        if allowed == 1 then
            tus = 0
        elseif leak_rate > 0 then
            tus = (new_level - capacity) / leak_rate
        else
            tus = -1
        end
        local tus_out
        if tus < 0 then tus_out = -1 else tus_out = math.floor(tus * 1000) end
        return {allowed, math.floor(stored * 1000), tus_out}
    """  # nosec B105

    # Read-only leaky bucket inspection (no mutation); returns the leaked-down
    # level scaled by 1000.
    LEAKY_BUCKET_INFO_SCRIPT = """
        local key = KEYS[1]
        local leak_rate = tonumber(ARGV[1])
        local now = tonumber(ARGV[2])

        local data = redis.call('HMGET', key, 'level', 'last_leak')
        local level = tonumber(data[1]) or 0
        local last_leak = tonumber(data[2]) or now

        local elapsed = now - last_leak
        if elapsed < 0 then elapsed = 0 end
        level = level - (elapsed * leak_rate)
        if level < 0 then level = 0 end
        return {math.floor(level * 1000), math.floor(last_leak * 1000)}
    """  # nosec B105

    # Atomic concurrency (in-flight) semaphore. Each in-flight request is a ZSET
    # member scored by its acquire time; holders older than the ttl are assumed
    # leaked (crashed before release) and reclaimed. Returns 1 if the slot was
    # acquired, else 0. Loaded lazily on first use so it does not change the
    # init-time script_load count.
    CONCURRENCY_ACQUIRE_SCRIPT = """
        local key = KEYS[1]
        local max_concurrent = tonumber(ARGV[1])
        local now = tonumber(ARGV[2])
        local ttl = tonumber(ARGV[3])
        local member = ARGV[4]

        redis.call('ZREMRANGEBYSCORE', key, 0, now - ttl)
        local count = redis.call('ZCARD', key)
        if count < max_concurrent then
            redis.call('ZADD', key, now, member)
            redis.call('EXPIRE', key, ttl + 1)
            return 1
        else
            return 0
        end
    """  # nosec B105

    def __init__(
        self,
        enable_circuit_breaker: bool = True,
        circuit_breaker_config: Optional[Dict[str, Any]] = None,
        fail_open: Optional[bool] = None,
        **kwargs: Any,
    ):
        """Initialize the Redis backend with connection pooling."""
        # Get Redis configuration with validation
        from django_smart_ratelimit.config import get_settings

        settings = get_settings()

        if fail_open is None:
            fail_open = settings.fail_open

        # Initialize parent class with circuit breaker
        super().__init__(
            enable_circuit_breaker=enable_circuit_breaker,
            circuit_breaker_config=circuit_breaker_config,
            fail_open=fail_open,
            **kwargs,
        )

        if redis is None:
            raise ImproperlyConfigured(
                "Redis backend requires the redis package. "
                "Install it with: pip install redis"
            )

        redis_config = settings.redis_config

        # Validate configuration using utility
        validate_backend_config(redis_config, backend_type="redis")

        # Default configuration
        self.config = {
            "host": "localhost",
            "port": 6379,
            "db": 0,
            "password": None,  # nosec B105 - config key default, not a secret
            "socket_timeout": 5,
            "socket_connect_timeout": 5,
            "decode_responses": True,
            **redis_config,
        }

        # Extract URL if present, otherwise use config
        url = kwargs.get("url") or redis_config.get("url")
        if not kwargs.get("url"):
            self._warn_ignored_connection_options(kwargs, url)

        # Kept so a backend whose startup connection failed can retry later.
        self._url = url
        self._next_connect_attempt = 0.0
        self._connect_lock = threading.Lock()
        try:
            # Get or create connection pool
            config = self.config.copy()
            config.pop("url", None)
            self._pool = self._get_or_create_pool(url, **config)
            self.init_client()

            # Initial verification
            self._check_connection(raise_exception=True)

        except Exception as e:
            if self.fail_open:
                log_backend_operation(
                    "redis_init_failed",
                    f"Failed to connect to Redis, failing open: {e}",
                    level="error",
                )
                self.redis = None
                self._next_connect_attempt = time.monotonic() + self.RECONNECT_INTERVAL
            else:
                raise ImproperlyConfigured(f"Cannot connect to Redis: {e}") from e

        self._load_scripts()

        # Configuration
        self.algorithm = settings.default_algorithm
        self.key_prefix = settings.key_prefix

        # Log initialization
        log_backend_operation(
            "redis_init",
            f"Redis backend initialized with {self.algorithm} algorithm",
            level="info",
        )

    # Seconds between connection attempts while Redis was down at startup.
    RECONNECT_INTERVAL = 5.0

    def _warn_ignored_connection_options(
        self, kwargs: Dict[str, Any], url: Optional[str]
    ) -> None:
        """Say once per process that host/port/db/password passed here are unused.

        The backend connects to RATELIMIT_REDIS (or a ``url`` passed to it).
        Using these options instead is left to 5.0: a setup that copied the
        docs' example options and points RATELIMIT_REDIS at its real server
        would start connecting to the example host.
        """
        if type(self).init_client is not RedisBackend.init_client:
            return  # builds its own client (Redis Cluster): url is no way out
        # An option equal to the one in use changes nothing, now or in 5.0.
        in_use = _connection_in_use(url, self.config)
        ignored = {
            k: kwargs[k]
            for k in _CONNECTION_OPTIONS
            if k in kwargs and str(kwargs[k]) != str(in_use.get(k))
        }
        if not ignored:
            return
        shown = ", ".join(
            "password=..." if k == "password" else f"{k}={v!r}"
            for k, v in ignored.items()
        )
        server = _server_label(url, self.config)
        seen = (type(self).__name__, shown, server)
        with _warned_connection_options_lock:
            if seen in _warned_connection_options:
                return
            _warned_connection_options.add(seen)
        target = {**self.config, **ignored}
        host = str(target["host"])
        example = "redis://{auth}{host}:{port}/{db}".format(
            auth=":<password>@" if target.get("password") else "",
            host=f"[{host}]" if ":" in host else host,
            port=target["port"],
            db=target["db"],
        )
        logger.warning(
            "%s ignores the connection options passed to it (%s), as in a "
            "multi backend child's options or RATELIMIT_BACKEND_CONFIG, and "
            "connects to the server in RATELIMIT_REDIS: %s. A url passed the "
            "same way is used today, for example {'url': '%s'}. From "
            "django-smart-ratelimit 5.0 these options will be used.",
            type(self).__name__,
            shown,
            server,
            example,
        )

    def _load_scripts(self) -> None:
        """Load and cache the Lua scripts (empty SHAs while disconnected)."""
        if self.redis:
            self.sliding_window_sha = self._load_script(self.SLIDING_WINDOW_SCRIPT)
            self.fixed_window_sha = self._load_script(self.FIXED_WINDOW_SCRIPT)
            self.token_bucket_sha = self._load_script(self.TOKEN_BUCKET_SCRIPT)
            self.token_bucket_info_sha = self._load_script(
                self.TOKEN_BUCKET_INFO_SCRIPT
            )
            self.leaky_bucket_sha = self._load_script(self.LEAKY_BUCKET_SCRIPT)
            self.leaky_bucket_info_sha = self._load_script(
                self.LEAKY_BUCKET_INFO_SCRIPT
            )
            # Lazily loaded on first use (keeps the init script_load count stable).
            self.concurrency_acquire_sha = ""  # nosec B105 - SHA cache init
        else:
            self.sliding_window_sha = ""
            self.fixed_window_sha = ""
            self.token_bucket_sha = ""  # nosec B105 - not a password, SHA cache init
            self.token_bucket_info_sha = (
                ""  # nosec B105 - not a password, SHA cache init
            )
            self.leaky_bucket_sha = ""  # nosec B105 - not a password, SHA cache init
            self.leaky_bucket_info_sha = (
                ""  # nosec B105 - not a password, SHA cache init
            )
            self.concurrency_acquire_sha = ""  # nosec B105 - SHA cache init

    def _ensure_client(self) -> bool:
        """Connect if the startup connection failed; return whether connected.

        Without this, a backend that failed open at startup stayed disabled
        until the process restarted. Attempts are spaced RECONNECT_INTERVAL
        apart, so an outage costs at most one connection try per interval.
        """
        if self.redis is not None:
            return True
        now = time.monotonic()
        if now < self._next_connect_attempt:
            return False
        with self._connect_lock:
            if self.redis is not None:
                return True
            self._next_connect_attempt = now + self.RECONNECT_INTERVAL
            try:
                if getattr(self, "_pool", None) is None:
                    config = self.config.copy()
                    config.pop("url", None)
                    self._pool = self._get_or_create_pool(self._url, **config)
                self.init_client()
                self._check_connection(raise_exception=True)
                self._load_scripts()
            except Exception as e:
                self.redis = None
                log_backend_operation(
                    "redis_reconnect_failed",
                    f"Redis still unreachable: {e}",
                    level="warning",
                )
                return False
        return True

    def init_client(self) -> None:
        """Initialize Redis client."""
        self.redis = redis.Redis(connection_pool=self._pool)

    @classmethod
    def _get_or_create_pool(cls, url: Optional[str], **kwargs: Any) -> Any:
        """Get or create a connection pool."""
        # Remove None values and keys that shouldn't be part of identity
        # Redis-py config keys: host, port, db, password, etc.
        # If url is provided, use from_url.

        # Consistent key generation
        pool_key_parts = [f"url={url}"] if url else []
        for k, v in sorted(kwargs.items()):
            if k not in (
                "decode_responses",
            ):  # pool doesn't care about decode_responses usually?
                # Actually it does. Connection needs to know encoding.
                pool_key_parts.append(f"{k}={v}")

        pool_key = "|".join(pool_key_parts)

        with cls._pools_lock:
            if pool_key not in cls._pools:
                if url:
                    cls._pools[pool_key] = ConnectionPool.from_url(url, **kwargs)
                else:
                    cls._pools[pool_key] = ConnectionPool(**kwargs)
            return cls._pools[pool_key]

    def _check_connection(self, raise_exception: bool = False) -> bool:
        """Check if Redis connection is healthy."""
        try:
            self.redis.ping()
            return True
        except (redis.RedisError, AttributeError) as e:
            if raise_exception:
                raise e
            return False

    def _reconnect(self) -> None:
        """Attempt to reconnect to Redis."""
        try:
            if self._pool:
                self._pool.disconnect()  # Reset connections
            # Redis client automatically uses the pool, so resetting pool is enough?
            # Or create new client?
            self.init_client()
        except Exception:
            # log but don't crash
            pass  # nosec B110 - intentional resilient error handling

    def _execute_with_retry(self, operation: Callable, max_retries: int = 3) -> Any:
        """Execute Redis operation with retry and reconnection."""
        if self.redis is None and not self._ensure_client():
            if self.fail_open:
                return None  # Or handled by caller?
            raise BackendError("Redis client is not initialized")

        last_error = None
        for attempt in range(max_retries):
            try:
                return operation()
            except (redis.ConnectionError, redis.TimeoutError) as e:
                last_error = e
                self._reconnect()
            except redis.exceptions.NoScriptError:
                raise  # Let _eval_lua handle script reload
            except redis.RedisError as e:
                raise BackendError(f"Redis error: {e}") from e

        # Always raise on exhaustion — never leak a bare ``None`` up to callers.
        # Each public method (incr, token_bucket_check, ...) applies fail-open in
        # its own except block via ``_handle_backend_error``, which returns a
        # safe value (e.g. 0 for incr) when ``fail_open`` is True. Returning None
        # here instead bypassed that logic and crashed callers doing numeric
        # comparisons (``None <= limit``), turning fail-open into a 500.
        raise BackendConnectionError(
            f"Redis operation failed after {max_retries} attempts",
            original_exception=last_error,
        )

    def _load_script(self, script_content: str) -> str:
        """Load and cache a Lua script using utility formatting."""
        if self.redis is None:
            return ""
        formatted_script = format_lua_script(script_content)
        return self.redis.script_load(formatted_script)

    def _eval_lua(
        self,
        sha_attr: str,
        script_content: str,
        numkeys: int,
        *args: Any,
    ) -> Any:
        """Evaluate a cached Lua script, reloading on NoScriptError."""
        if self.redis is None and not self._ensure_client():
            if self.fail_open:
                return 0  # Or appropriate safe value?
            raise ImproperlyConfigured("Redis client is not initialized")

        def _do_eval():
            sha = getattr(self, sha_attr)
            if not sha:
                # A script outside _load_scripts(): loaded on first use.
                sha = self._load_script(script_content)
                setattr(self, sha_attr, sha)
            return self.redis.evalsha(sha, numkeys, *args)

        try:
            # Wrap in retry logic
            return self._execute_with_retry(_do_eval)
        except redis.exceptions.NoScriptError:
            # Reload script and retry once
            # Note: _execute_with_retry might have retried connection errors,
            # but NoScriptError comes from successful connection but missing script.
            log_backend_operation(
                "redis_reload_script",
                "Reloading Lua script after NoScriptError",
                level="warning",
                script=sha_attr,
            )
            new_sha = self._load_script(script_content)
            setattr(self, sha_attr, new_sha)

            # Retry the eval with new SHA (also wrapped in retry for connection safety)
            def _do_eval_retry():
                return self.redis.evalsha(new_sha, numkeys, *args)

            return self._execute_with_retry(_do_eval_retry)

    def incr(self, key: str, period: int) -> int:
        """
        Increment the counter for the given key within the time period.

        Wraps the internal logic with Circuit Breaker and Error Handling.
        """
        return self._count(key, period, _NO_LIMIT, 1, "incr")

    def hit(self, key: str, period: int, limit: int, cost: int = 1) -> HitResult:
        """Record ``cost`` only if it fits under ``limit`` (see BaseBackend.hit)."""
        if self._incr_overridden(RedisBackend):
            return super().hit(key, period, limit, cost)
        count = self._count(key, period, limit, cost, "hit")
        return HitResult(count <= limit, count, max(0, limit - count))

    def _count(self, key: str, period: int, limit: int, cost: int, op: str) -> int:
        """Run the window script with circuit breaker and error handling."""
        start_time = get_current_timestamp()

        try:
            # Wrap internal call with Circuit Breaker if enabled
            if self._circuit_breaker:
                # circuit_breaker.call expects a callable and args
                count = self._circuit_breaker.call(
                    self._incr_unsafe, key, period, start_time, limit, cost
                )
            else:
                count = self._incr_unsafe(key, period, start_time, limit, cost)

            return count

        except Exception as e:
            # Handle both Redis errors (propagated) and CircuitBreakerError
            # Check if this was a Circuit Breaker Open event
            is_cb_open = "Circuit breaker is open" in str(e)

            log_backend_operation(
                "redis_incr_error",
                f"Failed to increment key {key}: {e}",
                duration=get_current_timestamp() - start_time,
                level="error",
                extra={"circuit_breaker_open": is_cb_open},
            )

            # Use standardized error handling (Fail Open/Closed logic)
            # If fail_open is True, returns 0 (allowed).
            # If fail_open is False, raises BackendError.
            # Raises BackendError unless the backend fails open.
            self._handle_backend_error(op, key, e)
            return 0

    # Loaded on first use, by _eval_lua.
    window_counter_sha = ""
    refund_sha = ""
    gcra_sha = ""

    def _refund_call(
        self, key: str, period: int, cost: int, charged_at: Optional[float]
    ) -> Tuple[str, tuple]:
        """The refund script for this backend's window algorithm, and its args."""
        now = get_current_timestamp()
        charged_at = now if charged_at is None else charged_at
        normalized_key = normalize_key(key, self.key_prefix)
        if self.algorithm == "sliding_window":
            args = (normalized_key, now - period, cost, charged_at)
            return RedisBackend.SLIDING_WINDOW_REFUND_SCRIPT, args
        if self.algorithm == "sliding_window_counter":
            args = (f"{normalized_key}:window_counter", period, cost, charged_at)
            return RedisBackend.WINDOW_COUNTER_REFUND_SCRIPT, args
        fixed_key = normalized_key + get_time_bucket_key_suffix(period)
        return (
            RedisBackend.FIXED_WINDOW_REFUND_SCRIPT,
            (fixed_key, period, cost, charged_at, now),
        )

    def refund(
        self,
        key: str,
        period: int,
        cost: int = 1,
        charged_at: Optional[float] = None,
    ) -> bool:
        """Give back ``cost`` units (see BaseBackend.refund)."""
        try:
            script, args = self._refund_call(key, period, cost, charged_at)
            return int(self._eval_lua("refund_sha", script, 1, *args)) > 0
        except Exception as e:
            # Raises BackendError unless the backend fails open.
            self._handle_backend_error("refund", key, e)
            return False

    def gcra_check(
        self, key: str, burst: int, rate: float, cost: int
    ) -> Tuple[bool, Dict[str, Any]]:
        """
        Atomic GCRA check.

        Args:
            key: Rate limit key
            burst: Requests that may arrive at once
            rate: Requests earned back per second (above 0)
            cost: Units this request uses; negative gives units back

        Returns:
            Tuple of (is_allowed, metadata), the metadata as for a token bucket
        """
        try:
            allowed, left, wait = self._eval_lua(
                "gcra_sha",
                self.GCRA_SCRIPT,
                1,
                normalize_key(f"{key}:gcra", self.key_prefix),
                burst,
                rate,
                cost,
                get_current_timestamp(),
            )
        except Exception as e:
            # Raises BackendError unless the backend fails open.
            self._handle_backend_error("gcra_check", key, e)
            allowed, left, wait = 1, burst * 1000, 0
        return bool(allowed), format_token_bucket_metadata(
            tokens_remaining=left / 1000,
            bucket_size=burst,
            refill_rate=rate,
            time_to_refill=wait / 1000,
            tokens_requested=cost,
        )

    def _incr_unsafe(
        self,
        key: str,
        period: int,
        start_time: float,
        limit: int = 0,
        cost: int = 1,
    ) -> int:
        """
        Internal increment logic that RAISES exceptions on failure.
        This allows Circuit Breaker to detect failures.
        """
        # Normalize key using utility
        normalized_key = normalize_key(key, self.key_prefix)
        now = get_current_timestamp()

        if self.algorithm == "sliding_window":
            # Use sliding window algorithm
            count = self._eval_lua(
                "sliding_window_sha",
                self.SLIDING_WINDOW_SCRIPT,
                1,
                normalized_key,
                period,
                limit or _NO_LIMIT,
                now,
                cost,
                uuid.uuid4().hex,
            )
        elif self.algorithm == "sliding_window_counter":
            count = self._eval_lua(
                "window_counter_sha",
                self.WINDOW_COUNTER_SCRIPT,
                1,
                f"{normalized_key}:window_counter",
                period,
                limit or _NO_LIMIT,
                now,
                cost,
            )
        else:
            # Use fixed window algorithm (default for unknown algorithms)
            # For clock-aligned mode, append time bucket suffix to key
            # This causes keys to rotate at clock boundaries
            bucket_suffix = get_time_bucket_key_suffix(period)
            fixed_key = normalized_key + bucket_suffix

            count = self._eval_lua(
                "fixed_window_sha",
                self.FIXED_WINDOW_SCRIPT,
                1,
                fixed_key,
                period,
                limit or _NO_LIMIT,
                now,
                cost,
            )

        # Log successful operation
        log_backend_operation(
            "redis_incr",
            f"Incremented key {key} to count {count}",
            duration=get_current_timestamp() - start_time,
        )

        return count

    def reset(self, key: str) -> None:
        """Reset the counter for the given key."""
        normalized_key = normalize_key(key, self.key_prefix)

        start_time = get_current_timestamp()
        try:
            # Delete the bare key (sliding-window ZSET) plus any suffixed keys:
            # clock-aligned fixed-window counters live at "<key>:<bucket>" and
            # token buckets at "<key>:token_bucket", so a bare delete would not
            # actually clear them. Scan + delete the whole family.
            keys_to_delete = [normalized_key]
            try:
                keys_to_delete.extend(self.redis.scan_iter(match=f"{normalized_key}:*"))
            except Exception:  # pragma: no cover - scan unsupported (e.g. mocks)
                pass  # nosec B110 - best-effort; bare key still deleted below
            self.redis.delete(*keys_to_delete)
            log_backend_operation(
                "redis_reset",
                f"Reset key {key}",
                duration=get_current_timestamp() - start_time,
            )
        except Exception as e:
            log_backend_operation(
                "redis_reset_error",
                f"Failed to reset key {key}: {e}",
                duration=get_current_timestamp() - start_time,
                level="error",
            )
            # Raises BackendError unless the backend fails open.
            self._handle_backend_error("reset", key, e)

    def get_count(self, key: str, period: int = 60) -> int:
        """
        Get the current count for the given key.

        Args:
            key: The rate limit key
            period: Time period in seconds (default: 60)

        Returns:
            Current count (0 if key doesn't exist)
        """
        normalized_key = normalize_key(key, self.key_prefix)

        try:
            if self.algorithm == "sliding_window":
                # For sliding window, count entries within the window
                now = get_current_timestamp()
                window_start = now - period
                return self.redis.zcount(normalized_key, window_start, "+inf")
            elif self.algorithm == "sliding_window_counter":
                state = self.redis.hmget(
                    f"{normalized_key}:window_counter", "i", "c", "p"
                )
                return _window_counter_count(state, period)
            else:
                # For fixed window, read the SAME key incr writes to. In
                # clock-aligned mode (default) incr appends a time-bucket suffix,
                # so reading the bare key would always return 0.
                fixed_key = normalized_key + get_time_bucket_key_suffix(period)
                count = self.redis.get(fixed_key)
                return int(count) if count else 0
        except Exception as e:
            log_backend_operation(
                "redis_get_count_error",
                f"Failed to get count for key {key}: {e}",
                level="error",
            )
            # Raises BackendError unless the backend fails open.
            self._handle_backend_error("get_count", key, e)
            return 0

    def _sliding_window_exit(self, key: str, period: int) -> Optional[float]:
        """When the oldest entry in ``key``'s sliding window leaves it."""
        if self.redis is None:
            return None
        try:
            oldest = self.redis.zrange(
                normalize_key(key, self.key_prefix), 0, 0, withscores=True
            )
        except Exception:
            return None
        return float(oldest[0][1]) + period if oldest else None

    def get_reset_time(self, key: str) -> Optional[int]:
        """Get the timestamp when the key will reset."""
        normalized_key = normalize_key(key, self.key_prefix)

        try:
            if self.algorithm == "sliding_window_counter":
                return _window_counter_reset(
                    self.redis.hmget(
                        f"{normalized_key}:window_counter", "i", "c", "p", "w"
                    )
                )
            ttl = self.redis.ttl(normalized_key)
            if ttl > 0:
                return int(calculate_expiry(get_current_timestamp(), ttl))
            else:
                return None
        except Exception as e:
            log_backend_operation(
                "redis_get_reset_time_error",
                f"Failed to get reset time for key {key}: {e}",
                level="error",
            )
            return None

    # Token Bucket Algorithm Implementation

    def token_bucket_check(
        self,
        key: str,
        bucket_size: int,
        refill_rate: float,
        initial_tokens: int,
        tokens_requested: int,
    ) -> Tuple[bool, Dict[str, Any]]:
        """
        Atomic token bucket check using Redis Lua script.

        Args:
            key: Rate limit key
            bucket_size: Maximum number of tokens in bucket
            refill_rate: Rate at which tokens are added (tokens per second)
            initial_tokens: Initial number of tokens when bucket is created
            tokens_requested: Number of tokens requested for this operation

        Returns:
            Tuple of (is_allowed, metadata_dict)
        """
        normalized_key = normalize_key(f"{key}:token_bucket", self.key_prefix)
        current_time = get_current_timestamp()

        start_time = get_current_timestamp()
        try:
            result = self._eval_lua(
                "token_bucket_sha",
                self.TOKEN_BUCKET_SCRIPT,
                1,
                normalized_key,
                bucket_size,
                refill_rate,
                initial_tokens,
                tokens_requested,
                current_time,
            )

            is_allowed, metadata = _token_bucket_result(result, tokens_requested)

            # Log operation
            log_backend_operation(
                "redis_token_bucket_check",
                f"Token bucket check for key {key}: allowed={is_allowed}",
                duration=get_current_timestamp() - start_time,
            )

            return is_allowed, metadata

        except Exception as e:
            log_backend_operation(
                "redis_token_bucket_check_error",
                f"Token bucket Lua script failed for key {key}: {e}",
                duration=get_current_timestamp() - start_time,
                level="error",
            )
            if self.fail_open:
                # Return allowed with dummy metadata
                metadata = format_token_bucket_metadata(
                    tokens_remaining=float(bucket_size),  # Assume full
                    tokens_requested=tokens_requested,
                    bucket_size=float(bucket_size),
                    refill_rate=float(refill_rate),
                    time_to_refill=0.0,
                )
                return True, metadata
            # If Lua script fails, fall back to generic implementation
            raise BackendError(ERROR_BACKEND_UNAVAILABLE) from e

    def token_bucket_info(
        self, key: str, bucket_size: int, refill_rate: float
    ) -> Dict[str, Any]:
        """
        Get token bucket information without consuming tokens.

        Args:
            key: Rate limit key
            bucket_size: Maximum number of tokens in bucket
            refill_rate: Rate at which tokens are added (tokens per second)

        Returns:
            Dictionary with current bucket state
        """
        normalized_key = normalize_key(f"{key}:token_bucket", self.key_prefix)
        current_time = get_current_timestamp()

        try:
            result = self._eval_lua(
                "token_bucket_info_sha",
                self.TOKEN_BUCKET_INFO_SCRIPT,
                1,
                normalized_key,
                bucket_size,
                refill_rate,
                current_time,
            )

            return _token_bucket_state(result)

        except Exception as e:
            log_backend_operation(
                "redis_token_bucket_info_error",
                f"Token bucket info failed for key {key}: {e}",
                level="error",
            )
            # If Lua script fails, return empty state
            return format_token_bucket_metadata(
                tokens_remaining=bucket_size,
                bucket_size=bucket_size,
                refill_rate=refill_rate,
                time_to_refill=0.0,
                last_refill=current_time,
            )

    def leaky_bucket_check(
        self,
        key: str,
        bucket_capacity: int,
        leak_rate: float,
        request_cost: int,
    ) -> Tuple[bool, Dict[str, Any]]:
        """Atomic leaky bucket check using a Redis Lua script.

        Args:
            key: Rate limit key.
            bucket_capacity: Maximum bucket level before overflow.
            leak_rate: Units drained per second.
            request_cost: Units this request adds to the bucket.

        Returns:
            ``(is_allowed, metadata)`` with the same metadata keys as the
            generic leaky-bucket implementation.
        """
        normalized_key = normalize_key(f"{key}:leaky_bucket", self.key_prefix)
        current_time = get_current_timestamp()
        start_time = current_time
        try:
            result = self._eval_lua(
                "leaky_bucket_sha",
                self.LEAKY_BUCKET_SCRIPT,
                1,
                normalized_key,
                bucket_capacity,
                leak_rate,
                request_cost,
                current_time,
            )
            is_allowed = bool(result[0])
            bucket_level = float(result[1]) / 1000.0
            tus_raw = float(result[2])
            time_until_space = float("inf") if tus_raw < 0 else tus_raw / 1000.0
            space_remaining = max(0.0, bucket_capacity - bucket_level)

            log_backend_operation(
                "redis_leaky_bucket_check",
                f"Leaky bucket check for key {key}: allowed={is_allowed}",
                duration=get_current_timestamp() - start_time,
            )
            return is_allowed, {
                "bucket_level": bucket_level,
                "bucket_capacity": bucket_capacity,
                "leak_rate": leak_rate,
                "request_cost": request_cost,
                "space_remaining": space_remaining,
                "time_until_space": time_until_space,
            }
        except Exception as e:
            log_backend_operation(
                "redis_leaky_bucket_check_error",
                f"Leaky bucket Lua script failed for key {key}: {e}",
                duration=get_current_timestamp() - start_time,
                level="error",
            )
            if self.fail_open:
                return True, {
                    "bucket_level": 0.0,
                    "bucket_capacity": bucket_capacity,
                    "leak_rate": leak_rate,
                    "request_cost": request_cost,
                    "space_remaining": float(bucket_capacity),
                    "time_until_space": 0.0,
                }
            raise BackendError(ERROR_BACKEND_UNAVAILABLE) from e

    def leaky_bucket_info(
        self, key: str, bucket_capacity: int, leak_rate: float
    ) -> Dict[str, Any]:
        """Inspect leaky bucket state without adding to it."""
        normalized_key = normalize_key(f"{key}:leaky_bucket", self.key_prefix)
        current_time = get_current_timestamp()
        try:
            result = self._eval_lua(
                "leaky_bucket_info_sha",
                self.LEAKY_BUCKET_INFO_SCRIPT,
                1,
                normalized_key,
                leak_rate,
                current_time,
            )
            bucket_level = float(result[0]) / 1000.0
            last_leak = float(result[1]) / 1000.0
            space_remaining = max(0.0, bucket_capacity - bucket_level)
            time_to_empty = bucket_level / leak_rate if leak_rate > 0 else float("inf")
            return {
                "bucket_level": bucket_level,
                "bucket_capacity": bucket_capacity,
                "leak_rate": leak_rate,
                "space_remaining": space_remaining,
                "time_to_empty": time_to_empty,
                "last_leak": last_leak,
            }
        except Exception as e:
            log_backend_operation(
                "redis_leaky_bucket_info_error",
                f"Leaky bucket info failed for key {key}: {e}",
                level="error",
            )
            return {
                "bucket_level": 0.0,
                "bucket_capacity": bucket_capacity,
                "leak_rate": leak_rate,
                "space_remaining": float(bucket_capacity),
                "time_to_empty": 0.0,
                "last_leak": current_time,
            }

    def concurrency_acquire(
        self, key: str, max_concurrent: int, ttl: int, member: str
    ) -> bool:
        """Atomically try to take one of ``max_concurrent`` in-flight slots.

        Args:
            key: Concurrency key (e.g. ``user:42``).
            max_concurrent: Maximum simultaneous holders.
            ttl: Seconds after which a holder is assumed leaked and reclaimed.
            member: Unique id for this holder (released with the same id).

        Returns:
            ``True`` if a slot was acquired, ``False`` if at capacity.
        """
        normalized_key = normalize_key(f"{key}:concurrency", self.key_prefix)
        now = get_current_timestamp()
        try:
            result = self._eval_lua(
                "concurrency_acquire_sha",
                self.CONCURRENCY_ACQUIRE_SCRIPT,
                1,
                normalized_key,
                max_concurrent,
                now,
                ttl,
                member,
            )
            return bool(result)
        except Exception as e:
            log_backend_operation(
                "redis_concurrency_acquire_error",
                f"Concurrency acquire failed for key {key}: {e}",
                level="error",
            )
            if self.fail_open:
                return True
            raise BackendError(ERROR_BACKEND_UNAVAILABLE) from e

    def concurrency_release(self, key: str, member: str) -> None:
        """Release a previously acquired concurrency slot (best-effort)."""
        normalized_key = normalize_key(f"{key}:concurrency", self.key_prefix)
        try:
            self.redis.zrem(normalized_key, member)
        except Exception as e:  # pragma: no cover - a missed release is reclaimed
            log_backend_operation(
                "redis_concurrency_release_error",
                f"Concurrency release failed for key {key}: {e}",
                level="warning",
            )

    def check_batch(
        self,
        checks: List[Dict[str, Any]],
    ) -> List[Tuple[bool, Dict]]:
        """
        Check multiple rate limits at once using Redis pipeline.

        Args:
            checks: List of dicts with 'key', 'limit', 'period'

        Returns:
            List of (allowed, metadata) tuples
        """
        if self.algorithm == "sliding_window_counter":
            return super().check_batch(checks)
        if not self.redis and not self._ensure_client():
            return super().check_batch(checks)

        results = []
        now = get_current_timestamp()

        try:
            with self.redis.pipeline() as pipe:
                for check in checks:
                    key = check["key"]
                    period = check["period"]
                    normalized_key = normalize_key(key, self.key_prefix)

                    sha = (
                        self.sliding_window_sha
                        if self.algorithm == "sliding_window"
                        else self.fixed_window_sha
                    )

                    # The real limit, so a rejected check is not recorded (#99).
                    pipe.evalsha(
                        sha,
                        1,
                        normalized_key,
                        period,
                        check["limit"],
                        now,
                        1,
                        uuid.uuid4().hex,
                    )

                # Execute pipeline
                pipeline_results = pipe.execute()

                # Process results
                for i, count in enumerate(pipeline_results):
                    # Handle potential script errors in pipeline
                    if isinstance(count, Exception):
                        raise count

                    limit = checks[i]["limit"]
                    # Ensure count is integer
                    count = int(count)
                    allowed = count <= limit
                    results.append((allowed, {"count": count}))

                # Log batch success
                log_backend_operation(
                    "redis_batch_check",
                    f"Batch checked {len(checks)} keys",
                    duration=get_current_timestamp() - now,
                )

                return results

        except Exception as e:
            log_backend_operation(
                "redis_batch_error",
                f"Redis batch check failed (falling back to sequential): {e}",
                level="error",
            )
            # If pipeline fails (e.g. NOSCRIPT), fallback to sequential safe implementation
            return super().check_batch(checks)

    # Generic storage methods for algorithm implementations

    def get(self, key: str) -> Any:
        """Get value for a key."""
        normalized_key = normalize_key(key, self.key_prefix)

        try:
            value = self.redis.get(normalized_key)
            # Use utility for deserialization
            return deserialize_data(value) if value else None
        except Exception as e:
            log_backend_operation(
                "redis_get_error", f"Failed to get key {key}: {e}", level="error"
            )
            return None

    def set(self, key: str, value: Any, expiration: Optional[int] = None) -> bool:
        """Set value for a key with optional expiration."""
        normalized_key = normalize_key(key, self.key_prefix)

        try:
            # Use utility for serialization
            serialized_value = serialize_data(value)

            if expiration:
                return bool(
                    self.redis.setex(normalized_key, expiration, serialized_value)
                )
            else:
                return bool(self.redis.set(normalized_key, serialized_value))
        except Exception as e:
            log_backend_operation(
                "redis_set_error", f"Failed to set key {key}: {e}", level="error"
            )
            return False

    def delete(self, key: str) -> bool:
        """Delete a key."""
        normalized_key = normalize_key(key, self.key_prefix)

        try:
            return bool(self.redis.delete(normalized_key))
        except Exception as e:
            log_backend_operation(
                "redis_delete_error", f"Failed to delete key {key}: {e}", level="error"
            )
            return False

    def _make_key(self, key: str) -> str:
        """Create the full Redis key with prefix (kept for compatibility)."""
        return normalize_key(key, self.key_prefix)

    def health_check(self) -> Dict[str, Any]:
        """
        Check the health of the Redis connection using backend utilities.

        Returns:
            Dictionary with health status information
        """
        try:
            start_time = get_current_timestamp()

            # Use retry utility for robust health check
            @with_retry(max_retries=2, delay=0.5)
            def _perform_health_check():
                self.redis.ping()
                info = self.redis.info()
                return info

            info = _perform_health_check()
            response_time = get_current_timestamp() - start_time

            # Calculate memory usage estimate
            memory_usage = estimate_backend_memory_usage(
                {"redis_info": info}, backend_type="redis"
            )

            health_data = {
                "status": "healthy",
                "response_time": response_time,
                "redis_version": info.get("redis_version"),
                "connected_clients": info.get("connected_clients"),
                "used_memory": info.get("used_memory"),
                "used_memory_human": info.get("used_memory_human"),
                "estimated_ratelimit_memory": memory_usage,
                "algorithm": self.algorithm,
                "key_prefix": self.key_prefix,
            }

            log_backend_operation(
                "redis_health_check",
                f"Health check successful: {health_data['status']}",
                duration=response_time,
            )

            return health_data

        except Exception as e:
            log_backend_operation(
                "redis_health_check_error",
                f"Health check failed: {e}",
                duration=get_current_timestamp() - start_time,
                level="error",
            )
            return {"status": "unhealthy", "error": str(e)}


class AsyncRedisBackend(BaseBackend):
    """
    Async Redis backend using redis-py asyncio support.
    """

    def __init__(self, **kwargs: Any) -> None:
        """Initialize the async Redis backend."""
        from django_smart_ratelimit.config import get_settings

        _settings = get_settings()
        # Like the sync backend, fall back to RATELIMIT_FAIL_OPEN.
        if kwargs.get("fail_open") is None:
            kwargs["fail_open"] = _settings.fail_open
        super().__init__(**kwargs)
        import threading

        self._thread_local = threading.local()

        # Validate configuration
        if redis is None:
            raise ImproperlyConfigured("redis-py is required for AsyncRedisBackend")

        # Load from settings if not provided (similar to RedisBackend)
        redis_config = kwargs.get("redis_config") or _settings.redis_config or {}

        self.config = {
            "host": "localhost",
            "port": 6379,
            "db": 0,
            "password": None,  # nosec B105 - config key default, not a secret
            "decode_responses": True,
            **redis_config,
        }

        # Remove keys that might have leaked into config but aren't valid for Redis client
        self.config.pop("algorithm", None)
        self.config.pop("key_prefix", None)
        # Passed to from_url() on its own; twice was a TypeError on every call.
        self.config.pop("url", None)

        self.url = kwargs.get("url") or redis_config.get("url")
        # self.client is now managed via thread_local property
        # Default key_prefix and algorithm FROM SETTINGS so the async backend
        # matches the sync RedisBackend. Previously they defaulted to the literals
        # "rl:" / "sliding_window" and ignored RATELIMIT_KEY_PREFIX /
        # RATELIMIT_ALGORITHM, so sync and async endpoints wrote to different
        # keyspaces (a client alternating between them got ~2x the limit) and
        # could enforce different algorithms under a single setting.
        self.key_prefix = kwargs.get("key_prefix") or _settings.key_prefix
        self.algorithm = kwargs.get("algorithm") or _settings.default_algorithm

        # Scripts
        self.sliding_window_sha = ""
        self.fixed_window_sha = ""
        self.leaky_bucket_sha = ""  # nosec B105 - SHA cache init, lazily loaded
        self.leaky_bucket_info_sha = ""  # nosec B105 - SHA cache init

    @property
    def client(self):
        return getattr(self._thread_local, "client", None)

    @client.setter
    def client(self, value):
        self._thread_local.client = value

    async def _get_client(self):
        """Get or create async redis client."""
        import asyncio

        # Check if client needs to be reset due to closed event loop
        if self.client:
            try:
                current_loop = asyncio.get_running_loop()

                # Check connection pool loop
                client_pool = getattr(self.client, "connection_pool", None)
                client_loop = (
                    getattr(client_pool, "loop", None) if client_pool else None
                )

                should_reset = False

                # If we have a tracked loop and it's different from current
                if client_loop and client_loop != current_loop:
                    should_reset = True

                # If the tracked loop is closed
                if client_loop and client_loop.is_closed():
                    should_reset = True

                if should_reset:
                    # Do NOT call aclose() here as it might try to use the wrong loop
                    # Just abandon the reference and let GC handle it
                    self.client = None
            except Exception:
                # If verification fails, reset
                self.client = None

        if self.client is None:
            # Ensure config is clean for redis-py
            clean_config = {
                k: v
                for k, v in self.config.items()
                if k not in ["algorithm", "key_prefix"]
            }

            # Route BOTH the url and host/port paths through init_client so a
            # subclass (e.g. an async cluster client) can override one method.
            self._clean_config = clean_config
            self.init_client()

            # Load scripts
            try:
                self.sliding_window_sha = await self._load_script(
                    self.client, RedisBackend.SLIDING_WINDOW_SCRIPT
                )
                self.fixed_window_sha = await self._load_script(
                    self.client, RedisBackend.FIXED_WINDOW_SCRIPT
                )
            except Exception:
                # Handle connection error during init
                pass  # nosec B110 - intentional resilient error handling

        return self.client

    def init_client(self) -> None:
        """Initialize the async Redis client (url or host/port)."""
        from redis import asyncio

        if self.url:
            self.client = asyncio.from_url(self.url, **self._clean_config)
        else:
            self.client = asyncio.Redis(**self._clean_config)

    async def _load_script(self, client, script_content: str) -> str:
        """Load Lua script into Redis."""
        return await client.script_load(format_lua_script(script_content))

    async def aincr(self, key: str, period: int) -> int:
        """Async increment."""
        return await self._acount(key, period, _NO_LIMIT, 1)

    async def ahit(self, key: str, period: int, limit: int, cost: int = 1) -> HitResult:
        """Record ``cost`` only if it fits under ``limit`` (see BaseBackend.hit)."""
        if type(self).aincr is not AsyncRedisBackend.aincr:
            # A subclass that overrides aincr() only: use it, as before.
            return await _alegacy_hit(self, key, period, limit, cost)
        count = await self._acount(key, period, limit, cost)
        return HitResult(count <= limit, count, max(0, limit - count))

    def hit(self, key: str, period: int, limit: int, cost: int = 1) -> HitResult:
        """Sync wrapper for ahit to support sync views."""
        from asgiref.sync import async_to_sync

        return async_to_sync(self.ahit)(key, period, limit, cost)

    async def _acount(self, key: str, period: int, limit: int, cost: int) -> int:
        """Run the window script; see RedisBackend.SLIDING_WINDOW_SCRIPT."""
        try:
            # Check Circuit Breaker
            if self._circuit_breaker:
                self._circuit_breaker._check_reset_timeout()
                if not self._circuit_breaker.is_allowed():
                    self._circuit_breaker._stats.record_failure()
                    raise CircuitBreakerError("Circuit breaker is open")

            client = await self._get_client()
            normalized_key = normalize_key(key, self.key_prefix)
            now = get_current_timestamp()

            if self.algorithm == "sliding_window":
                sha_attr = "sliding_window_sha"
                script = RedisBackend.SLIDING_WINDOW_SCRIPT
                eval_key = normalized_key
            elif self.algorithm == "sliding_window_counter":
                sha_attr = "window_counter_sha"
                script = RedisBackend.WINDOW_COUNTER_SCRIPT
                eval_key = f"{normalized_key}:window_counter"
            else:
                sha_attr = "fixed_window_sha"
                script = RedisBackend.FIXED_WINDOW_SCRIPT
                # Append the clock-aligned time-bucket suffix, exactly like the
                # sync RedisBackend._incr_unsafe does, so async fixed-window keys
                # rotate at the same wall-clock boundaries as sync ones (without
                # this, async windows never clock-align and diverge from sync).
                eval_key = normalized_key + get_time_bucket_key_suffix(period)

            sha = getattr(self, sha_attr)
            if not sha:
                sha = await self._load_script(client, script)
                setattr(self, sha_attr, sha)
            args = (eval_key, period, limit, now, cost, uuid.uuid4().hex)
            try:
                res = await client.evalsha(sha, 1, *args)
            except redis.exceptions.NoScriptError:
                # Script evicted (Redis restart). Reload and retry.
                log_backend_operation(
                    "async_reload_script",
                    "Reloading Lua script after NoScriptError",
                    level="warning",
                    script=sha_attr,
                )
                new_sha = await self._load_script(client, script)
                setattr(self, sha_attr, new_sha)
                res = await client.evalsha(new_sha, 1, *args)

            # Report Success
            if self._circuit_breaker:
                self._circuit_breaker.report_success()

            return res

        except Exception as e:
            # Report Failure to Circuit Breaker (if not already Open)
            if self._circuit_breaker and not isinstance(e, CircuitBreakerError):
                try:
                    self._circuit_breaker.report_failure()
                except Exception:
                    # Ignore errors during failure reporting to prevent masking original error
                    pass  # nosec B110 - intentional resilient error handling

            # Critical: Invalidate client on error to prevent sticky broken sockets/loops
            self.client = None

            extra = {}
            if isinstance(e, CircuitBreakerError):
                extra["circuit_breaker_open"] = True

            log_backend_operation(
                "async_incr_error", str(e), level="error", extra=extra
            )

            if self.fail_open:
                return 0  # Allow
            return 999999  # Block

    async def aleaky_bucket_check(
        self,
        key: str,
        bucket_capacity: int,
        leak_rate: float,
        request_cost: int,
    ) -> Tuple[bool, Dict[str, Any]]:
        """Async-native atomic leaky bucket check (mirrors the sync backend).

        Uses the same Lua script as :class:`RedisBackend`, evaluated on the async
        client, so the dedicated async backend has true atomic leaky-bucket
        semantics instead of a non-atomic fallback. Returns
        ``(is_allowed, metadata)``.
        """
        client = await self._get_client()
        normalized_key = normalize_key(f"{key}:leaky_bucket", self.key_prefix)
        now = get_current_timestamp()
        args = (normalized_key, bucket_capacity, leak_rate, request_cost, now)

        sha = self.leaky_bucket_sha or await self._load_script(
            client, RedisBackend.LEAKY_BUCKET_SCRIPT
        )
        self.leaky_bucket_sha = sha
        try:
            res = await client.evalsha(sha, 1, *args)
        except redis.exceptions.NoScriptError:
            sha = await self._load_script(client, RedisBackend.LEAKY_BUCKET_SCRIPT)
            self.leaky_bucket_sha = sha
            res = await client.evalsha(sha, 1, *args)

        is_allowed = bool(res[0])
        bucket_level = float(res[1]) / 1000.0
        tus_raw = float(res[2])
        time_until_space = float("inf") if tus_raw < 0 else tus_raw / 1000.0
        return is_allowed, {
            "bucket_level": bucket_level,
            "bucket_capacity": bucket_capacity,
            "leak_rate": leak_rate,
            "request_cost": request_cost,
            "space_remaining": max(0.0, bucket_capacity - bucket_level),
            "time_until_space": time_until_space,
        }

    async def aleaky_bucket_info(
        self, key: str, bucket_capacity: int, leak_rate: float
    ) -> Dict[str, Any]:
        """Inspect async leaky bucket state without adding to it."""
        client = await self._get_client()
        normalized_key = normalize_key(f"{key}:leaky_bucket", self.key_prefix)
        now = get_current_timestamp()
        args = (normalized_key, leak_rate, now)

        sha = self.leaky_bucket_info_sha or await self._load_script(
            client, RedisBackend.LEAKY_BUCKET_INFO_SCRIPT
        )
        self.leaky_bucket_info_sha = sha
        try:
            res = await client.evalsha(sha, 1, *args)
        except redis.exceptions.NoScriptError:
            sha = await self._load_script(client, RedisBackend.LEAKY_BUCKET_INFO_SCRIPT)
            self.leaky_bucket_info_sha = sha
            res = await client.evalsha(sha, 1, *args)

        bucket_level = float(res[0]) / 1000.0
        last_leak = float(res[1]) / 1000.0
        return {
            "bucket_level": bucket_level,
            "bucket_capacity": bucket_capacity,
            "leak_rate": leak_rate,
            "space_remaining": max(0.0, bucket_capacity - bucket_level),
            "time_to_empty": (
                bucket_level / leak_rate if leak_rate > 0 else float("inf")
            ),
            "last_leak": last_leak,
        }

    window_counter_sha = ""

    async def _aeval(self, script: str, *args: Any) -> Any:
        """Run a single-key script by its SHA, which Redis caches."""
        client = await self._get_client()
        script = format_lua_script(script)
        digest = hashlib.sha1(script.encode(), usedforsecurity=False).hexdigest()
        try:
            return await client.evalsha(digest, 1, *args)
        except redis.exceptions.NoScriptError:
            return await client.eval(script, 1, *args)

    async def atoken_bucket_check(
        self,
        key: str,
        bucket_size: int,
        refill_rate: float,
        initial_tokens: int,
        tokens_requested: int,
    ) -> Tuple[bool, Dict[str, Any]]:
        """Async token bucket check, on the bucket RedisBackend uses."""
        try:
            result = await self._aeval(
                RedisBackend.TOKEN_BUCKET_SCRIPT,
                normalize_key(f"{key}:token_bucket", self.key_prefix),
                bucket_size,
                refill_rate,
                initial_tokens,
                tokens_requested,
                get_current_timestamp(),
            )
        except Exception as e:
            self.client = None
            # Raises BackendError unless the backend fails open.
            self._handle_backend_error("atoken_bucket_check", key, e)
            return True, format_token_bucket_metadata(
                bucket_size, bucket_size, refill_rate, 0.0, tokens_requested
            )
        return _token_bucket_result(result, tokens_requested)

    async def atoken_bucket_info(
        self, key: str, bucket_size: int, refill_rate: float
    ) -> Dict[str, Any]:
        """The token bucket's state, without consuming tokens."""
        try:
            return _token_bucket_state(
                await self._aeval(
                    RedisBackend.TOKEN_BUCKET_INFO_SCRIPT,
                    normalize_key(f"{key}:token_bucket", self.key_prefix),
                    bucket_size,
                    refill_rate,
                    get_current_timestamp(),
                )
            )
        except Exception as e:
            # As RedisBackend: report a full bucket rather than fail a read.
            self.client = None
            log_backend_operation(
                "async_token_bucket_info_error",
                f"Token bucket info failed for key {key}: {e}",
                level="error",
            )
            return format_token_bucket_metadata(
                bucket_size, bucket_size, refill_rate, 0.0
            )

    # The algorithms, and through them the decorator and the throttles, call
    # the sync names, from a worker thread on async views.

    def token_bucket_check(
        self,
        key: str,
        bucket_size: int,
        refill_rate: float,
        initial_tokens: int,
        tokens_requested: int,
    ) -> Tuple[bool, Dict[str, Any]]:
        """Sync wrapper for atoken_bucket_check."""
        from asgiref.sync import async_to_sync

        return async_to_sync(self.atoken_bucket_check)(
            key, bucket_size, refill_rate, initial_tokens, tokens_requested
        )

    def token_bucket_info(
        self, key: str, bucket_size: int, refill_rate: float
    ) -> Dict[str, Any]:
        """Sync wrapper for atoken_bucket_info."""
        from asgiref.sync import async_to_sync

        return async_to_sync(self.atoken_bucket_info)(key, bucket_size, refill_rate)

    async def arefund(
        self,
        key: str,
        period: int,
        cost: int = 1,
        charged_at: Optional[float] = None,
    ) -> bool:
        """Give back ``cost`` units (see BaseBackend.refund)."""
        try:
            script, args = RedisBackend._refund_call(
                self, key, period, cost, charged_at  # type: ignore[arg-type]
            )
            return int(await self._aeval(script, *args)) > 0
        except Exception as e:
            self.client = None
            # Raises BackendError unless the backend fails open.
            self._handle_backend_error("arefund", key, e)
            return False

    def refund(
        self,
        key: str,
        period: int,
        cost: int = 1,
        charged_at: Optional[float] = None,
    ) -> bool:
        """Sync wrapper for arefund to support sync views."""
        from asgiref.sync import async_to_sync

        return async_to_sync(self.arefund)(key, period, cost, charged_at)

    async def aget_count(self, key: str, period: int = 60) -> int:
        """Async get_count (mirrors the sync backend)."""
        normalized_key = normalize_key(key, self.key_prefix)
        try:
            client = await self._get_client()
            if self.algorithm == "sliding_window":
                window_start = get_current_timestamp() - period
                return int(await client.zcount(normalized_key, window_start, "+inf"))
            if self.algorithm == "sliding_window_counter":
                state = await client.hmget(
                    f"{normalized_key}:window_counter", "i", "c", "p"
                )
                return _window_counter_count(state, period)
            # The key _acount() writes: clock-aligned windows have a suffix.
            count = await client.get(
                normalized_key + get_time_bucket_key_suffix(period)
            )
            return int(count) if count else 0
        except Exception as e:
            self.client = None
            log_backend_operation(
                "async_get_count_error",
                f"Failed to get count for key {key}: {e}",
                level="error",
            )
            # Raises BackendError unless the backend fails open.
            self._handle_backend_error("aget_count", key, e)
            return 0

    async def aget_reset_time(self, key: str) -> Optional[int]:
        """Async get_reset_time (mirrors the sync backend)."""
        try:
            client = await self._get_client()
            normalized_key = normalize_key(key, self.key_prefix)
            if self.algorithm == "sliding_window_counter":
                return _window_counter_reset(
                    await client.hmget(
                        f"{normalized_key}:window_counter", "i", "c", "p", "w"
                    )
                )
            ttl = await client.ttl(normalized_key)
        except Exception as e:
            self.client = None
            log_backend_operation(
                "async_get_reset_time_error",
                f"Failed to get reset time for key {key}: {e}",
                level="error",
            )
            return None
        if ttl <= 0:
            return None
        return int(calculate_expiry(get_current_timestamp(), ttl))

    async def areset(self, key: str) -> None:
        """Async reset: the key, its fixed-window counters and its buckets."""
        normalized_key = normalize_key(key, self.key_prefix)
        try:
            client = await self._get_client()
            keys = [normalized_key]
            async for found in client.scan_iter(match=f"{normalized_key}:*"):
                keys.append(found)
            await client.delete(*keys)
        except Exception as e:
            self.client = None
            log_backend_operation(
                "async_reset_error",
                f"Failed to reset key {key}: {e}",
                level="error",
            )
            # Raises BackendError unless the backend fails open.
            self._handle_backend_error("areset", key, e)

    # Implement abstract methods
    def incr(self, key: str, period: int) -> int:
        """
        Sync wrapper for aincr to support sync views.
        """
        from asgiref.sync import async_to_sync

        return async_to_sync(self.aincr)(key, period)

    def get_count(self, key: str, period: int = 60) -> int:
        raise NotImplementedError("Use aget_count for AsyncRedisBackend")

    def reset(self, key: str) -> None:
        raise NotImplementedError("Use areset for AsyncRedisBackend")

    def get_reset_time(self, key: str) -> Optional[int]:
        raise NotImplementedError("Use aget_reset_time for AsyncRedisBackend")


class RedisClusterBackend(RedisBackend):
    """Redis backend for a Redis Cluster (issue #68).

    Builds on the :meth:`RedisBackend.init_client` seam: the rate-limiting Lua
    scripts are each single-key, so they hash to one slot and run correctly on a
    cluster -- only the client construction differs. Configure it via
    ``RATELIMIT_REDIS`` with either a seed ``host``/``port``, a list of
    ``startup_nodes``, or a ``url``::

        RATELIMIT_BACKEND = "redis_cluster"
        RATELIMIT_REDIS = {
            "startup_nodes": [
                {"host": "10.0.0.1", "port": 7000},
                {"host": "10.0.0.2", "port": 7000},
            ],
            # ...or a single seed node the cluster is discovered from:
            # "host": "10.0.0.1", "port": 7000,
            # ...or a URL:
            # "url": "redis://10.0.0.1:7000/0",
        }

    Requires ``redis>=4.1`` (which bundles ``redis.cluster.RedisCluster``).
    """

    name = "redis_cluster"

    @classmethod
    def _get_or_create_pool(cls, *args: Any, **kwargs: Any) -> Any:
        """No shared pool: a Redis Cluster client owns a pool per node.

        Accepts (and ignores) any args so a ``url`` present in both the
        positional slot and ``RATELIMIT_REDIS`` does not collide.
        """
        return None

    @staticmethod
    def _to_cluster_node(node: Any) -> Any:
        """Coerce a ``{'host','port'}`` dict or ``'host:port'`` string to a node."""
        from redis.cluster import ClusterNode

        if isinstance(node, dict):
            return ClusterNode(node["host"], int(node.get("port", 6379)))
        if isinstance(node, str) and ":" in node:
            host, port = node.rsplit(":", 1)
            return ClusterNode(host, int(port))
        return node

    def init_client(self) -> None:
        """Build a ``RedisCluster`` client from ``RATELIMIT_REDIS``."""
        from redis.cluster import RedisCluster

        cfg = dict(self.config)
        # Cluster mode has no logical DBs and manages its own pools.
        cfg.pop("db", None)
        cfg.pop("connection_pool", None)
        url = cfg.pop("url", None)
        startup_nodes = cfg.pop("startup_nodes", None) or cfg.pop("nodes", None)
        host = cfg.pop("host", "127.0.0.1")
        port = int(cfg.pop("port", 6379))

        if url:
            self.redis = RedisCluster.from_url(url, **cfg)
        elif startup_nodes:
            nodes = [self._to_cluster_node(n) for n in startup_nodes]
            self.redis = RedisCluster(startup_nodes=nodes, **cfg)
        else:
            self.redis = RedisCluster(host=host, port=port, **cfg)
