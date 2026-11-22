"""Independent periodic jobs with bounded execution and durable health records."""

import asyncio
import logging
import time
import uuid

from app.core import clock

logger = logging.getLogger(__name__)


async def run_job(db, name, callback, timeout):
    started = time.monotonic()
    run_id = uuid.uuid4().hex
    status, error_type = "SUCCEEDED", None
    try:
        async with asyncio.timeout(timeout):
            await db["job_locks"].update_one(
                {"job_name": name},
                {
                    "$set": {"status": "RUNNING", "started_at": clock.now(), "run_id": run_id},
                    "$inc": {"runs": 1},
                },
                upsert=True,
            )
            await callback()
    except asyncio.CancelledError:
        status, error_type = "INTERRUPTED", "CancelledError"
        raise
    except Exception as exc:
        status, error_type = "FAILED", type(exc).__name__
        # Exception messages may contain SMTP credentials or account links.
        logger.error("Worker job %s failed (%s)", name, error_type)
    finally:
        duration = time.monotonic() - started
        fields = {
            "status": status,
            "finished_at": clock.now(),
            "last_duration_seconds": duration,
            "last_error_type": error_type,
        }
        if status == "SUCCEEDED":
            fields["last_success_at"] = clock.now()
        else:
            fields.update(last_failure_at=clock.now(), last_failure_type=error_type)
        try:
            async with asyncio.timeout(5):
                await db["job_locks"].update_one(
                    {"job_name": name, "run_id": run_id},
                    {
                        "$set": fields,
                        "$inc": {"successes" if status == "SUCCEEDED" else "failures": 1},
                    },
                )
        except Exception:
            logger.error("Could not persist health for job %s", name)
    from app.ops.monitoring import job_finished

    job_finished(name, status == "SUCCEEDED")
    return status == "SUCCEEDED"


async def run_periodic_job(db, name, callback, interval, timeout):
    while True:
        await run_job(db, name, callback, timeout)
        await asyncio.sleep(interval)


async def run_jobs(db, worker_name, jobs, timeout):
    from app.ops.monitoring import register_jobs

    register_jobs([f"{worker_name}:heartbeat", *[f"{worker_name}:{job[0]}" for job in jobs]])

    async def heartbeat():
        await db["job_locks"].update_one(
            {"job_name": f"{worker_name}_heartbeat"},
            {"$set": {"last_seen_at": clock.now()}},
            upsert=True,
        )
        from app.ops.monitoring import heartbeat_seen

        heartbeat_seen()

    async with asyncio.TaskGroup() as group:
        group.create_task(run_periodic_job(db, f"{worker_name}:heartbeat", heartbeat, 10, timeout))
        for name, callback, interval, *deadline in jobs:
            group.create_task(
                run_periodic_job(
                    db,
                    f"{worker_name}:{name}",
                    callback,
                    interval,
                    deadline[0] if deadline else timeout,
                )
            )
