"""RequestMetricsMiddleware as pure ASGI middleware.

Covers what changed when it stopped being a ``BaseHTTPMiddleware``: response
time runs to the last body chunk, non-HTTP traffic passes straight through,
context variables propagate, fastapi-watch's own routes are not counted, and
the per-route table is capped.
"""
import asyncio
import contextvars
import time

import pytest
from fastapi import FastAPI, Request, WebSocket
from fastapi.testclient import TestClient
from starlette.background import BackgroundTask
from starlette.requests import ClientDisconnect
from starlette.responses import JSONResponse, StreamingResponse

from fastapi_watch import HealthRegistry, RequestMetricsMiddleware, RequestMetricsProbe
from fastapi_watch.middleware import OTHER_ROUTE, UNMATCHED_ROUTE
from fastapi_watch.models import ProbeStatus


def _leaf_exceptions(exc: BaseException) -> list[BaseException]:
    """*exc* itself, or every exception nested inside it if it is an exception group."""
    nested = getattr(exc, "exceptions", None)
    if nested is None:
        return [exc]
    return [leaf for sub in nested for leaf in _leaf_exceptions(sub)]


def _installed_middleware(app: FastAPI) -> RequestMetricsMiddleware:
    node = app.middleware_stack
    while not isinstance(node, RequestMetricsMiddleware):
        node = node.app
    return node


def _http_scope(path: str = "/") -> dict:
    return {"type": "http", "method": "GET", "path": path, "root_path": "", "headers": [], "query_string": b""}


async def _receive() -> dict:
    return {"type": "http.request", "body": b"", "more_body": False}


# ---------------------------------------------------------------------------
# Timing
# ---------------------------------------------------------------------------

def test_streaming_response_timed_until_last_chunk():
    app = FastAPI()

    @app.get("/stream")
    async def stream():
        async def chunks():
            for _ in range(3):
                await asyncio.sleep(0.05)
                yield b"x"

        return StreamingResponse(chunks())

    app.add_middleware(RequestMetricsMiddleware)
    client = TestClient(app)
    assert client.get("/stream").content == b"xxx"

    snap = _installed_middleware(app)._aggregate.snapshot()
    assert snap["request_count"] == 1
    assert snap["p50_rtt_ms"] >= 140  # three 50 ms chunks, not just the headers


def test_background_task_not_counted_as_response_time():
    app = FastAPI()

    @app.get("/bg")
    async def bg():
        return JSONResponse({"ok": True}, background=BackgroundTask(asyncio.sleep, 0.3))

    app.add_middleware(RequestMetricsMiddleware)
    TestClient(app).get("/bg")

    snap = _installed_middleware(app)._aggregate.snapshot()
    assert snap["request_count"] == 1
    assert snap["p50_rtt_ms"] < 250


# ---------------------------------------------------------------------------
# Status codes
# ---------------------------------------------------------------------------

def test_status_taken_from_response_start():
    app = FastAPI()

    @app.get("/teapot")
    async def teapot():
        return JSONResponse({}, status_code=418)

    app.add_middleware(RequestMetricsMiddleware, min_error_status=400)
    TestClient(app).get("/teapot")

    snap = _installed_middleware(app)._routes["/teapot"].snapshot()
    assert snap["request_count"] == 1
    assert snap["error_count"] == 1


def test_exception_mid_stream_counted_as_500_and_reraised():
    app = FastAPI()

    @app.get("/broken")
    async def broken():
        async def chunks():
            yield b"partial"
            raise RuntimeError("stream broke")

        return StreamingResponse(chunks())

    app.add_middleware(RequestMetricsMiddleware)
    with pytest.raises(Exception) as raised:
        TestClient(app).get("/broken")
    # Starlette < 0.28 streams in an anyio task group, which wraps the error in an ExceptionGroup.
    assert any(isinstance(e, RuntimeError) and "stream broke" in str(e) for e in _leaf_exceptions(raised.value))

    snap = _installed_middleware(app)._aggregate.snapshot()
    assert snap["request_count"] == 1
    assert snap["error_count"] == 1


