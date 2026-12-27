# WebSockets

`WebSocketRateLimitMiddleware` limits how often a client may open a WebSocket
and how many messages it may send. It is plain ASGI middleware: it works with
Django Channels, and does not need it.

```python
# asgi.py
from channels.auth import AuthMiddlewareStack
from channels.routing import ProtocolTypeRouter, URLRouter
from django.core.asgi import get_asgi_application

django_asgi_app = get_asgi_application()

from django_smart_ratelimit.websocket import WebSocketRateLimitMiddleware
from chat.routing import websocket_urlpatterns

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
```

Put it inside `AuthMiddlewareStack` when the key uses the user, as here. With
`key="ip"` it can go outside, which refuses a client before its session is
read.

## Arguments

| Argument | Default | Meaning |
| --- | --- | --- |
| `connect` | `None` | How often a client may connect, such as `"10/m"` |
| `messages` | `None` | How many messages a client may send, over all its connections |
| `key` | `"ip"` | Who is counted: as for [`@rate_limit`](decorator.md#key-shortcuts-and-the-ratelimitkey-enum), including `async def` functions |
| `backend` | `None` | A backend name; `None` for the configured one |
| `on_message_limit` | `"close"` | `"close"` the connection, or `"drop"` the message and keep it open |
| `close_code` | `1008` | The close code sent with `"close"` (1008 is "policy violation") |

Set `connect`, `messages` or both. For different limits on different routes,
wrap each consumer's `as_asgi()` in the `URLRouter` instead.

A key function gets an `HttpRequest` built from the handshake: its path, headers
and client address, `request.user` and `request.session` when an outer
middleware provides them, and `request.scope`:

```python
def room_key(request):
    return f"room:{request.scope['path']}:{request.user.pk}"
```

The key is worked out once per connection. `RATELIMIT_TRUSTED_PROXIES` and the
other client-IP settings apply as they do to HTTP requests.

## What the client sees

- **Too many connections:** the handshake is refused. A server with the
  `websocket.http.response` ASGI extension (Uvicorn has it)
  answers `429` with `Retry-After`; others answer `403`.
- **Too many messages:** the connection closes with `close_code`, and the
  consumer sees an ordinary disconnect. With `"drop"`, neither side is told.

Every message counts, before your consumer sees it. Counting uses the backend's
window algorithm (`RATELIMIT_ALGORITHM`), one check per message, so for chatty
connections use Redis with `sliding_window_counter`. If the backend is down, the
limits follow `RATELIMIT_FAIL_OPEN`: open lets everything through, closed refuses
connections and messages.
