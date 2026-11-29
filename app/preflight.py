"""R9 — DO THE CHEAP CHECKS BEFORE THE EXPENSIVE ONE.

FastAPI reads and JSON-decodes the request body BEFORE it runs a route's dependencies, so an unauthenticated caller
used to
make the server read and parse up to MAX_BODY_BYTES (measured: a 1.9 MB body cost 30 ms against 2.5 ms for a tiny one,
and malformed JSON answered 422, not 401: the body had been parsed first). This middleware runs for the POST routes that
carry a design and, from the HEADERS alone:

    authenticate  ->  rate-limit  ->  plan / quota        (the same functions the dependencies call, counted ONCE)
    then read the body, but only within BODY_READ_TIMEOUT_S (a client that trickles bytes holds a connection and memory)

A refusal is answered without touching the body. The dependencies stay on the routes as the second line (they skip what
this already did), so removing the middleware can never make a route unprotected.
"""
from __future__ import annotations

import asyncio
import json
import time

from fastapi import Request
from starlette.responses import JSONResponse
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from .auth import require_auth
from .config import Settings, get_settings
from .entitlements import PATH_FEATURE, check_feature
from .errors import ApiError, error_body
from .ratelimit import rate_limit, rate_limit_heavy

PREFLIGHT_PATHS = frozenset(PATH_FEATURE)  # every POST route that takes a design


def _settings(scope: Scope) -> Settings:
    """Settings the way the dependencies see them (tests override `get_settings` on the app)."""
    app = scope.get("app")
    override = getattr(app, "dependency_overrides", {}).get(get_settings)
    return (override or get_settings)()


class PreflightMiddleware:
    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http" or scope["method"] != "POST" or scope["path"] not in PREFLIGHT_PATHS:
            await self.app(scope, receive, send)
            return
        settings = _settings(scope)
        request = Request(scope)  # headers only: its body is never read here
        try:
            require_auth(request, request.headers.get("x-api-key"), request.headers.get("authorization"), settings)
            rate_limit(request, settings)
            if scope["path"] == "/v1/nesting":
                rate_limit_heavy(request, settings)
            check_feature(request, settings, PATH_FEATURE[scope["path"]])
        except ApiError as exc:
            await JSONResponse(error_body(exc.code, exc.detail), status_code=exc.status_code,
                               headers=exc.headers)(scope, receive, send)
            return
        request.state.preflight = True  # the route dependencies must not count this request a second time

        deadline = time.monotonic() + settings.body_read_timeout_s
        timed_out = False
        started = False

        async def timed_receive() -> Message:
            nonlocal timed_out
            remaining = deadline - time.monotonic()
            try:
                if remaining <= 0:
                    raise TimeoutError
                return await asyncio.wait_for(receive(), remaining)
            except TimeoutError:
                timed_out = True
                return {"type": "http.disconnect"}  # the app stops reading; we answer 408 below

        async def tracking_send(message: Message) -> None:
            nonlocal started
            if timed_out:
                return
            if message["type"] == "http.response.start":
                started = True
            await send(message)

        await self.app(scope, timed_receive, tracking_send)
        if timed_out and not started:
            body = json.dumps(error_body("request_timeout", "The request body arrived too slowly")).encode()
            await send({"type": "http.response.start", "status": 408,
                        "headers": [(b"content-type", b"application/json"),
                                    (b"content-length", str(len(body)).encode()), (b"connection", b"close")]})
            await send({"type": "http.response.body", "body": body})
