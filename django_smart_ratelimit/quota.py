"""Quota management: cumulative, long-horizon usage limits.

Unlike rate limiting (requests per short window), a *quota* tracks total usage
over a long period that resets on a calendar boundary, e.g. "10,000 requests per
month per API key". Usage is stored in the :class:`Quota` model (so it survives
restarts and is visible in the admin), making the database the natural backing
store.

Usage::

    from django_smart_ratelimit import quota

    @quota(key="user", limit=10000, period="month")
    def api_view(request):
        ...

Periods: ``"day"``, ``"week"`` (Monday-aligned), ``"month"``, ``"year"`` (all
calendar-aligned), or ``"<N>d"`` / an int for a rolling N-day window from the
period start. Requires ``django_smart_ratelimit`` in ``INSTALLED_APPS`` and the
migrations applied.
"""

import functools
import logging
import math
from datetime import datetime, timedelta
from typing import Any, Callable, Dict, Optional, Tuple, Union

from asgiref.sync import iscoroutinefunction, sync_to_async

from django.utils import timezone

from .decorator import _create_rate_limit_response, _get_request_from_args
from .key_functions import (
    _await_key,
    _is_async_key,
    _reject_async_key_on_sync_view,
    generate_key,
)

logger = logging.getLogger(__name__)

_OVER_QUOTA_MESSAGE = "Quota exceeded. Try again after it resets."


