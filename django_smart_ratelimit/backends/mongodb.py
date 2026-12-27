"""
MongoDB backend for rate limiting using TTL collections.

This backend uses MongoDB with TTL (Time To Live) indexes to implement
rate limiting with automatic cleanup of expired entries.
"""

import logging
import math
import threading
import time
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, List, Optional, Tuple

from django.core.exceptions import ImproperlyConfigured

# No longer used here; still importable from this module for compatibility.
from ..exceptions import BackendError  # noqa: F401
from ..messages import ERROR_BACKEND_UNAVAILABLE  # noqa: F401
from .base import BaseBackend, HitResult
from .utils import (
    format_token_bucket_metadata,
    get_current_datetime,
    get_current_timestamp,
    get_window_times,
)

try:
    import pymongo
    from pymongo import MongoClient
    from pymongo.collection import Collection
    from pymongo.database import Database
    from pymongo.errors import (
        ConnectionFailure,
        DuplicateKeyError,
        ExecutionTimeout,
        OperationFailure,
        ServerSelectionTimeoutError,
        WriteConcernError,
    )
except ImportError:
    pymongo = None
    MongoClient = None
    Collection = None
    Database = None
    ConnectionFailure = None
    DuplicateKeyError = None
    ExecutionTimeout = None
    OperationFailure = None
    ServerSelectionTimeoutError = None
    WriteConcernError = None

logger = logging.getLogger(__name__)

# Used as the limit by calls that always record.
_NO_LIMIT = 2**52


