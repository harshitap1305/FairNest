"""MongoDB async client management."""

from __future__ import annotations

import inspect

from pymongo import AsyncMongoClient

from app.core.config import get_settings
from app.core.performance import DatabaseTimings

_client: AsyncMongoClient | None = None


async def connect_db(uri: str) -> None:
    """Create and store the global AsyncMongoClient."""
    global _client
    settings = get_settings()
    tls_options = {"tlsCAFile": settings.MONGO_TLS_CA_FILE} if settings.MONGO_TLS_CA_FILE else {}
    _client = AsyncMongoClient(
        uri,
        w="majority",
        tz_aware=True,
        event_listeners=[DatabaseTimings()],
        maxPoolSize=settings.MONGO_MAX_POOL_SIZE,
        minPoolSize=settings.MONGO_MIN_POOL_SIZE,
        maxConnecting=settings.MONGO_MAX_CONNECTING,
        waitQueueTimeoutMS=settings.MONGO_WAIT_QUEUE_TIMEOUT_MS,
        **tls_options,
    )


async def close_db() -> None:
    """Close the global client if it exists."""
    global _client
    if _client is not None:
        res = _client.close()
        if inspect.isawaitable(res):
            await res
        _client = None


def get_client() -> AsyncMongoClient:
    """Return the raw client (needed for transaction sessions)."""
    if _client is None:
        raise RuntimeError("Database client not initialised. Call connect_db() first.")
    return _client


def get_db(db_name: str):
    """Return a MongoDB database handle."""
    if _client is None:
        raise RuntimeError("Database client not initialised. Call connect_db() first.")
    return _client[db_name]