def _add_month(dt: datetime) -> datetime:
    """Return ``dt`` advanced by one calendar month (day pinned to 1)."""
    year, month = dt.year + (dt.month // 12), (dt.month % 12) + 1
    return dt.replace(year=year, month=month, day=1)


def _period_bounds(period: Union[str, int], now: datetime) -> Tuple[datetime, datetime]:
    """Return ``(period_start, reset_at)`` for the period containing ``now``.

    Named periods are calendar-aligned; an int or ``"<N>d"`` is a rolling N-day
    window anchored at the start of today.
    """
    local = timezone.localtime(now)
    midnight = local.replace(hour=0, minute=0, second=0, microsecond=0)

    if period == "day":
        return midnight, midnight + timedelta(days=1)
    if period == "week":
        start = midnight - timedelta(days=local.weekday())
        return start, start + timedelta(days=7)
    if period == "month":
        start = midnight.replace(day=1)
        return start, _add_month(start)
    if period == "year":
        start = midnight.replace(month=1, day=1)
        return start, start.replace(year=start.year + 1)

    # Rolling N-day window: "30d", "7d", or an int number of days.
    if isinstance(period, str):
        days = int(period[:-1] if period.endswith("d") else period)
    else:
        days = int(period)
    if days <= 0:
        raise ValueError(f"Invalid quota period: {period!r}")
    return midnight, midnight + timedelta(days=days)


def consume_quota(
    key: str,
    limit: int,
    period: Union[str, int],
    scope: str = "",
    cost: int = 1,
) -> Tuple[bool, Dict[str, Any]]:
    """Atomically consume ``cost`` from the quota for ``key``.

    Resets the counter when the period has rolled over, then allows and charges
    the request if it fits under ``limit``. Returns ``(allowed, info)`` where
    ``info`` has ``used``, ``limit``, ``remaining``, ``reset_at``, ``period``.
    The usage is not charged when the request is denied.

    A ``cost`` below 1 is charged as 1, as in ``@rate_limit``: a zero cost would
    pass a full quota, and a negative one would give usage back.
    """
    from django.db import transaction

    from .models import Quota

    cost = max(1, cost)
    now = timezone.now()
    with transaction.atomic():
        row, created = Quota.objects.select_for_update().get_or_create(
            key=key,
            scope=scope,
            defaults={
                "used": 0,
                "limit": limit,
                "period": str(period),
                "period_start": _period_bounds(period, now)[0],
                "reset_at": _period_bounds(period, now)[1],
            },
        )
        # Roll over if the window elapsed, or if the period/limit was reconfigured.
        if not created and (now >= row.reset_at or row.period != str(period)):
            row.period_start, row.reset_at = _period_bounds(period, now)
            row.used = 0
            row.period = str(period)
        row.limit = limit

        allowed = row.used + cost <= limit
        if allowed:
            row.used += cost
        row.save()
        info = {
            "used": row.used,
            "limit": limit,
            "remaining": max(0, limit - row.used),
            "reset_at": row.reset_at,
            "period": str(period),
        }
    return allowed, info


def get_quota_usage(key: str, scope: str = "") -> Optional[Dict[str, Any]]:
    """Return current usage for ``key`` (introspection), or ``None`` if unused."""
    from .models import Quota

    try:
        row = Quota.objects.get(key=key, scope=scope)
    except Quota.DoesNotExist:
        return None
    now = timezone.now()
    used = 0 if now >= row.reset_at else row.used
    return {
        "used": used,
        "limit": row.limit,
        "remaining": max(0, row.limit - used),
        "reset_at": row.reset_at,
        "period": row.period,
    }


def refund_quota(
    key: str,
    cost: int = 1,
    scope: str = "",
    reset_at: Optional[datetime] = None,
) -> Optional[Dict[str, Any]]:
    """Give ``cost`` units back to the quota for ``key``.

    Use it after :func:`consume_quota`, with the same key and scope, when the
    work was cheaper than charged or failed. Usage never drops below zero.

    Args:
        key: The key given to :func:`consume_quota`.
        cost: Units to give back. 0 changes nothing; a negative value raises.
        scope: The scope given to :func:`consume_quota`.
        reset_at: ``info["reset_at"]`` of the charge. When given, a refund that
            arrives after that period ended is dropped, so it cannot reduce the
            next period's usage.

    Returns:
        The usage after the refund, as :func:`get_quota_usage` does, or ``None``
        if there was no charge left to refund.
    """
    from django.db import transaction

    from .models import Quota

    if cost < 0:
        raise ValueError(f"A refund cannot be negative, got {cost}")
    with transaction.atomic():
        row = Quota.objects.select_for_update().filter(key=key, scope=scope).first()
        if row is None or timezone.now() >= row.reset_at:
            return None
        if reset_at is not None and row.reset_at != reset_at:
            return None
        row.used = max(0, row.used - cost)
        row.save()
    return {
        "used": row.used,
        "limit": row.limit,
        "remaining": max(0, row.limit - row.used),
        "reset_at": row.reset_at,
        "period": row.period,
    }


def reset_quota(key: str, scope: str = "") -> None:
    """Delete the stored quota usage for ``key`` (next request starts fresh)."""
    from .models import Quota

    Quota.objects.filter(key=key, scope=scope).delete()


def quota(
    key: Union[str, Callable],
    limit: int,
    period: Union[str, int] = "month",
    *,
    scope: str = "",
    cost: Union[int, Callable[..., int]] = 1,
    block: bool = True,
    response_callback: Optional[Callable] = None,
    charge_if: Optional[Callable[[Any, Any], bool]] = None,
) -> Callable:
    """Enforce a cumulative usage quota for ``key``.

    Args:
        key: Quota key or callable (resolved like ``@rate_limit``'s key).
        limit: Total units allowed per period.
        period: ``"day"`` / ``"week"`` / ``"month"`` / ``"year"`` / ``"<N>d"``.
        scope: Namespaces independent quotas for the same key.
        cost: Units charged per request (int or ``(request) -> int``), at least 1.
        block: When True, an over-quota request gets a 429; else it passes.
        response_callback: Optional ``(request) -> HttpResponse`` for the 429.
        charge_if: Optional ``(request, response) -> bool``. The request is
            charged on entry, so concurrent requests cannot overrun the quota,
            and refunded when this returns False or the view raises.
    """

    # An ``async def`` key is awaited on the event loop (async views only).
    key_is_async = _is_async_key(key)

    def _resolve(
        request: Any, args: Any, kwargs: Any, generated: Optional[str] = None
    ) -> Tuple[str, int]:
        if generated is None:
            generated = generate_key(key, request, *args, **kwargs)
        req_cost = cost(request) if callable(cost) else cost
        # As consume_quota() charges it, so a refund gives back the same.
        return f"quota:{generated}", max(1, int(req_cost))

    def _over_quota(request: Any, info: Dict[str, Any]) -> Any:
        response = _create_rate_limit_response(
            _OVER_QUOTA_MESSAGE,
            request=request,
            response_callback=response_callback,
        )
        if getattr(response, "status_code", None) == 429:
            wait = (info["reset_at"] - timezone.now()).total_seconds()
            response.headers.setdefault("Retry-After", str(max(1, math.ceil(wait))))
        return response

    def _settle(
        request: Any, response: Any, quota_key: str, cost: int, info: Dict[str, Any]
    ) -> None:
        """Refund the charge unless ``charge_if`` keeps it (None: view raised)."""
        try:
            if response is not None and charge_if and charge_if(request, response):
                return
            refund_quota(quota_key, cost, scope, reset_at=info["reset_at"])
        except Exception:
            # The view has run: its response matters more than the refund.
            logger.exception("Could not settle the quota charge for %s", quota_key)

    def decorator(func: Callable) -> Callable:
        if key_is_async and not iscoroutinefunction(func):
            _reject_async_key_on_sync_view(key, "@quota")
        if iscoroutinefunction(func):

            @functools.wraps(func)
            async def awrapper(*args: Any, **kwargs: Any) -> Any:
                request = _get_request_from_args(*args, **kwargs)
                if request is None:
                    return await func(*args, **kwargs)

                awaited_key = (
                    await _await_key(key, request, *args, **kwargs)
                    if key_is_async
                    else None
                )

                # The key and cost resolve in the quota's worker thread: a user
                # key (the lazy request.user) may query the ORM, which Django
                # forbids on the event loop.
                def _consume() -> Tuple[str, int, bool, Dict[str, Any]]:
                    quota_key, req_cost = _resolve(request, args, kwargs, awaited_key)
                    return (
                        quota_key,
                        req_cost,
                        *consume_quota(quota_key, limit, period, scope, req_cost),
                    )

                quota_key, req_cost, allowed, info = await sync_to_async(_consume)()
                if not allowed and block:
                    return _over_quota(request, info)
                if charge_if is None or not allowed:
                    return await func(*args, **kwargs)
                settle = sync_to_async(_settle)
                try:
                    response = await func(*args, **kwargs)
                except Exception:
                    await settle(request, None, quota_key, req_cost, info)
                    raise
                await settle(request, response, quota_key, req_cost, info)
                return response

            return awrapper

        @functools.wraps(func)
        def wrapper(*args: Any, **kwargs: Any) -> Any:
            request = _get_request_from_args(*args, **kwargs)
            if request is None:
                return func(*args, **kwargs)
            quota_key, req_cost = _resolve(request, args, kwargs)
            allowed, info = consume_quota(quota_key, limit, period, scope, req_cost)
            if not allowed and block:
                return _over_quota(request, info)
            if charge_if is None or not allowed:
                return func(*args, **kwargs)
            try:
                response = func(*args, **kwargs)
            except Exception:
                _settle(request, None, quota_key, req_cost, info)
                raise
            _settle(request, response, quota_key, req_cost, info)
            return response

        return wrapper

    return decorator
