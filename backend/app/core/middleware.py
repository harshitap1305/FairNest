"""ASGI middleware: correlation, complete-response timing, and security headers."""

import time
import uuid

from starlette.datastructures import MutableHeaders

from app.core.config import get_settings
from app.core.logging import get_logger
from app.core.performance import Profile, current

logger = get_logger(__name__)


class RequestIDMiddleware:
    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http":
            return await self.app(scope, receive, send)
        request_id = str(uuid.uuid4())
        scope.setdefault("state", {})["request_id"] = request_id

        async def send_response(message):
            if message["type"] == "http.response.start":
                MutableHeaders(scope=message)["X-Request-ID"] = request_id
            await send(message)

        await self.app(scope, receive, send_response)


class TimingMiddleware:
    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http":
            return await self.app(scope, receive, send)
        from app.core.metrics import observe, observe_profile

        started = time.perf_counter()
        profile = Profile()
        token = current.set(profile)
        status, response_bytes = 500, 0

        async def send_response(message):
            nonlocal status, response_bytes
            if message["type"] == "http.response.start":
                status = message["status"]
                if get_settings().PERFORMANCE_DIAGNOSTICS:
                    headers = MutableHeaders(scope=message)
                    durations = {**profile.seconds, "server": time.perf_counter() - started}
                    headers["Server-Timing"] = ", ".join(
                        f"{name};dur={value * 1000:.3f}" for name, value in durations.items()
                    )
                    headers["X-DB-Commands"] = str(profile.counts["db"])
                    headers["X-Transaction-Retries"] = str(profile.counts["transaction_retries"])
            elif message["type"] == "http.response.body":
                response_bytes += len(message.get("body", b""))
            await send(message)

        try:
            await self.app(scope, receive, send_response)
        finally:
            duration = time.perf_counter() - started
            route = getattr(scope.get("route"), "path", "unmatched")
            observe(scope["method"], status, duration)
            observe_profile(route, profile, duration, response_bytes)
            logger.info(
                "request_handled",
                method=scope["method"],
                path=scope["path"],
                status=status,
                duration_ms=round(duration * 1000, 2),
                request_id=scope.get("state", {}).get("request_id"),
            )
            current.reset(token)


class SecurityHeadersMiddleware:
    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http":
            return await self.app(scope, receive, send)

        async def send_response(message):
            if message["type"] == "http.response.start":
                headers = MutableHeaders(scope=message)
                headers["X-Content-Type-Options"] = "nosniff"
                headers["X-Frame-Options"] = "DENY"
                headers["Content-Security-Policy"] = "default-src 'self'"
                headers["Referrer-Policy"] = "strict-origin-when-cross-origin"
            await send(message)

        await self.app(scope, receive, send_response)