class MongoDBBackend(BaseBackend):
    """
    MongoDB backend implementation using TTL collections.

    This backend uses MongoDB collections with TTL indexes to automatically
    clean up expired rate limit entries. It supports both sliding window
    and fixed window algorithms.
    """

    def __init__(
        self,
        enable_circuit_breaker: bool = True,
        circuit_breaker_config: Optional[Dict[str, Any]] = None,
        fail_open: Optional[bool] = None,
        **kwargs: Any,
    ) -> None:
        """Initialize the MongoDB backend with connection and configuration."""
        # Initialize parent class with circuit breaker
        # TODO(follow-up): the circuit breaker is initialized here but incr(),
        # get_count(), and reset() do not route their MongoDB calls through it,
        # so it currently has no effect. Wire these operations through the
        # circuit breaker in a future release. Left as-is here to avoid a risky
        # behavioral change while shipping the DuplicateKeyError fix.
        super().__init__(enable_circuit_breaker, circuit_breaker_config)

        if pymongo is None:
            raise ImproperlyConfigured(
                "MongoDB backend requires the pymongo package. "
                "Install it with: pip install pymongo"
            )

        # Get MongoDB configuration from settings
        from django_smart_ratelimit.config import get_settings

        settings = get_settings()
        mongo_config = settings.mongodb_config

        # Default configuration
        self.config = {
            "uri": None,  # full connection URI; overrides host/port when set
            "host": "localhost",
            "port": 27017,
            "database": "ratelimit",
            "collection": "rate_limit_entries",
            "counter_collection": "rate_limit_counters",
            "username": None,
            "password": None,  # nosec B105 - config key default, not a secret
            "auth_source": None,
            "replica_set": None,
            "tls": False,
            "tls_ca_file": None,
            "tls_cert_file": None,
            "tls_key_file": None,
            "server_selection_timeout": 5000,  # milliseconds
            "socket_timeout": 5000,  # milliseconds
            "connect_timeout": 5000,  # milliseconds
            "max_pool_size": 50,
            "min_pool_size": 0,
            "max_idle_time": 30000,  # 30 seconds
            "algorithm": "sliding_window",  # or "fixed_window"
            # Keep a key's window in one document, updated atomically.
            "atomic_sliding_window": False,
            **mongo_config,
            **kwargs,
        }

        if fail_open is None:
            self.fail_open = settings.fail_open
        else:
            self.fail_open = fail_open

        # Initialize connection
        self._client = None
        self._db = None
        self._collection = None
        self._counter_collection = None

        # Initialize connection and collections
        self._next_connect_attempt = 0.0
        self._connect_lock = threading.Lock()
        self._connect()
        self._setup_collections()
        if self._collection is None:
            # Failed open at startup: retry on use, spaced out (see
            # _ensure_connected) instead of staying disabled until restart.
            self._next_connect_attempt = time.monotonic() + self.RECONNECT_INTERVAL

    # Seconds between connection attempts while MongoDB was down at startup.
    RECONNECT_INTERVAL = 5.0

    # Seconds the token bucket is left alone after the server rejected its
    # update (MongoDB before 4.2 has no update pipelines): requests are counted
    # in windows meanwhile, without sending an update that would fail again.
    TOKEN_BUCKET_RETRY_INTERVAL = 60.0
    _token_bucket_retry_at = 0.0

    def _ensure_connected(self) -> bool:
        """Connect if the startup connection failed; return whether connected."""
        if self._collection is not None:
            return True
        now = time.monotonic()
        if now < self._next_connect_attempt:
            return False
        with self._connect_lock:
            if self._collection is not None:
                return True
            self._next_connect_attempt = now + self.RECONNECT_INTERVAL
            try:
                self._connect()
                if self._collection is not None:
                    self._setup_collections()
            except Exception as e:  # _connect raises when failing closed
                logger.warning(f"MongoDB still unreachable: {e}")
                self._collection = None
        return self._collection is not None

    def _connect(self) -> None:
        """Establish MongoDB connection."""
        try:
            # Build connection URI
            uri_parts = []

            # Authentication
            if self.config["username"] and self.config["password"]:
                auth_part = f"{self.config['username']}:{self.config['password']}"
                if self.config["auth_source"]:
                    auth_part += f"@{self.config['auth_source']}"
                uri_parts.append(f"mongodb://{auth_part}@")
            else:
                uri_parts.append("mongodb://")

            # Host and port
            uri_parts.append(f"{self.config['host']}:{self.config['port']}")

            # Database
            uri_parts.append(f"/{self.config['database']}")

            # Options
            options = []
            if self.config["replica_set"]:
                options.append(f"replicaSet={self.config['replica_set']}")
            if self.config["tls"]:
                options.append("tls=true")
                if self.config["tls_ca_file"]:
                    options.append(f"tlsCAFile={self.config['tls_ca_file']}")
                if self.config["tls_cert_file"]:
                    options.append(
                        f"tlsCertificateKeyFile={self.config['tls_cert_file']}"
                    )
            if self.config["auth_source"]:
                options.append(f"authSource={self.config['auth_source']}")

            if options:
                uri_parts.append(f"?{'&'.join(options)}")

            uri = "".join(uri_parts)

            # An explicit full connection URI takes precedence over the
            # host/port/options assembled above. Previously a configured ``uri``
            # was silently ignored and the backend connected to host/port
            # (defaulting to localhost), so production deployments using ``uri``
            # silently talked to the wrong server.
            if self.config.get("uri"):
                uri = self.config["uri"]

            # Create client with connection options
            # Use w=1 for standalone MongoDB, w="majority" for replica sets
            # This is configurable via write_concern setting
            write_concern = self.config.get("write_concern", 1)
            self._client = MongoClient(
                uri,
                serverSelectionTimeoutMS=self.config["server_selection_timeout"],
                socketTimeoutMS=self.config["socket_timeout"],
                connectTimeoutMS=self.config["connect_timeout"],
                maxPoolSize=self.config["max_pool_size"],
                minPoolSize=self.config["min_pool_size"],
                maxIdleTimeMS=self.config["max_idle_time"],
                w=write_concern,
                journal=self.config.get("journal", True),
            )

            # Test connection
            if self._client is None:
                raise ImproperlyConfigured("MongoDB client not initialized")
            self._client.admin.command("ping")

            # Get database and collections
            self._db = self._client[self.config["database"]]
            self._collection = self._db[self.config["collection"]]
            self._counter_collection = self._db[self.config["counter_collection"]]

            logger.info(
                f"Connected to MongoDB at {self.config['host']}:{self.config['port']}"
            )

        except Exception as e:
            logger.error(f"Failed to connect to MongoDB: {e}")
            if self.fail_open:
                self._client = None
                return
            raise ImproperlyConfigured(f"Cannot connect to MongoDB: {e}")

    def _setup_collections(self) -> None:
        """Set up MongoDB collections with appropriate indexes."""
        if self._collection is None or self._counter_collection is None:
            if self.fail_open:
                return
            raise ImproperlyConfigured("MongoDB collections not initialized")

        try:
            # Create TTL index for automatic cleanup of expired entries
            self._collection.create_index(
                [("expires_at", pymongo.ASCENDING)],
                expireAfterSeconds=0,  # TTL based on the expires_at field value
                name="ttl_index",
                background=True,
            )

            # Create compound index for efficient querying
            self._collection.create_index(
                [("key", pymongo.ASCENDING), ("timestamp", pymongo.DESCENDING)],
                name="key_timestamp_index",
                background=True,
            )

            # Create index for counter collection
            self._counter_collection.create_index(
                [("key", pymongo.ASCENDING), ("window_start", pymongo.ASCENDING)],
                name="counter_key_window_index",
                unique=True,
                background=True,
            )

            # Create TTL index for counter collection
            self._counter_collection.create_index(
                [("expires_at", pymongo.ASCENDING)],
                expireAfterSeconds=0,
                name="counter_ttl_index",
                background=True,
            )

            logger.info("MongoDB collections and indexes created successfully")

        except OperationFailure as e:
            logger.error(f"Failed to create MongoDB indexes: {e}")
            raise ImproperlyConfigured(f"Cannot create MongoDB indexes: {e}")

    def _incr_sliding_window(self, key: str, period: int) -> int:
        """Increment counter for sliding window algorithm."""
        return self._hit_sliding_window(key, period, None, 1)[1]

    def _hit_sliding_window(
        self, key: str, period: int, limit: Optional[int], cost: int
    ) -> Tuple[bool, int]:
        """Add ``cost`` entries unless that would pass ``limit``.

        Returns ``(recorded, count)``; ``limit=None`` always records. The
        entries are inserted, then removed again when the count is over the
        limit (issue #99: rejected requests used to stay recorded).

        The ``insert_one`` + ``count_documents`` pair below is intentionally
        non-atomic. Concurrent hits can interleave between the insert and the
        count, so a caller may observe a count that excludes an in-flight
        sibling insert (a transient under-count under high contention).

        Making insert-and-count a single atomic operation requires a multi-
        document transaction, which MongoDB only supports on a replica set (or
        sharded cluster) -- it is unavailable on a standalone ``mongod``, which
        is the topology the test suite and many small deployments run against.
        We therefore keep the two-step form so the backend works on standalone
        servers; the resulting under-count is bounded by concurrency and
        self-corrects on the next request. Deployments that need exact counts
        under heavy concurrency can set ``atomic_sliding_window``, which needs
        no replica set (see :meth:`_hit_atomic_window`).
        """
        if not self._ensure_connected():
            raise ImproperlyConfigured("MongoDB collection not initialized")
        if self.config["atomic_sliding_window"]:
            return self._hit_atomic_window(key, period, limit, cost)

        now = get_current_datetime()
        expires_at = now + timedelta(seconds=period)
        window_start = now - timedelta(seconds=period)

        # Insert new entries
        entries = [
            {
                "key": key,
                "timestamp": now,
                "expires_at": expires_at,
                "algorithm": "sliding_window",
            }
            for _ in range(cost)
        ]

        try:
            inserted = self._collection.insert_many(entries).inserted_ids
        except OperationFailure as e:
            logger.error(f"Failed to insert rate limit entry: {e}")
            raise

        # Count entries in the current window
        count = self._collection.count_documents(
            {"key": key, "timestamp": {"$gte": window_start}}
        )
        if limit is not None and count > limit:
            self._collection.delete_many({"_id": {"$in": inserted}})
            return False, count

        return True, count

    def _hit_atomic_window(
        self, key: str, period: int, limit: Optional[int], cost: int
    ) -> Tuple[bool, int]:
        """The sliding window in one document: atomic on a standalone server.

        The document holds the timestamps of the admitted requests, so it is
        rewritten on each hit and grows with the limit (about 11 bytes a
        request). Update pipelines need MongoDB 4.2 or later.
        """
        now = get_current_timestamp()
        room = _NO_LIMIT if limit is None else limit
        update = [
            {
                "$set": {
                    "hits": {
                        "$filter": {
                            "input": {"$ifNull": ["$hits", []]},
                            "cond": {"$gt": ["$$this", now - period]},
                        }
                    }
                }
            },
            {"$set": {"count": {"$add": [{"$size": "$hits"}, cost]}}},
            {
                "$set": {
                    "allowed": {"$lte": ["$count", room]},
                    "hits": {
                        "$cond": [
                            {"$lte": ["$count", room]},
                            {"$concatArrays": ["$hits", [now] * cost]},
                            "$hits",
                        ]
                    },
                    "period": period,
                    "expires_at": get_current_datetime() + timedelta(seconds=period),
                }
            },
        ]
        for attempt in range(3):
            try:
                doc = self._counter_collection.find_one_and_update(
                    {"key": f"{key}:sliding_window"},
                    update,
                    projection={"allowed": 1, "count": 1},
                    upsert=True,
                    return_document=pymongo.ReturnDocument.AFTER,
                )
                break
            except DuplicateKeyError:
                # A concurrent first request created the document; use it.
                if attempt == 2:
                    raise
        return bool(doc["allowed"]), int(doc["count"])

    def _atomic_window_hits(self, key: str, period: Optional[int] = None) -> List:
        """The live timestamps of the one-document window, oldest first."""
        doc = self._counter_collection.find_one({"key": f"{key}:sliding_window"})
        if not doc:
            return []
        since = get_current_timestamp() - (period or doc["period"])
        return [hit for hit in doc["hits"] if hit > since]

    def refund(
        self,
        key: str,
        period: int,
        cost: int = 1,
        charged_at: Optional[float] = None,
    ) -> bool:
        """Give back ``cost`` units (see BaseBackend.refund)."""
        now = get_current_timestamp()
        charged_at = now if charged_at is None else charged_at
        try:
            if not self._ensure_connected():
                raise ImproperlyConfigured("MongoDB backend not properly initialized")
            if self.config["algorithm"] == "fixed_window":
                window_start, _ = get_window_times(period, align_to_clock=True)
                if charged_at < window_start.timestamp():
                    return False
                result = self._counter_collection.update_one(
                    {"key": key, "window_start": window_start, "count": {"$gte": cost}},
                    {"$inc": {"count": -cost}},
                )
                return result.modified_count > 0
            if self.config["atomic_sliding_window"]:
                return self._refund_atomic_window(key, period, cost, charged_at)
            charged = datetime.fromtimestamp(charged_at, tz=timezone.utc)
            entries = self._collection.find(
                {
                    "key": key,
                    "timestamp": {
                        "$gte": get_current_datetime() - timedelta(seconds=period),
                        "$lte": charged,
                    },
                },
                {"_id": 1},
            )
            ids = [
                entry["_id"]
                for entry in entries.sort("timestamp", pymongo.DESCENDING).limit(cost)
            ]
            return self._collection.delete_many({"_id": {"$in": ids}}).deleted_count > 0
        except Exception as e:
            logger.error(f"Error refunding key {key}: {e}")
            # Raises BackendError unless the backend fails open.
            self._handle_backend_error("refund", key, e)
            return False

    def _refund_atomic_window(
        self, key: str, period: int, cost: int, charged_at: float
    ) -> bool:
        """Drop the ``cost`` latest timestamps up to ``charged_at``."""
        since = get_current_timestamp() - period

        def pick(condition: Dict[str, Any]) -> Dict[str, Any]:
            return {"$filter": {"input": "$hits", "cond": condition}}

        before = pick(
            {"$and": [{"$gt": ["$$this", since]}, {"$lte": ["$$this", charged_at]}]}
        )
        keep = {"$max": [0, {"$subtract": [{"$size": "$_before"}, cost]}]}
        doc = self._counter_collection.find_one_and_update(
            {"key": f"{key}:sliding_window"},
            [
                {
                    "$set": {
                        "_before": before,
                        "_after": pick({"$gt": ["$$this", charged_at]}),
                    }
                },
                {
                    "$set": {
                        "refunded": {"$subtract": [{"$size": "$_before"}, keep]},
                        "hits": {
                            "$concatArrays": [
                                {
                                    "$cond": [
                                        {"$gt": [keep, 0]},
                                        {"$slice": ["$_before", {"$max": [1, keep]}]},
                                        [],
                                    ]
                                },
                                "$_after",
                            ]
                        },
                    }
                },
                {"$unset": ["_before", "_after"]},
            ],
            projection={"refunded": 1},
            return_document=pymongo.ReturnDocument.AFTER,
        )
        return bool(doc and doc["refunded"] > 0)

    def _incr_fixed_window(self, key: str, period: int) -> int:
        """Increment counter for fixed window algorithm."""
        return self._hit_fixed_window(key, period, None, 1)[1]

    def _hit_fixed_window(
        self, key: str, period: int, limit: Optional[int], cost: int
    ) -> Tuple[bool, int]:
        """Add ``cost`` to the window's counter unless it would pass ``limit``.

        Returns ``(recorded, count)``. The counter is incremented, then
        decremented again when over the limit.
        """
        if self._counter_collection is None:
            raise ImproperlyConfigured("MongoDB counter collection not initialized")

        # Force clock alignment for the fixed-window COUNTER. This counter doc is
        # keyed on (key, window_start), so every request in a window must compute
        # the SAME window_start to share one document. With align_to_clock=False,
        # get_window_times() returns window_start=now() at microsecond precision —
        # a fresh value on every call — so the upsert filter never matches an
        # existing doc, a new count=1 document is inserted per request, and the
        # limit is never enforced (it also grows the collection unbounded). A
        # clock-aligned window_start is stable within the window, giving correct
        # fixed-window semantics; this matches the database backend, which also
        # always clock-aligns its fixed-window counter.
        window_start, window_end = get_window_times(period, align_to_clock=True)
        expires_at = window_end + timedelta(seconds=60)  # Keep for a bit longer

        # Use upsert to atomically increment or create counter.
        #
        # Concurrent first hits can race: two upserts may both fail to match an
        # existing document and attempt to insert, but the unique index on
        # (key, window_start) lets only one succeed. The loser raises
        # DuplicateKeyError. Retry so the next attempt finds the now-existing
        # document and increments it instead of bubbling up a 500.
        max_attempts = 3
        for attempt in range(max_attempts):
            try:
                result = self._counter_collection.find_one_and_update(
                    {
                        "key": key,
                        "window_start": window_start,
                        "window_end": window_end,
                    },
                    {
                        "$inc": {"count": cost},
                        "$set": {"expires_at": expires_at},
                        "$setOnInsert": {
                            "key": key,
                            "window_start": window_start,
                            "window_end": window_end,
                            "algorithm": "fixed_window",
                        },
                    },
                    upsert=True,
                    return_document=pymongo.ReturnDocument.AFTER,
                )
                count = result["count"] if result else cost
                if limit is not None and count > limit:
                    # A rejected request is not counted (issue #99).
                    if result:
                        self._counter_collection.update_one(
                            {"_id": result["_id"]}, {"$inc": {"count": -cost}}
                        )
                    return False, count
                return True, count
            except DuplicateKeyError:
                # Another concurrent first hit won the insert race. On the last
                # attempt, re-raise so the caller's error handling sees it
                # rather than silently returning a stale count.
                if attempt == max_attempts - 1:
                    raise
                continue

        # Unreachable: the loop either returns or raises on the final attempt.
        return True, cost

    def incr(self, key: str, period: int) -> int:
        """
        Increment the counter for the given key within the time period.

        Args:
            key: The rate limit key
            period: Time period in seconds

        Returns:
            Current count after increment
        """
        try:
            if not self._ensure_connected():
                raise ImproperlyConfigured("MongoDB backend not properly initialized")

            if self.config["algorithm"] == "fixed_window":
                return self._incr_fixed_window(key, period)
            else:
                return self._incr_sliding_window(key, period)
        except Exception as e:
            logger.error(f"Error incrementing counter for key {key}: {e}")
            # Raises BackendError unless the backend fails open.
            self._handle_backend_error("incr", key, e)
            return 0

    def hit(self, key: str, period: int, limit: int, cost: int = 1) -> HitResult:
        """Record ``cost`` only if it fits under ``limit`` (see BaseBackend.hit).

        As with incr(), concurrent requests on a standalone server can be
        slightly over- or under-counted (no multi-document transactions).
        """
        if self._incr_overridden(MongoDBBackend):
            return super().hit(key, period, limit, cost)
        try:
            if not self._ensure_connected():
                raise ImproperlyConfigured("MongoDB backend not properly initialized")
            if self.config["algorithm"] == "fixed_window":
                allowed, count = self._hit_fixed_window(key, period, limit, cost)
            else:
                allowed, count = self._hit_sliding_window(key, period, limit, cost)
        except Exception as e:
            logger.error(f"Error recording a hit for key {key}: {e}")
            # Raises BackendError unless the backend fails open.
            self._handle_backend_error("hit", key, e)
            return HitResult(True, 0, limit)
        return HitResult(allowed, count, max(0, limit - count))

    def token_bucket_check(
        self,
        key: str,
        bucket_size: int,
        refill_rate: float,
        initial_tokens: int,
        tokens_requested: int,
    ) -> Tuple[bool, Dict[str, Any]]:
        """Atomic token bucket check: one update-with-pipeline per request.

        The bucket is a document in the counter collection, whose TTL index
        drops an idle one. Needs MongoDB 4.2 or later: a server that rejects
        the update raises NotImplementedError, so the caller counts in windows
        (as before 4.15) instead of applying ``fail_open``.
        """
        if bucket_size <= 0:
            return False, format_token_bucket_metadata(
                0, bucket_size, refill_rate, float("inf"), tokens_requested
            )
        if time.monotonic() < self._token_bucket_retry_at:
            raise NotImplementedError(
                "MongoDB rejected the token bucket update (needs MongoDB 4.2+)"
            )
        now = get_current_timestamp()
        idle_ttl = (
            math.ceil(bucket_size / refill_rate) + 60 if refill_rate > 0 else 3600
        )
        elapsed = {
            "$max": [0, {"$subtract": [now, {"$ifNull": ["$last_refill", now]}]}]
        }
        refilled = {
            "$min": [
                bucket_size,
                {
                    "$add": [
                        {"$ifNull": ["$tokens", initial_tokens]},
                        {"$multiply": [elapsed, refill_rate]},
                    ]
                },
            ]
        }
        update = [
            {"$set": {"_refilled": refilled}},
            {"$set": {"allowed": {"$gte": ["$_refilled", tokens_requested]}}},
            {
                "$set": {
                    "tokens": {
                        "$cond": [
                            "$allowed",
                            {"$subtract": ["$_refilled", tokens_requested]},
                            "$_refilled",
                        ]
                    },
                    "last_refill": now,
                    "expires_at": get_current_datetime() + timedelta(seconds=idle_ttl),
                }
            },
            {"$unset": "_refilled"},
        ]
        try:
            if not self._ensure_connected():
                raise ImproperlyConfigured("MongoDB backend not properly initialized")
            for attempt in range(2):
                try:
                    doc = self._counter_collection.find_one_and_update(
                        {"key": f"{key}:token_bucket"},
                        update,
                        upsert=True,
                        return_document=pymongo.ReturnDocument.AFTER,
                    )
                    break
                except DuplicateKeyError:
                    # A concurrent first request created the bucket; use it.
                    if attempt:
                        raise
        except (DuplicateKeyError, WriteConcernError, ExecutionTimeout) as e:
            # The server ran the update (or timed out on it): a backend error.
            logger.error(f"Error in token bucket check for key {key}: {e}")
            return self._token_bucket_failed(
                key, e, bucket_size, refill_rate, tokens_requested
            )
        except OperationFailure as e:
            # The server refused the update itself, e.g. MongoDB before 4.2,
            # which has no update pipelines.
            self._token_bucket_retry_at = (
                time.monotonic() + self.TOKEN_BUCKET_RETRY_INTERVAL
            )
            logger.warning(
                "MongoDB refused the token bucket update: %s. (Its update "
                "pipeline needs MongoDB 4.2 or later.) token_bucket counts in "
                "windows on this backend; trying again in %d seconds.",
                e,
                self.TOKEN_BUCKET_RETRY_INTERVAL,
            )
            raise NotImplementedError(
                "MongoDB rejected the token bucket update (needs MongoDB 4.2+)"
            ) from e
        except Exception as e:
            logger.error(f"Error in token bucket check for key {key}: {e}")
            return self._token_bucket_failed(
                key, e, bucket_size, refill_rate, tokens_requested
            )

        allowed = bool(doc["allowed"])
        tokens = doc["tokens"]
        if refill_rate <= 0:
            time_to_refill = 0.0 if allowed else float("inf")
        elif allowed:
            time_to_refill = (bucket_size - tokens) / refill_rate
        else:
            time_to_refill = (tokens_requested - tokens) / refill_rate
        return allowed, format_token_bucket_metadata(
            tokens, bucket_size, refill_rate, time_to_refill, tokens_requested
        )

    def _token_bucket_failed(
        self,
        key: str,
        error: Exception,
        bucket_size: int,
        refill_rate: float,
        tokens_requested: int,
    ) -> Tuple[bool, Dict[str, Any]]:
        """Fail open with a full bucket, as Redis does, or raise BackendError."""
        allowed, _ = self._handle_backend_error("token_bucket_check", key, error)
        return allowed, format_token_bucket_metadata(
            bucket_size, bucket_size, refill_rate, 0.0, tokens_requested
        )

    def token_bucket_info(
        self, key: str, bucket_size: int, refill_rate: float
    ) -> Dict[str, Any]:
        """The token bucket's state, without consuming tokens (one read)."""
        if time.monotonic() < self._token_bucket_retry_at:
            # The server refused the bucket update: it is counting in windows.
            raise NotImplementedError(
                "MongoDB rejected the token bucket update (needs MongoDB 4.2+)"
            )
        now = get_current_timestamp()
        tokens: float = bucket_size
        last_refill = now
        try:
            if self._ensure_connected():
                doc = self._counter_collection.find_one(
                    {"key": f"{key}:token_bucket"},
                    {"_id": 0, "tokens": 1, "last_refill": 1},
                )
                if doc and "tokens" in doc:
                    last_refill = doc["last_refill"]
                    elapsed = max(0.0, now - last_refill)
                    tokens = min(bucket_size, doc["tokens"] + elapsed * refill_rate)
        except Exception as e:
            # As on Redis: report a full bucket rather than fail a read.
            logger.error(f"Error reading the token bucket for key {key}: {e}")
            tokens, last_refill = bucket_size, now
        time_to_refill = (
            max(0.0, (bucket_size - tokens) / refill_rate) if refill_rate > 0 else 0.0
        )
        return format_token_bucket_metadata(
            tokens, bucket_size, refill_rate, time_to_refill, last_refill=last_refill
        )

    def get_count(self, key: str, period: int = 60) -> int:
        """
        Get the current count for the given key.

        Args:
            key: The rate limit key
            period: Time period in seconds (default: 60)

        Returns:
            Current count (0 if key doesn't exist)
        """
        if not self._ensure_connected():
            return 0

        try:
            if self.config["algorithm"] == "fixed_window":
                # For fixed window, get the current window counter
                now = get_current_datetime()
                # Find the most recent counter for this key
                counter = self._counter_collection.find_one(
                    {"key": key}, sort=[("window_start", pymongo.DESCENDING)]
                )

                if counter and self._ensure_utc_aware(counter["window_end"]) > now:
                    return counter["count"]
                return 0
            elif self.config["atomic_sliding_window"]:
                return len(self._atomic_window_hits(key, period))
            else:
                # For sliding window, count recent entries
                window_start = get_current_datetime() - timedelta(seconds=period)
                return self._collection.count_documents(
                    {"key": key, "timestamp": {"$gte": window_start}}
                )
        except Exception as e:
            logger.error(f"Error getting count for key {key}: {e}")
            # Raises BackendError unless the backend fails open.
            self._handle_backend_error("get_count", key, e)
            return 0

    def get_reset_time(self, key: str) -> Optional[int]:
        """
        Get the timestamp when the key will reset.

        Args:
            key: The rate limit key

        Returns:
            Unix timestamp when key expires, or None if key doesn't exist
        """
        if not self._ensure_connected():
            return None

        try:
            if self.config["algorithm"] == "fixed_window":
                # For fixed window, get the window end time
                counter = self._counter_collection.find_one(
                    {"key": key}, sort=[("window_start", pymongo.DESCENDING)]
                )

                if (
                    counter
                    and self._ensure_utc_aware(counter["window_end"])
                    > get_current_datetime()
                ):
                    # PyMongo returns naive (UTC) datetimes; make them UTC-aware
                    # before .timestamp() so the epoch is correct on hosts whose
                    # local timezone is not UTC.
                    return int(
                        self._ensure_utc_aware(counter["window_end"]).timestamp()
                    )
                return None
            elif self.config["atomic_sliding_window"]:
                hits = self._atomic_window_hits(key)
                if not hits:
                    return None
                doc = self._counter_collection.find_one(
                    {"key": f"{key}:sliding_window"}, {"period": 1}
                )
                return int(hits[0] + doc["period"]) if doc else None
            else:
                # For sliding window, find the earliest expiry still ahead (an
                # expired entry the TTL index has not removed yet hid it).
                entry = self._collection.find_one(
                    {"key": key, "expires_at": {"$gt": get_current_datetime()}},
                    sort=[("expires_at", pymongo.ASCENDING)],
                )

                if (
                    entry
                    and self._ensure_utc_aware(entry["expires_at"])
                    > get_current_datetime()
                ):
                    return int(self._ensure_utc_aware(entry["expires_at"]).timestamp())
                return None
        except Exception as e:
            logger.error(f"Error getting reset time for key {key}: {e}")
            return None

    def reset(self, key: str) -> None:
        """
        Reset the counter for the given key.

        Args:
            key: The rate limit key to reset
        """
        if not self._ensure_connected() or self._counter_collection is None:
            return

        try:
            # Remove all entries for this key
            self._collection.delete_many({"key": key})

            # Remove counters (and the token bucket) for this key
            self._counter_collection.delete_many(
                {"key": {"$in": [key, f"{key}:token_bucket", f"{key}:sliding_window"]}}
            )

            logger.debug(f"Reset rate limit for key: {key}")
        except Exception as e:
            logger.error(f"Error resetting key {key}: {e}")
            # Raises BackendError unless the backend fails open.
            self._handle_backend_error("reset", key, e)

    def health_check(self) -> Dict[str, Any]:
        """
        Check if the MongoDB backend is healthy.

        Returns:
            Dictionary with health status information
        """
        start_time = get_current_timestamp()
        try:
            if self._client is None:
                return {
                    "status": "unhealthy",
                    "error": "Client not initialized",
                    "response_time": 0.0,
                }

            # Test connection with a simple ping
            self._client.admin.command("ping")

            response_time = get_current_timestamp() - start_time

            return {
                "status": "healthy",
                "response_time": response_time,
                "algorithm": self.config["algorithm"],
            }
        except Exception as e:
            logger.error(f"MongoDB health check failed: {e}")
            return {
                "status": "unhealthy",
                "error": str(e),
                "response_time": get_current_timestamp() - start_time,
            }

    def get_stats(self) -> Dict[str, Any]:
        """
        Get statistics about the MongoDB backend.

        Returns:
            Dictionary containing backend statistics
        """
        stats = {
            "backend_type": "mongodb",
            "algorithm": self.config["algorithm"],
            "connected": self.health_check(),
            "database": self.config["database"],
            "collection": self.config["collection"],
        }

        try:
            if self._db is not None:
                # Get collection stats
                collection_stats = self._db.command(
                    "collStats", self.config["collection"]
                )
                stats.update(
                    {
                        "total_documents": collection_stats.get("count", 0),
                        "total_size": collection_stats.get("size", 0),
                        "average_document_size": collection_stats.get("avgObjSize", 0),
                    }
                )
        except Exception as e:
            logger.error(f"Error getting MongoDB stats: {e}")

        return stats

    def close(self) -> None:
        """Close the MongoDB connection."""
        if self._client is not None:
            self._client.close()
            self._client = None
            self._db = None
            self._collection = None
            self._counter_collection = None
            logger.info("MongoDB connection closed")

    def __del__(self) -> None:
        """Ensure connection is closed when backend is destroyed."""
        try:
            self.close()
        except (AttributeError, ImportError):
            # Object may not be fully initialized or Python is shutting down
            pass

    def _ensure_utc_aware(self, dt: datetime) -> datetime:
        """Ensure datetime is UTC-aware for comparison with stored values."""
        if dt.tzinfo is None:
            # Naive datetime, assume it's UTC
            return dt.replace(tzinfo=timezone.utc)
        return dt