@pytest.mark.asyncio
async def test_response_that_never_started_counts_as_500():
    async def silent_app(scope, receive, send):
        return None

    middleware = RequestMetricsMiddleware(silent_app)
    await middleware(_http_scope(), _receive, lambda message: asyncio.sleep(0))

    snap = middleware._aggregate.snapshot()
    assert snap["request_count"] == 1
    assert snap["error_count"] == 1


def test_client_aborting_an_upload_is_not_a_server_error():
    """A client that hangs up while the app reads its body (Starlette raises
    ClientDisconnect) is a 499, not a 500: dropped mobile uploads must not
    turn RequestMetricsProbe, and with it readiness, unhealthy."""
    app = FastAPI()

    @app.post("/upload")
    async def upload(request: Request):
        return {"size": len(await request.body())}

    app.add_middleware(RequestMetricsMiddleware)
    app.middleware_stack = app.build_middleware_stack()
    middleware = _installed_middleware(app)
    messages = iter([
        {"type": "http.request", "body": b"part", "more_body": True},
        {"type": "http.disconnect"},
    ])

    async def receive():
        return next(messages)

    async def send(message):
        pass

    scope = {**_http_scope("/upload"), "method": "POST", "app": app}
    with pytest.raises(Exception) as raised:
        asyncio.run(middleware(scope, receive, send))
    assert any(isinstance(e, ClientDisconnect) for e in _leaf_exceptions(raised.value))

    snap = middleware._aggregate.snapshot()
    assert snap["request_count"] == 1
    assert snap["error_count"] == 0
    probe = RequestMetricsProbe(middleware)
    assert asyncio.run(probe.check()).status == ProbeStatus.HEALTHY


@pytest.mark.asyncio
async def test_send_failing_mid_response_keeps_the_status_already_sent():
    """The server failing to deliver a chunk (the client is gone) leaves the
    status the response started with: a hang-up mid-download is not a 500."""
    async def app(scope, receive, send):
        await send({"type": "http.response.start", "status": 200, "headers": []})
        await send({"type": "http.response.body", "body": b"a", "more_body": True})

    async def send(message):
        if message["type"] == "http.response.body":
            raise OSError("client disconnected")

    middleware = RequestMetricsMiddleware(app)
    with pytest.raises(OSError):
        await middleware(_http_scope(), _receive, send)

    snap = middleware._aggregate.snapshot()
    assert snap["request_count"] == 1
    assert snap["error_count"] == 0


@pytest.mark.asyncio
async def test_server_refusing_the_response_is_still_a_500():
    """Only an OSError from send means the client hung up.  The server
    rejecting what the app sent (h11 raises LocalProtocolError for a header
    value with a newline, and the client gets no response) is a server error."""
    class LocalProtocolError(Exception):
        pass

    async def app(scope, receive, send):
        await send({"type": "http.response.start", "status": 200, "headers": [(b"x-bad", b"a\nb")]})
        await send({"type": "http.response.body", "body": b"x"})

    async def send(message):
        raise LocalProtocolError("Illegal header value")

    middleware = RequestMetricsMiddleware(app)
    with pytest.raises(LocalProtocolError):
        await middleware(_http_scope(), _receive, send)

    snap = middleware._aggregate.snapshot()
    assert snap["request_count"] == 1
    assert snap["error_count"] == 1


@pytest.mark.asyncio
async def test_unhandled_exception_after_response_start_is_still_a_500():
    async def app(scope, receive, send):
        await send({"type": "http.response.start", "status": 200, "headers": []})
        raise RuntimeError("app bug")

    async def send(message):
        pass

    middleware = RequestMetricsMiddleware(app)
    with pytest.raises(RuntimeError):
        await middleware(_http_scope(), _receive, send)
    assert middleware._aggregate.snapshot()["error_count"] == 1


