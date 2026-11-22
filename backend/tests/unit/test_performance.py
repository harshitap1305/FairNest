"""Verify timing boundaries, request isolation, retries, and metric privacy."""

import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock

from httpx import ASGITransport, AsyncClient

from app.core import metrics
from app.core.config import get_settings
from app.core.middleware import TimingMiddleware
from app.core.performance import DatabaseTimings, Profile, current, record
from app.core.singleflight import singleflight
from app.db.transactions import tracked_transaction
from app.main import create_app


async def test_timing_includes_complete_streamed_body(monkeypatch):
    observed = []
    monkeypatch.setattr(metrics, "observe_profile", lambda *args: observed.append(args))

    async def app(scope, receive, send):
        await send({"type": "http.response.start", "status": 200, "headers": []})
        await send({"type": "http.response.body", "body": b"first", "more_body": True})
        await asyncio.sleep(0.03)
        await send({"type": "http.response.body", "body": b"last", "more_body": False})

    scope = {
        "type": "http",
        "method": "GET",
        "path": "/stream/private-id",
        "route": SimpleNamespace(path="/stream/{item}"),
    }
    await TimingMiddleware(app)(scope, AsyncMock(), AsyncMock())
    route, _, elapsed, size = observed[0]
    assert route == "/stream/{item}" and elapsed >= 0.025 and size == 9
    assert current.get() is None


async def test_request_timings_and_retry_counts_are_isolated():
    async def request(count):
        profile = Profile()
        token = current.set(profile)
        try:
            await asyncio.sleep(0)
            record("db", count / 1000)
            await asyncio.sleep(0)
            return profile.seconds["db"]
        finally:
            current.reset(token)

    assert await asyncio.gather(request(1), request(2)) == [0.001, 0.002]


async def test_transaction_retries_count_callback_replays_without_changing_results():
    class Session:
        async def with_transaction(self, callback):
            await callback(self)
            return await callback(self)

    profile = Profile()
    token = current.set(profile)
    callback = AsyncMock(return_value={"confirmed": True})
    try:
        assert await tracked_transaction(Session(), callback) == {"confirmed": True}
        assert profile.counts["transaction_retries"] == 1 and profile.seconds["transaction"] > 0
    finally:
        current.reset(token)


async def test_database_listener_records_durations_without_retaining_commands():
    profile = Profile()
    token = current.set(profile)
    try:
        listener = DatabaseTimings()
        listener.succeeded(SimpleNamespace(duration_micros=3000))
        listener.connection_checked_out(SimpleNamespace(duration=0.002))
        listener.failed(SimpleNamespace(duration_micros=1000))
        assert profile.seconds["db"] == 0.004 and profile.seconds["pool"] == 0.002
        assert profile.counts["db_failures"] == 1
    finally:
        current.reset(token)


async def test_diagnostics_are_opt_in_and_unmatched_ids_never_become_labels(monkeypatch):
    monkeypatch.setattr(get_settings(), "PERFORMANCE_DIAGNOSTICS", False)
    async with AsyncClient(
        transport=ASGITransport(app=create_app()), base_url="http://test"
    ) as client:
        response = await client.get("/api/v1/health/live")
        assert "server-timing" not in response.headers
        monkeypatch.setattr(get_settings(), "PERFORMANCE_DIAGNOSTICS", True)
        response = await client.get("/api/v1/health/live")
        assert "server;dur=" in response.headers["server-timing"]
        assert response.headers["x-content-type-options"] == "nosniff"
        assert response.headers["x-request-id"]
        await client.get("/private-resource-123456?token=secret-test-token")
        response = await client.get("/api/v1/metrics")
    assert (
        "private-resource-123456" not in response.text and "secret-test-token" not in response.text
    )
    assert 'route="unmatched"' in response.text


async def test_singleflight_shares_pending_work_but_rechecks_after_completion():
    started, finish = asyncio.Event(), asyncio.Event()
    calls = 0

    async def work():
        nonlocal calls
        calls += 1
        started.set()
        await finish.wait()
        return calls

    first = asyncio.create_task(singleflight("overlap", work))
    await started.wait()
    second = asyncio.create_task(singleflight("overlap", work))
    await asyncio.sleep(0)
    finish.set()
    assert await asyncio.gather(first, second) == [1, 1]
    assert await singleflight("overlap", work) == 2


async def test_cancelled_waiter_does_not_cancel_shared_work():
    started, finish = asyncio.Event(), asyncio.Event()

    async def work():
        started.set()
        await finish.wait()
        return "committed"

    first = asyncio.create_task(singleflight("cancel", work))
    await started.wait()
    second = asyncio.create_task(singleflight("cancel", work))
    await asyncio.sleep(0)
    first.cancel()
    import pytest

    with pytest.raises(asyncio.CancelledError):
        await first
    finish.set()
    assert await second == "committed"


async def test_singleflight_failure_does_not_poison_later_attempts():
    import pytest

    async def failure():
        raise RuntimeError("transient failure")

    with pytest.raises(RuntimeError, match="transient failure"):
        await singleflight("retry", failure)
    assert await singleflight("retry", AsyncMock(return_value="recovered")) == "recovered"
