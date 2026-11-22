"""Separate email process: SMTP latency never blocks booking lifecycle jobs."""

import asyncio
import math

from app.core.config import get_settings
from app.core.logging import configure_logging
from app.db.client import close_db, connect_db, get_db
from app.db.indexes import create_indexes
from app.jobs.runner import run_jobs
from app.services.email_service import cleanup_expired_outbox, dispatch_outbox, record_outbox_stats


async def main():
    settings = get_settings()
    configure_logging(settings.LOG_LEVEL)
    await connect_db(settings.MONGO_URI)
    try:
        db = get_db(settings.MONGO_DB)
        await create_indexes(db)
        deadline = max(
            settings.WORKER_JOB_TIMEOUT_SECONDS,
            math.ceil(settings.EMAIL_BATCH_SIZE / settings.EMAIL_CONCURRENCY)
            * (settings.EMAIL_SEND_TIMEOUT_SECONDS + 5)
            + 10,
        )
        jobs = [
            ("dispatch", lambda: dispatch_outbox(db), settings.EMAIL_POLL_SECONDS, deadline),
            ("cleanup", lambda: cleanup_expired_outbox(db), 30),
            ("outbox_stats", lambda: record_outbox_stats(db), 10),
        ]
        from app.ops.monitoring import exporter

        async with exporter(db, "email_worker", settings):
            await run_jobs(db, "email_worker", jobs, settings.WORKER_JOB_TIMEOUT_SECONDS)
    finally:
        await close_db()


if __name__ == "__main__":
    asyncio.run(main())
