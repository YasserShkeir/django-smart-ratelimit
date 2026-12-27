"""WebSocketRateLimitMiddleware, driven as an ASGI server would."""

import asyncio
from types import SimpleNamespace

import pytest

from django.core.exceptions import ImproperlyConfigured

from django_smart_ratelimit.backends import clear_backend_cache
from django_smart_ratelimit.exceptions import BackendError, KeyGenerationError
from django_smart_ratelimit.websocket import WebSocketRateLimitMiddleware


@pytest.fixture(autouse=True)
def memory(settings):
    settings.RATELIMIT_BACKEND = "memory"
    clear_backend_cache()
    yield
    clear_backend_cache()


async def echo(scope, receive, send):
    """Accept, then echo each message until the client leaves."""
    while True:
        event = await receive()
        if event["type"] == "websocket.connect":
            await send({"type": "websocket.accept"})
        elif event["type"] == "websocket.receive":
            await send({"type": "websocket.send", "text": event["text"]})
        else:
            # What a consumer may still do while it shuts down.
            await send({"type": "websocket.send", "text": "bye"})
            return


def connect(app, messages=(), ip="10.0.0.1", **scope):
    """One connection: returns what the server was told to send."""
    events = [{"type": "websocket.connect"}]
    events += [{"type": "websocket.receive", "text": text} for text in messages]
    events.append({"type": "websocket.disconnect", "code": 1000})
    sent = []

    async def receive():
        return events.pop(0)

    async def send(event):
        sent.append(event)

    scope = {
        "type": "websocket",
        "path": "/ws/",
        "headers": [],
        "client": (ip, 1),
        **scope,
    }
    asyncio.run(app(scope, receive, send))
    return sent


def echoed(sent):
    return [
        e["text"] for e in sent if e["type"] == "websocket.send" and e["text"] != "bye"
    ]


def test_connections_are_limited_per_client():
    app = WebSocketRateLimitMiddleware(echo, connect="2/m")
    for _ in range(2):
        assert connect(app)[0] == {"type": "websocket.accept"}
    assert connect(app) == [{"type": "websocket.close", "code": 1008}]
    assert connect(app, ip="10.0.0.2")[0] == {"type": "websocket.accept"}


def test_a_refused_connection_gets_a_429_where_the_server_can():
    app = WebSocketRateLimitMiddleware(echo, connect="1/m")
    extensions = {"websocket.http.response": {}}
    connect(app, extensions=extensions)
    start, body = connect(app, extensions=extensions)
    assert start["status"] == 429
    assert dict(start["headers"])[b"retry-after"] == b"60"
    assert body["type"] == "websocket.http.response.body"
    assert b"Rate limit exceeded" in body["body"]


def test_too_many_messages_close_the_connection_once():
    app = WebSocketRateLimitMiddleware(echo, messages="2/m")
    sent = connect(app, "abcd")
    assert echoed(sent) == ["a", "b"]
    # Nothing follows the close, though the application says "bye".
    assert sent[-1] == {"type": "websocket.close", "code": 1008}
    # A new connection does not start a new allowance.
    assert echoed(connect(app, "e")) == []


def test_too_many_messages_can_be_dropped():
    app = WebSocketRateLimitMiddleware(echo, messages="2/m", on_message_limit="drop")
    sent = connect(app, "abcd")
    assert echoed(sent) == ["a", "b"]
    assert sent[-1]["text"] == "bye"


def test_connections_and_messages_have_their_own_counts():
    app = WebSocketRateLimitMiddleware(echo, connect="2/m", messages="2/m")
    assert echoed(connect(app, "ab")) == ["a", "b"]
    assert connect(app)[0] == {"type": "websocket.accept"}


def test_user_key_and_custom_keys():
    user = SimpleNamespace(is_authenticated=True, id=7)
    app = WebSocketRateLimitMiddleware(echo, connect="1/m", key="user")
    assert connect(app, user=user, ip="10.0.0.1")[0]["type"] == "websocket.accept"
    assert connect(app, user=user, ip="10.0.0.9")[0]["type"] == "websocket.close"

    async def room(request):
        return request.scope["path"] + request.headers["X-Room"]

    app = WebSocketRateLimitMiddleware(echo, connect="1/m", key=room)
    for name, expected in ((b"a", "accept"), (b"b", "accept"), (b"a", "close")):
        sent = connect(app, headers=[(b"x-room", name)])
        assert sent[0]["type"] == f"websocket.{expected}"


def test_a_header_with_underscores_cannot_pose_as_a_proxy(settings):
    settings.RATELIMIT_TRUSTED_PROXIES = ["10.0.0.1"]
    app = WebSocketRateLimitMiddleware(echo, connect="1/m")
    connect(app, headers=[(b"x_forwarded_for", b"1.1.1.1")])
    sent = connect(app, headers=[(b"x_forwarded_for", b"2.2.2.2")])
    assert sent[0]["type"] == "websocket.close"
    # The proxy's own header is honoured.
    sent = connect(app, headers=[(b"x-forwarded-for", b"2.2.2.2")])
    assert sent[0]["type"] == "websocket.accept"


def test_other_protocols_and_disabled_limits_pass_through(settings):
    seen = []

    async def app(scope, receive, send):
        seen.append((scope["type"], receive, send))

    limited = WebSocketRateLimitMiddleware(app, connect="1/m", messages="1/m")
    asyncio.run(limited({"type": "http"}, "receive", "send"))
    settings.RATELIMIT_ENABLE = False
    asyncio.run(limited({"type": "websocket"}, "receive", "send"))
    assert seen == [("http", "receive", "send"), ("websocket", "receive", "send")]


def test_a_backend_that_fails_closed_refuses(monkeypatch):
    async def down(*args):
        raise BackendError("down")

    monkeypatch.setattr("django_smart_ratelimit.websocket.abackend_hit", down)
    app = WebSocketRateLimitMiddleware(echo, connect="1/m")
    assert connect(app)[0]["type"] == "websocket.close"


@pytest.mark.parametrize(
    "options",
    [{}, {"connect": "often"}, {"messages": "1/m", "on_message_limit": "ignore"}],
)
def test_mistakes_show_at_start(options):
    with pytest.raises(ImproperlyConfigured):
        WebSocketRateLimitMiddleware(echo, **options)


def test_an_empty_key_is_an_error():
    app = WebSocketRateLimitMiddleware(echo, connect="1/m", key=lambda request: "")
    with pytest.raises(KeyGenerationError):
        connect(app)