@pytest.mark.asyncio
async def test_each_request_recorded_once():
    sent = []

    async def app(scope, receive, send):
        await send({"type": "http.response.start", "status": 200, "headers": []})
        await send({"type": "http.response.body", "body": b"a", "more_body": True})
        await send({"type": "http.response.body", "body": b"b"})

    async def send(message):
        sent.append(message["type"])

    middleware = RequestMetricsMiddleware(app)
    await middleware(_http_scope(), _receive, send)

    assert sent == ["http.response.start", "http.response.body", "http.response.body"]
    snap = middleware._aggregate.snapshot()
    assert snap["request_count"] == 1
    assert snap["error_count"] == 0


# ---------------------------------------------------------------------------
# Pass-through
# ---------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_non_http_scopes_pass_straight_through():
    seen = []

    async def app(scope, receive, send):
        seen.append((scope["type"], receive, send))

    async def receive():
        return {}

    async def send(message):
        pass

    middleware = RequestMetricsMiddleware(app)
    for scope_type in ("lifespan", "websocket"):
        await middleware({"type": scope_type}, receive, send)

    # Not even a wrapped send: the app gets the server's own callables.
    assert seen == [("lifespan", receive, send), ("websocket", receive, send)]
    assert middleware._aggregate.snapshot()["request_count"] == 0


def test_websocket_routes_work_and_are_not_counted():
    app = FastAPI()

    @app.websocket("/ws")
    async def ws(websocket: WebSocket):
        await websocket.accept()
        await websocket.send_text(await websocket.receive_text())
        await websocket.close()

    app.add_middleware(RequestMetricsMiddleware)
    with TestClient(app) as client:  # also runs lifespan through the middleware
        with client.websocket_connect("/ws") as conn:
            conn.send_text("ping")
            assert conn.receive_text() == "ping"

    assert _installed_middleware(app)._aggregate.snapshot()["request_count"] == 0


def test_context_variables_set_by_the_app_propagate_outward():
    request_id = contextvars.ContextVar("request_id", default=None)
    seen_outside = []

    class Outer:
        def __init__(self, app):
            self.app = app

        async def __call__(self, scope, receive, send):
            await self.app(scope, receive, send)
            if scope["type"] == "http":
                seen_outside.append(request_id.get())

    app = FastAPI()

    @app.get("/ok")
    async def ok():
        request_id.set("abc")
        return {}

    app.add_middleware(RequestMetricsMiddleware)
    app.add_middleware(Outer)  # added last, so it wraps RequestMetricsMiddleware
    TestClient(app).get("/ok")

    assert seen_outside == ["abc"]


# ---------------------------------------------------------------------------
# fastapi-watch's own routes are not counted
# ---------------------------------------------------------------------------

def test_health_routes_are_not_counted():
    app = FastAPI()

    @app.get("/ok")
    async def ok():
        return {}

    HealthRegistry(app, poll_interval_ms=None)
    app.add_middleware(RequestMetricsMiddleware)
    client = TestClient(app)
    for path in ("/health/live", "/health/ready", "/health/status", "/health/history", "/health/dashboard"):
        assert client.get(path).status_code < 500, path
    client.get("/ok")

    middleware = _installed_middleware(app)
    assert middleware._aggregate.snapshot()["request_count"] == 1
    assert set(middleware._routes) == {"/ok"}


def test_health_routes_under_a_router_prefix_are_not_counted():
    from fastapi import APIRouter

    app = FastAPI()
    sub = FastAPI()
    HealthRegistry(sub, poll_interval_ms=None, prefix="/hc")
    app.mount("/internal", sub)

    api = APIRouter()

    @api.get("/ping")
    async def ping():
        return {}

    app.include_router(api, prefix="/api")
    app.add_middleware(RequestMetricsMiddleware)
    client = TestClient(app)
    assert client.get("/internal/hc/live").status_code == 200
    client.get("/api/ping")

    assert set(_installed_middleware(app)._routes) == {"/api/ping"}


