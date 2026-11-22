"""Shared atomic token buckets, with an opt-in development memory backend."""

from __future__ import annotations

import hashlib
import threading
import time
from dataclasses import dataclass, field

from pymongo import ReturnDocument
from pymongo.errors import DuplicateKeyError, PyMongoError

from app.core.config import get_settings
from app.core.errors import AppError, RateLimitError


@dataclass
class _Bucket:
    tokens: float
    last_refill: float = field(default_factory=time.monotonic)


class RateLimiter:
    """
    Token-bucket rate limiter.
    Thread-safe via a per-instance lock.
    """

    def __init__(self) -> None:
        self._buckets: dict[str, _Bucket] = {}
        self._lock = threading.Lock()

    def check(self, key: str, limit: int, window_seconds: int) -> None:
        """
        Raise RateLimitError if the key has exceeded limit requests in window_seconds.
        Uses a sliding token-bucket algorithm.
        """
        now = time.monotonic()
        with self._lock:
            bucket = self._buckets.get(key)
            if bucket is None:
                self._buckets[key] = _Bucket(tokens=float(limit - 1), last_refill=now)
                return

            # Refill tokens based on elapsed time
            elapsed = now - bucket.last_refill
            refill_rate = limit / window_seconds  # tokens per second
            bucket.tokens = min(float(limit), bucket.tokens + elapsed * refill_rate)
            bucket.last_refill = now

            if bucket.tokens < 1.0:
                raise RateLimitError(f"Rate limit exceeded: {limit} requests per {window_seconds}s")

            bucket.tokens -= 1.0

    def reset(self, key: str) -> None:
        """Remove a key from the limiter (for testing or admin overrides)."""
        with self._lock:
            self._buckets.pop(key, None)


# Pre-built limiters for common use-cases
login_limiter = RateLimiter()  # 10 attempts per minute per IP
identifier_limiter = RateLimiter()  # 5 attempts per minute per identifier
sensitive_limiter = RateLimiter()  # 5 operations per minute per IP


async def check_shared(db, key: str, limit: int, window_seconds: int) -> None:
    """One server-clock, atomic token bucket across all API instances."""
    digest = hashlib.sha256(key.encode()).hexdigest()
    available = {
        "$min": [
            limit,
            {
                "$add": [
                    {"$ifNull": ["$tokens", limit]},
                    {
                        "$multiply": [
                            {
                                "$max": [
                                    0,
                                    {
                                        "$subtract": [
                                            "$$NOW",
                                            {"$ifNull": ["$last_refill_at", "$$NOW"]},
                                        ]
                                    },
                                ]
                            },
                            limit / (window_seconds * 1000),
                        ]
                    },
                ]
            },
        ]
    }
    pipeline = [
        {"$set": {"available": available}},
        {
            "$set": {
                "allowed": {"$gte": ["$available", 1]},
                "tokens": {
                    "$cond": [
                        {"$gte": ["$available", 1]},
                        {"$subtract": ["$available", 1]},
                        "$available",
                    ]
                },
                # Commands can wait for a document lock; never move the stored
                # timestamp backwards if an older command runs after a newer one.
                "last_refill_at": {"$max": ["$$NOW", {"$ifNull": ["$last_refill_at", "$$NOW"]}]},
                "expires_at": {
                    "$dateAdd": {
                        "startDate": "$$NOW",
                        "unit": "second",
                        "amount": window_seconds * 2,
                    }
                },
            }
        },
        {"$unset": "available"},
    ]
    try:
        try:
            row = await db["rate_limits"].find_one_and_update(
                {"_id": digest}, pipeline, upsert=True, return_document=ReturnDocument.AFTER
            )
        except DuplicateKeyError:
            # A competing process created the bucket. Re-evaluate atomically.
            row = await db["rate_limits"].find_one_and_update(
                {"_id": digest}, pipeline, return_document=ReturnDocument.AFTER
            )
        if row is None:
            raise AppError(
                "Rate limit store unavailable", code="RATE_LIMIT_UNAVAILABLE", status_code=503
            )
    except PyMongoError:
        raise AppError(
            "Rate limit store unavailable", code="RATE_LIMIT_UNAVAILABLE", status_code=503
        ) from None
    if not row["allowed"]:
        raise RateLimitError(f"Rate limit exceeded: {limit} requests per {window_seconds}s")


async def _check(db, key, limit, limiter):
    if get_settings().RATE_LIMIT_BACKEND == "memory":
        limiter.check(key, limit=limit, window_seconds=60)
    else:
        await check_shared(db, key, limit, 60)


async def check_login(ip: str, db) -> None:
    await _check(db, f"login:{ip}", 10, login_limiter)


async def check_identifier(identifier: str, db) -> None:
    await _check(db, f"id:{identifier}", 5, identifier_limiter)


async def check_sensitive(ip: str, db) -> None:
    await _check(db, f"sensitive:{ip}", 5, sensitive_limiter)
