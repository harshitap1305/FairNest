"""Shared limits remain atomic across independent database connections and API replicas."""

import asyncio
import hashlib
from datetime import UTC, datetime, timedelta
from unittest.mock import AsyncMock, MagicMock

import pytest
from httpx import ASGITransport, AsyncClient
from pymongo import AsyncMongoClient
from pymongo.errors import ConnectionFailure

from app.core.config import get_settings
from app.core.errors import AppError, RateLimitError
from app.core.rate_limit import check_shared
from app.main import create_app


async def test_atomic_bucket_shared_across_clients_and_refills(live_env):
    _, db, _ = live_env
    other = AsyncMongoClient(get_settings().MONGO_URI)
    key = "id:private-student@university.edu"
    try:
        results = await asyncio.gather(
            *(check_shared((db if i % 2 else other[db.name]), key, 5, 60) for i in range(40)),
            return_exceptions=True,
        )
        assert sum(result is None for result in results) == 5
        assert sum(isinstance(result, RateLimitError) for result in results) == 35
        row = await db.rate_limits.find_one({})
        assert row["_id"] == hashlib.sha256(key.encode()).hexdigest()
        assert "private-student" not in str(row)
        assert row["expires_at"] > row["last_refill_at"]
        indexes = await db.rate_limits.index_information()
        assert any(index.get("expireAfterSeconds") == 0 for index in indexes.values())
        await db.rate_limits.update_one(
            {"_id": row["_id"]},
            {"$set": {"last_refill_at": datetime.now(UTC) - timedelta(seconds=61)}},
        )
        await check_shared(other[db.name], key, 5, 60)
        await check_shared(db, "id:another-student@university.edu", 5, 60)
    finally:
        await other.close()


async def test_api_replicas_share_sensitive_limit_and_ignore_spoofed_ip(live_env):
    client, _, _ = live_env
    async with AsyncClient(
        transport=ASGITransport(app=create_app()), base_url="http://test"
    ) as replica:
        responses = await asyncio.gather(
            *(
                (client if i % 2 else replica).post(
                    "/api/v1/auth/forgot",
                    json={"email": "absent@university.edu"},
                    headers={"X-Forwarded-For": f"203.0.113.{i + 1}"},
                )
                for i in range(12)
            )
        )
    assert sorted(response.status_code for response in responses) == [200] * 5 + [429] * 7


async def test_shared_store_failure_fails_closed():
    db = MagicMock()
    db.__getitem__.return_value.find_one_and_update = AsyncMock(
        side_effect=ConnectionFailure("offline")
    )
    with pytest.raises(AppError) as raised:
        await check_shared(db, "login:127.0.0.1", 10, 60)
    assert raised.value.status_code == 503
    assert raised.value.code == "RATE_LIMIT_UNAVAILABLE"


async def test_bucket_clock_never_moves_backwards(live_env):
    _, db, _ = live_env
    key = "login:future-clock"
    digest = hashlib.sha256(key.encode()).hexdigest()
    future = datetime.now(UTC) + timedelta(seconds=60)
    await db.rate_limits.insert_one({"_id": digest, "tokens": 0, "last_refill_at": future})
    with pytest.raises(RateLimitError):
        await check_shared(db, key, 5, 60)
    row = await db.rate_limits.find_one({"_id": digest})
    assert row["last_refill_at"] >= future - timedelta(milliseconds=1)
    assert row["tokens"] == 0