def test_exclude_paths_drops_the_apps_own_health_check_from_every_count():
    from fastapi import APIRouter

    app = FastAPI()

    @app.get("/health")
    async def health():
        return {}

    @app.get("/ok")
    async def ok():
        return {}

    internal = APIRouter()

    @internal.get("/stats/{name}")
    async def stats(name: str):
        return {}

    app.include_router(internal, prefix="/internal")
    app.add_middleware(RequestMetricsMiddleware, exclude_paths=["/health", "/internal/*"])
    client = TestClient(app)
    for path in ("/health", "/internal/stats/a", "/ok", "/healthz-not-a-route"):
        client.get(path)

    middleware = _installed_middleware(app)
    assert middleware._aggregate.snapshot()["request_count"] == 2  # /ok and the 404
    assert set(middleware._routes) == {"/ok", UNMATCHED_ROUTE}


def test_exclude_paths_without_per_route_still_excludes():
    app = FastAPI()

    @app.get("/health")
    async def health():
        return {}

    app.add_middleware(RequestMetricsMiddleware, per_route=False, exclude_paths=["/health"])
    client = TestClient(app)
    client.get("/health")
    client.get("/missing")

    middleware = _installed_middleware(app)
    assert middleware._aggregate.snapshot()["request_count"] == 1
    assert middleware._routes == {}


def test_exclude_paths_can_name_the_unmatched_bucket():
    app = FastAPI()
    app.add_middleware(RequestMetricsMiddleware, exclude_paths=[UNMATCHED_ROUTE])
    TestClient(app).get("/scanner/probe.php")
    assert _installed_middleware(app)._aggregate.snapshot()["request_count"] == 0


def test_background_polls_are_not_counted_as_traffic():
    app = FastAPI()

    @app.get("/ok")
    async def ok():
        return {}

    registry = HealthRegistry(app, poll_interval_ms=1000, poll_when_idle=True)
    app.add_middleware(RequestMetricsMiddleware)
    registry.add(RequestMetricsProbe(app))
    registry.discover_routes()
    with TestClient(app) as client:
        client.get("/health/status")  # starts background polling; not counted itself
        time.sleep(1.3)  # at least one background poll of every probe
        probes = {p["name"]: p for p in client.get("/health/status").json()["probes"]}

    assert {"request_metrics", "ok"} <= registry._probe_last_run.keys()  # polls ran
    assert _installed_middleware(app)._aggregate.snapshot()["request_count"] == 0
    assert probes["request_metrics"]["status"] == ProbeStatus.NO_DATA
    assert probes["ok"]["status"] == ProbeStatus.NO_DATA


# ---------------------------------------------------------------------------
# Bounded route table and argument validation
# ---------------------------------------------------------------------------

def _many_routes_app(count: int = 20, **kwargs) -> FastAPI:
    app = FastAPI()
    for n in range(count):
        app.add_api_route(f"/r{n}", lambda: {}, name=f"r{n}")

    @app.get("/ok")
    async def ok():
        return {}

    app.add_middleware(RequestMetricsMiddleware, **kwargs)
    return app


def test_route_table_capped_at_max_routes():
    app = _many_routes_app(max_routes=3)
    client = TestClient(app)
    client.get("/ok")
    for n in range(20):
        client.get(f"/r{n}")
    client.get("/ok")

    middleware = _installed_middleware(app)
    routes = middleware._routes
    assert len(routes) == 4  # three keys plus the shared overflow bucket
    assert routes["/ok"].snapshot()["request_count"] == 2  # known keys keep their own bucket
    assert routes[OTHER_ROUTE].snapshot()["request_count"] == 18
    assert middleware._aggregate.snapshot()["request_count"] == 22


