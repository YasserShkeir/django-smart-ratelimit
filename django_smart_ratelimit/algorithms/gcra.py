"""
GCRA (generic cell rate algorithm).

GCRA stores one timestamp per key: the "theoretical arrival time" (TAT), when
the key will have earned back everything it used. A request is allowed when the
TAT, moved on by the request's cost, is at most ``burst`` requests ahead of now.

That is the token bucket seen from the other side (tokens = burst - (TAT - now)
* rate), so the two always decide alike. What differs is the storage: a single
value, and no write for a rejected request.
"""

from typing import Any, Dict, Optional, Tuple

from .token_bucket import TokenBucketAlgorithm


class GCRAAlgorithm(TokenBucketAlgorithm):
    """
    GCRA, natively on backends with ``gcra_check`` (Redis).

    Other backends run it on their token bucket, with the same decisions.

    Configuration options:
    - burst: Requests that may arrive at once (default: same as limit)
    """

    def __init__(self, config: Optional[Dict[str, Any]] = None):
        """Initialize with ``burst`` as the bucket size."""
        config = dict(config or {})
        burst = config.pop("burst", None)
        if burst is not None:
            config["bucket_size"] = burst
        super().__init__(config)

    def get_info(
        self, _backend: Any, _key: str, _limit: int, _period: int, **_kwargs: Any
    ) -> Dict[str, Any]:
        """Get the current state without using anything."""
        burst = self.bucket_size if self.bucket_size is not None else _limit
        rate = self.refill_rate if self.refill_rate is not None else _limit / _period
        if rate > 0 and burst > 0 and hasattr(_backend, "gcra_check"):
            # A check for nothing changes nothing.
            return _backend.gcra_check(_key, burst, rate, 0)[1]
        return super().get_info(_backend, _key, _limit, _period, **_kwargs)

    def _check(
        self,
        backend: Any,
        key: str,
        bucket_size: int,
        refill_rate: float,
        initial_tokens: int,
        tokens_requested: int,
    ) -> Tuple[bool, Dict[str, Any]]:
        # Without a rate there is no arrival time to compute.
        if refill_rate > 0 and hasattr(backend, "gcra_check"):
            return backend.gcra_check(key, bucket_size, refill_rate, tokens_requested)
        return super()._check(
            backend, key, bucket_size, refill_rate, initial_tokens, tokens_requested
        )
