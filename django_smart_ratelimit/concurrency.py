"""Concurrency (in-flight) limiting.

Caps the number of requests being processed *at the same time* for a key, rather
than the number of requests per time window. For example, "at most 5 simultaneous
exports per user". Backed by an atomic semaphore (a Redis sorted set, or the
in-memory backend); a slot whose request crashed before releasing is reclaimed
after ``ttl`` seconds, so the limiter self-heals.

Usage::

    from django_smart_ratelimit import concurrency_limit

    @concurrency_limit(key="user", max_concurrent=5)
    def export_view(request):
        ...

The key resolves exactly like ``@rate_limit``'s ``key`` (``"ip"``, ``"user"``,
a template such as ``"user:{user.id}"``, or a callable). Requires a backend with
semaphore support (Redis or memory); other backends raise at call time.
"""

import asyncio
import functools
import logging
import uuid
from typing import Any, Callable, Optional, Tuple, Union

from asgiref.sync import iscoroutinefunction, sync_to_async

from django.core.exceptions import ImproperlyConfigured

from .backends import get_backend
from .decorator import _create_rate_limit_response, _get_request_from_args
from .key_functions import (
    _await_key,
    _is_async_key,
    _reject_async_key_on_sync_view,
    generate_key,
)

logger = logging.getLogger(__name__)

_OVER_CAPACITY_MESSAGE = "Too many concurrent requests. Please retry shortly."


def _resolve_concurrency_key(
    key: Union[str, Callable],
    request: Any,
    args: Any,
    kwargs: Any,
    generated: Optional[str] = None,
) -> str:
    """Resolve the concurrency key the same way the rate-limit decorator does.

    ``generated`` is the key an ``async def`` key function returned, already
    awaited.
    """
    if generated is None:
        generated = generate_key(key, request, *args, **kwargs)
    return f"concurrency:{generated}"


def _release_if_acquired(
    backend_instance: Any, member: str, acquiring: "asyncio.Future[Tuple[str, bool]]"
) -> None:
    """Release the slot an acquire took for a request cancelled meanwhile.

    Called when the acquire's worker thread has finished. The release runs in
    the event loop's default executor: the request's own thread-sensitive
    executor may be gone by then.
    """
    if acquiring.cancelled() or acquiring.exception() is not None:
        return
    limit_key, acquired = acquiring.result()
    if acquired:
        acquiring.get_loop().run_in_executor(
            None, backend_instance.concurrency_release, limit_key, member
        )


def _require_semaphore_backend(backend_instance: Any) -> None:
    if not hasattr(backend_instance, "concurrency_acquire"):
        raise ImproperlyConfigured(
            "concurrency_limit requires a backend with semaphore support "
            "(the redis or memory backend); "
            f"{type(backend_instance).__name__} does not provide it."
        )


def concurrency_limit(
    key: Union[str, Callable],
    max_concurrent: int,
    *,
    ttl: int = 60,
    backend: Optional[str] = None,
    block: bool = True,
    response_callback: Optional[Callable] = None,
) -> Callable:
    """Limit the number of simultaneous in-flight requests for ``key``.

    Args:
        key: Concurrency key or callable (resolved like ``@rate_limit``'s key).
        max_concurrent: Maximum requests allowed in flight at once.
        ttl: Seconds after which a held slot is assumed leaked and reclaimed
            (set it above your longest expected request duration).
        backend: Optional backend name override.
        block: When True (default), an over-capacity request gets a 429; when
            False, it is allowed through without holding a slot.
        response_callback: Optional ``(request) -> HttpResponse`` for the 429.
    """

    # An ``async def`` key is awaited on the event loop (async views only).
    key_is_async = _is_async_key(key)

    def decorator(func: Callable) -> Callable:
        if key_is_async and not iscoroutinefunction(func):
            _reject_async_key_on_sync_view(key, "@concurrency_limit")
        if iscoroutinefunction(func):

            @functools.wraps(func)
            async def awrapper(*args: Any, **kwargs: Any) -> Any:
                request = _get_request_from_args(*args, **kwargs)
                if request is None:
                    return await func(*args, **kwargs)

                backend_instance: Any = get_backend(backend)
                _require_semaphore_backend(backend_instance)
                member = uuid.uuid4().hex
                awaited_key = (
                    await _await_key(key, request, *args, **kwargs)
                    if key_is_async
                    else None
                )

                # The key resolves in the acquire's worker thread: a user key
                # (the lazy request.user) may query the ORM, which Django
                # forbids on the event loop.
                def _acquire() -> Tuple[str, bool]:
                    limit_key = _resolve_concurrency_key(
                        key, request, args, kwargs, awaited_key
                    )
                    return limit_key, backend_instance.concurrency_acquire(
                        limit_key, max_concurrent, ttl, member
                    )

                # Cancelling the request does not stop the worker thread, which
                # takes the slot anyway. Shielded, the acquire's result is not
                # lost: if the request was cancelled, the slot is released when
                # the acquire finishes, instead of being held until ``ttl``.
                acquiring = asyncio.ensure_future(sync_to_async(_acquire)())
                try:
                    limit_key, acquired = await asyncio.shield(acquiring)
                except asyncio.CancelledError:
                    acquiring.add_done_callback(
                        functools.partial(
                            _release_if_acquired, backend_instance, member
                        )
                    )
                    raise
                if not acquired and block:
                    return _create_rate_limit_response(
                        _OVER_CAPACITY_MESSAGE,
                        request=request,
                        response_callback=response_callback,
                    )
                try:
                    return await func(*args, **kwargs)
                finally:
                    if acquired:
                        await sync_to_async(backend_instance.concurrency_release)(
                            limit_key, member
                        )

            return awrapper

        @functools.wraps(func)
        def wrapper(*args: Any, **kwargs: Any) -> Any:
            request = _get_request_from_args(*args, **kwargs)
            if request is None:
                return func(*args, **kwargs)

            limit_key = _resolve_concurrency_key(key, request, args, kwargs)
            backend_instance: Any = get_backend(backend)
            _require_semaphore_backend(backend_instance)
            member = uuid.uuid4().hex

            acquired = backend_instance.concurrency_acquire(
                limit_key, max_concurrent, ttl, member
            )
            if not acquired and block:
                return _create_rate_limit_response(
                    _OVER_CAPACITY_MESSAGE,
                    request=request,
                    response_callback=response_callback,
                )
            try:
                return func(*args, **kwargs)
            finally:
                if acquired:
                    backend_instance.concurrency_release(limit_key, member)

        return wrapper

    return decorator