@pytest.mark.asyncio
async def test_overflow_bucket_reported_by_probe():
    app = _many_routes_app(max_routes=2)
    client = TestClient(app)
    for n in range(5):
        client.get(f"/r{n}")

    result = await RequestMetricsProbe(app).check()
    assert set(result.details["routes"]) == {"/r0", "/r1", OTHER_ROUTE}


def test_mount_path_parameters_are_keyed_by_name():
    """A tenant ID in a Mount path must neither make a key per tenant nor
    appear in the metrics; the inner route's own parameters stay templated."""
    app = FastAPI()
    sub = FastAPI()

    @sub.get("/items/{item_id}")
    async def item(item_id: str):
        return {}

    app.mount("/t/{tenant}", sub)
    app.mount("/n/{shard:int}/x", sub)
    app.add_middleware(RequestMetricsMiddleware)
    client = TestClient(app)
    for tenant in ("acme", "globex", "items"):
        assert client.get(f"/t/{tenant}/items/{tenant}").status_code == 200
    client.get("/t/acme/nothing")
    client.get("/n/7/x/items/7")

    assert set(_installed_middleware(app)._routes) == {
        "/t/{tenant}/items/{item_id}",
        "/t/{tenant}/{path:path}",
        "/n/{shard}/x/items/{item_id}",
    }


def test_default_max_routes_is_500():
    middleware = RequestMetricsMiddleware(FastAPI())
    assert middleware._max_routes == 500
    assert UNMATCHED_ROUTE == "<unmatched>"


@pytest.mark.parametrize(
    "kwargs, match",
    [
        ({"window_size": 0}, "window_size"),
        ({"window_size": -1}, "window_size"),
        ({"ema_alpha": 0}, "ema_alpha"),
        ({"ema_alpha": 1.5}, "ema_alpha"),
        ({"ema_alpha": -0.1}, "ema_alpha"),
        ({"max_routes": 0}, "max_routes"),
    ],
)
def test_invalid_arguments_rejected(kwargs, match):
    with pytest.raises(ValueError, match=match):
        RequestMetricsMiddleware(FastAPI(), **kwargs)


def test_boundary_arguments_accepted():
    middleware = RequestMetricsMiddleware(FastAPI(), window_size=1, ema_alpha=1, max_routes=1)
    assert middleware.per_route is True


# ---------------------------------------------------------------------------
# Overhead
# ---------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_hot_path_overhead_is_small():
    """A loose guard against regressions: well under 50 µs per request."""
    async def app(scope, receive, send):
        await send({"type": "http.response.start", "status": 200, "headers": []})
        await send({"type": "http.response.body", "body": b""})

    async def send(message):
        pass

    middleware = RequestMetricsMiddleware(app)
    scope = _http_scope()
    n = 2000
    began = time.perf_counter()
    for _ in range(n):
        await middleware(scope, _receive, send)
    per_request_us = (time.perf_counter() - began) / n * 1e6

    assert middleware._aggregate.snapshot()["request_count"] == n
    assert per_request_us < 50


@pytest.mark.asyncio
async def test_probe_check_lets_requests_run_between_route_snapshots():
    """Each route snapshot sorts its latency window; at the 500-route cap a
    check is milliseconds of CPU, which must not stall the app in one block."""
    middleware = RequestMetricsMiddleware(FastAPI(), max_routes=500)
    for index in range(500):
        stats = middleware._get_or_create(f"/r{index}")
        for sample in range(200):
            stats.record(200, float(sample))
    middleware._aggregate.record(200, 1.0)
    probe = RequestMetricsProbe(middleware)

    ticks = 0
    checking = True

    async def other_request():
        nonlocal ticks
        while checking:
            ticks += 1
            await asyncio.sleep(0)

    other = asyncio.create_task(other_request())
    await asyncio.sleep(0)
    ticks = 0
    result = await probe.check()
    checking = False
    await other

    assert len(result.details["routes"]) == 500
    assert list(result.details["routes"]) == sorted(result.details["routes"])
    assert ticks >= 500 // 50 - 1  # the loop ran between every slice of routes
