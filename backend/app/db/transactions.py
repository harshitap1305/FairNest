"""MongoDB multi-document transaction helper."""

from __future__ import annotations

import inspect
from collections.abc import Awaitable, Callable
from functools import wraps
from typing import Any

from pymongo.errors import DuplicateKeyError, PyMongoError

from app.core.errors import ConflictError
from app.core.performance import record, section


async def tracked_transaction(session, callback):
    """Keep driver retry/commit semantics while measuring whole-transaction cost."""
    attempts = 0

    async def attempt(active_session):
        nonlocal attempts
        attempts += 1
        return await callback(active_session)

    failure = None
    try:
        with section("transaction"):
            return await session.with_transaction(attempt)
    except Exception as exc:
        failure = "database" if isinstance(exc, PyMongoError) else "application"
        raise
    finally:
        from app.ops.monitoring import transaction_finished

        transaction_finished(max(0, attempts - 1), failure)
        record("transaction_retries", count=max(0, attempts - 1))


class SessionDatabase:
    """Database view that binds every repository operation to one transaction."""

    def __init__(self, db, session):
        self.raw = db
        self.session = session

    @property
    def client(self):
        return self.raw.client

    def __getitem__(self, name):
        return SessionCollection(self.raw[name], self.session)


class SessionCollection:
    def __init__(self, collection, session):
        self.collection = collection
        self.session = session

    def __getattr__(self, name):
        operation = getattr(self.collection, name)

        def bound(*args, **kwargs):
            kwargs["session"] = self.session
            return operation(*args, **kwargs)

        return bound


def transactional(fn=None, *, lock=None):
    """Run a database-first service in a retrying transaction, including its reads."""
    if fn is None:
        return lambda function: transactional(function, lock=lock)
    signature = inspect.signature(fn, eval_str=True)

    @wraps(fn)
    async def wrapped(*args, **kwargs):
        bound = signature.bind(*args, **kwargs)
        db = bound.arguments["db"]
        if isinstance(db, SessionDatabase):
            return await fn(*args, **kwargs)

        async def execute(session):
            view = SessionDatabase(db, session)
            if lock:
                # A shared document serializes count-and-change RBAC invariants.
                await view["job_locks"].update_one(
                    {"job_name": lock}, {"$inc": {"revision": 1}}, upsert=True
                )
            bound.arguments["db"] = view
            return await fn(*bound.args, **bound.kwargs)

        try:
            async with db.client.start_session() as session:
                return await tracked_transaction(session, execute)
        except DuplicateKeyError as exc:
            raise ConflictError(
                "A concurrent request already changed this record",
                code="CONCURRENT_CHANGE",
            ) from exc

    wrapped.__signature__ = signature
    return wrapped


async def run_in_txn(client, callback: Callable[..., Awaitable[Any]]) -> Any:
    """
    Run callback(session) inside a retrying transaction.

    PyMongo's AsyncClientSession.with_transaction() handles:
    - Transient transaction errors (automatically retried)
    - Unknown commit errors (commit retried)
    """
    async with client.start_session() as session:
        return await tracked_transaction(session, callback)
