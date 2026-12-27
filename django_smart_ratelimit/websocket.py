"""Rate limiting for WebSockets.

``WebSocketRateLimitMiddleware`` is plain ASGI middleware: it limits how often a
client may connect and how many messages it may send, in front of Django
Channels or any other ASGI application. It does not need Channels itself.

Usage, in ``asgi.py``::

    application = ProtocolTypeRouter({
        "http": django_asgi_app,
        "websocket": AuthMiddlewareStack(
            WebSocketRateLimitMiddleware(
                URLRouter(websocket_urlpatterns),
                connect="10/m",
                messages="60/m",
                key="user",
            )
        ),
    })
"""

import logging
from typing import Any, Awaitable, Callable, Dict, Optional, Union

from asgiref.sync import sync_to_async

from django.core.exceptions import ImproperlyConfigured
from django.http import HttpRequest

from .backends import get_async_backend
from .backends.base import abackend_hit
from .backends.utils import parse_rate
from .exceptions import BackendError, KeyGenerationError
from .key_functions import _await_key, _is_async_key, generate_key
from .messages import ERROR_RATE_LIMIT_EXCEEDED

__all__ = ["WebSocketRateLimitMiddleware"]

logger = logging.getLogger(__name__)

Receive = Callable[[], Awaitable[Dict[str, Any]]]
Send = Callable[[Dict[str, Any]], Awaitable[None]]


class WebSocketRateLimitMiddleware:
    """Limit WebSocket connections and messages per client.

    A connection over the limit is refused during the handshake: with a 429
    where the server supports it (the ``websocket.http.response`` extension),
    else with the 403 that ASGI servers send for a refused WebSocket.

    Args:
        app: The ASGI application to protect.
        connect: How often a client may connect, such as ``"10/m"``.
        messages: How many messages a client may send, over all its
            connections, such as ``"60/m"``.
        key: As for ``@rate_limit``: ``"ip"``, ``"user"``, a template, or a
            callable (``async def`` too). It gets an ``HttpRequest`` made from
            the handshake, with ``request.user`` when an outer middleware put a
            user in the scope, and ``request.scope``.
        backend: A backend name, or ``None`` for the configured one.
        on_message_limit: What to do with a message over the limit: ``"close"``
            the connection, or ``"drop"`` the message and keep it open.
        close_code: Close code for ``"close"`` (1008 is "policy violation").
    """

    def __init__(
        self,
        app: Callable[..., Awaitable[Any]],
        *,
        connect: Optional[str] = None,
        messages: Optional[str] = None,
        key: Union[str, Callable] = "ip",
        backend: Optional[str] = None,
        on_message_limit: str = "close",
        close_code: int = 1008,
    ) -> None:
        """Check the options, so that a mistake shows when the server starts."""
        if connect is None and messages is None:
            raise ImproperlyConfigured("Set connect=, messages= or both.")
        if on_message_limit not in ("close", "drop"):
            raise ImproperlyConfigured("on_message_limit must be 'close' or 'drop'")
        self.app = app
        self.connect = parse_rate(connect) if connect is not None else None
        self.messages = parse_rate(messages) if messages is not None else None
        self.key = key
        self.backend = backend
        self.on_message_limit = on_message_limit
        self.close_code = close_code

    async def __call__(
        self, scope: Dict[str, Any], receive: Receive, send: Send
    ) -> Any:
        """Limit a WebSocket; pass anything else through."""
        from .config import get_settings

        if scope["type"] != "websocket" or not get_settings().enabled:
            return await self.app(scope, receive, send)

        key = await self._key(scope)
        if self.connect and not await self._allowed(f"ws:connect:{key}", self.connect):
            return await self._refuse(scope, receive, send)
        if self.messages is None:
            return await self.app(scope, receive, send)

        messages = self.messages
        closed = False

        async def limited_receive() -> Dict[str, Any]:
            nonlocal closed
            while True:
                event = await receive()
                if event["type"] != "websocket.receive" or await self._allowed(
                    f"ws:message:{key}", messages
                ):
                    return event
                if self.on_message_limit == "close":
                    closed = True
                    await send({"type": "websocket.close", "code": self.close_code})
                    return {"type": "websocket.disconnect", "code": self.close_code}

        async def open_send(event: Dict[str, Any]) -> None:
            # The application may still be sending when the limit closes the
            # connection. A server drops what is sent to a client that has
            # left, but raises for what is sent after a close.
            if not closed:
                await send(event)

        return await self.app(scope, limited_receive, open_send)

    async def _key(self, scope: Dict[str, Any]) -> str:
        request = _handshake_request(scope)
        if _is_async_key(self.key):
            key = await _await_key(self.key, request)
        else:
            # In a thread: a user key may query the database.
            key = await sync_to_async(generate_key)(self.key, request)
        if not key:
            raise KeyGenerationError("The WebSocket rate limit key is empty.")
        return key

    async def _allowed(self, key: str, rate: Any) -> bool:
        limit, period = rate
        try:
            backend = get_async_backend(self.backend)
            hit = await abackend_hit(backend, key, period, limit, 1)
        except BackendError:
            # The backend fails closed (one that fails open does not raise).
            logger.exception("WebSocket rate limit check failed; refusing")
            return False
        return bool(hit.allowed)

    async def _refuse(
        self, scope: Dict[str, Any], receive: Receive, send: Send
    ) -> None:
        await receive()  # websocket.connect, which the refusal answers
        if "websocket.http.response" not in (scope.get("extensions") or {}):
            await send({"type": "websocket.close", "code": self.close_code})
            return
        limit, period = self.connect or (0, 0)
        await send(
            {
                "type": "websocket.http.response.start",
                "status": 429,
                "headers": [
                    (b"content-type", b"text/plain; charset=utf-8"),
                    (b"retry-after", str(period).encode()),
                    (b"x-ratelimit-limit", str(limit).encode()),
                    (b"x-ratelimit-remaining", b"0"),
                ],
            }
        )
        await send(
            {
                "type": "websocket.http.response.body",
                "body": str(ERROR_RATE_LIMIT_EXCEEDED).encode(),
            }
        )


def _handshake_request(scope: Dict[str, Any]) -> HttpRequest:
    """An ``HttpRequest`` for the handshake, for the key functions."""
    request = HttpRequest()
    request.method = "GET"
    request.path = request.path_info = scope.get("path", "")
    client = scope.get("client")
    if client:
        request.META["REMOTE_ADDR"] = client[0]
    for raw_name, raw_value in scope.get("headers", ()):
        name = raw_name.decode("latin1")
        if "_" in name:
            # X_Forwarded_For would pass for X-Forwarded-For.
            continue
        name = "HTTP_" + name.upper().replace("-", "_")
        value = raw_value.decode("latin1")
        if name in request.META:
            value = f"{request.META[name]},{value}"
        request.META[name] = value
    request.META["QUERY_STRING"] = scope.get("query_string", b"").decode("latin1")
    if "user" in scope:
        request.user = scope["user"]
    if "session" in scope:
        request.session = scope["session"]
    request.scope = scope  # type: ignore[attr-defined]
    return request
