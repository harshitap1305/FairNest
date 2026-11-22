"""Failure, cancellation, leasing, and restart regressions using a real replica set."""

import asyncio
import contextlib
import os
import sys
from datetime import timedelta
from pathlib import Path
from unittest.mock import AsyncMock

import pytest
from bson import ObjectId

from app import worker
from app.core import clock
from app.core.config import get_settings
from app.jobs.runner import run_job, run_jobs
from app.repositories import core_repos
from app.services import allotment_service
from app.services.email_service import cleanup_expired_outbox, dispatch_outbox, record_outbox_stats
from tests.integration.test_hold_reminders import NOW, _insert_hold
from tests.integration.test_review_regressions import allocated


async def queue_email(db, **overrides):
    row = {
        "_id": ObjectId(),
        "to": "student@test.edu",
        "status": "PENDING",
        "attempts": 0,
        "payload": {"type": "ACTIVATION", "url": "http://localhost/activate?token=secret-link"},
        "created_at": clock.now(),
        "next_attempt_at": clock.now(),
        "expires_at": clock.now() + timedelta(hours=1),
        **overrides,
    }
    await db.outbox.insert_one(row)
    return row


async def wait_until(predicate, timeout=10):
    async with asyncio.timeout(timeout):
        while not await predicate():
            await asyncio.sleep(0.05)


async def stop_task(task):
    task.cancel()
    with contextlib.suppress(asyncio.CancelledError):
        await task


@pytest.mark.parametrize("cancelled", [False, True])
async def test_partial_reminder_creation_rolls_back_and_retries(live_env, monkeypatch, cancelled):
    _, db, _ = live_env
    hold = await _insert_hold(
        db, expires_in=timedelta(hours=1), members=[("one", "PENDING"), ("two", "PENDING")]
    )
    original = core_repos.create_notification
    calls = 0

    async def fail_second(*args, **kwargs):
        nonlocal calls
        calls += 1
        if calls == 2:
            raise asyncio.CancelledError() if cancelled else RuntimeError("interrupted")
        return await original(*args, **kwargs)

    monkeypatch.setattr(core_repos, "create_notification", fail_second)
    with pytest.raises(asyncio.CancelledError if cancelled else RuntimeError):
        await worker.run_hold_reminders(db, now=NOW)
    assert await db.notifications.count_documents({}) == 0
    assert not (await db.allotments.find_one({"_id": hold["_id"]})).get("reminder_sent_at")
    monkeypatch.undo()
    assert await worker.run_hold_reminders(db, now=NOW) == 2
    assert await worker.run_hold_reminders(db, now=NOW) == 0


async def test_concurrent_reminder_workers_commit_one_copy_per_recipient(live_env):
    _, db, _ = live_env
    await _insert_hold(
        db, expires_in=timedelta(hours=1), members=[("one", "PENDING"), ("two", "PENDING")]
    )
    counts = await asyncio.gather(*(worker.run_hold_reminders(db, now=NOW) for _ in range(4)))
    assert sum(counts) == 2
    assert await db.notifications.count_documents({"reminder_generation": 0}) == 2


async def test_manual_extension_gets_a_new_reminder_generation(live_env):
    _, db, _ = live_env
    _, _, _, _, _, hold = await allocated(live_env)
    clock.set_now(hold["expires_at"] - timedelta(hours=2))
    assert await worker.run_hold_reminders(db) == 1
    await allotment_service.extend_hold(db, str(hold["_id"]), "Allow time to respond", "staff", 1)
    assert await worker.run_hold_reminders(db) == 1
    assert await worker.run_hold_reminders(db) == 0
    rows = await db.notifications.find({"type": "HOLD_EXPIRING_SOON"}).to_list(None)
    assert sorted(row["reminder_generation"] for row in rows) == [0, 1]


async def test_reminder_rechecks_status_and_deadline_inside_transaction(live_env, monkeypatch):
    _, db, _ = live_env
    hold = await _insert_hold(db, expires_in=timedelta(hours=1), members=[("one", "PENDING")])
    original = worker._remind_hold

    async def extend_before_claim(db, aid, now, horizon):
        await db.allotments.update_one(
            {"_id": aid}, {"$set": {"expires_at": now + timedelta(days=1)}}
        )
        return await original(db, aid, now, horizon)

    monkeypatch.setattr(worker, "_remind_hold", extend_before_claim)
    assert await worker.run_hold_reminders(db, now=NOW) == 0
    assert await db.notifications.count_documents({"allotment_id": str(hold["_id"])}) == 0


@pytest.mark.parametrize("status", ["PENDING", "SENDING"])
async def test_expired_links_are_scrubbed_without_smtp_and_before_retry_or_lease(
    live_env, monkeypatch, status
):
    _, db, _ = live_env
    monkeypatch.setattr(get_settings(), "SMTP_HOST", "")
    row = await queue_email(
        db,
        status=status,
        expires_at=clock.now() - timedelta(seconds=1),
        next_attempt_at=clock.now() + timedelta(days=1),
        lease_until=clock.now() + timedelta(days=1),
        lease_id="dead-worker",
    )
    assert await dispatch_outbox(db) == 0
    stored = await db.outbox.find_one({"_id": row["_id"]})
    assert stored["status"] == "EXPIRED" and stored["payload"] == {}
    assert "lease_id" not in stored


async def test_slow_smtp_is_bounded_and_does_not_block_lifecycle_work(
    live_env, monkeypatch, caplog
):
    _, db, _ = live_env
    monkeypatch.setattr(get_settings(), "EMAIL_SEND_TIMEOUT_SECONDS", 0.1)
    row = await queue_email(db)
    sending = asyncio.Event()

    async def slow_send(message):
        sending.set()
        await asyncio.Event().wait()

    delivery = asyncio.create_task(dispatch_outbox(db, send=slow_send))
    await asyncio.wait_for(sending.wait(), 5)
    expired = await queue_email(db, expires_at=clock.now() - timedelta(seconds=1))
    assert await run_job(db, "worker:email_cleanup", lambda: cleanup_expired_outbox(db), 5)
    assert (await db.outbox.find_one({"_id": expired["_id"]}))["status"] == "EXPIRED"
    assert await delivery == 0
    stored = await db.outbox.find_one({"_id": row["_id"]})
    assert stored["status"] == "PENDING" and stored["last_error_type"] == "TimeoutError"
    assert stored["next_attempt_at"] > clock.now()
    assert "secret-link" not in caplog.text


async def test_email_concurrency_and_batch_size_are_bounded(live_env, monkeypatch):
    _, db, _ = live_env
    monkeypatch.setattr(get_settings(), "EMAIL_CONCURRENCY", 2)
    monkeypatch.setattr(get_settings(), "EMAIL_BATCH_SIZE", 5)
    for _ in range(8):
        await queue_email(db)
    active, maximum = 0, 0

    async def send(message):
        nonlocal active, maximum
        active += 1
        maximum = max(maximum, active)
        await asyncio.sleep(0.02)
        active -= 1

    assert await dispatch_outbox(db, send=send) == 5
    assert maximum == 2
    assert await db.outbox.count_documents({"status": "PENDING"}) == 3
    assert await db.outbox.count_documents({"status": "SENDING"}) == 0


async def test_cancelled_email_dispatch_recovers_after_lease_expiry(live_env):
    _, db, _ = live_env
    row = await queue_email(db)
    sending = asyncio.Event()
    ids = []

    async def interrupted_send(message):
        ids.append(message["Message-ID"])
        sending.set()
        await asyncio.Event().wait()

    task = asyncio.create_task(dispatch_outbox(db, send=interrupted_send))
    try:
        await asyncio.wait_for(sending.wait(), 5)
    finally:
        await stop_task(task)
    stored = await db.outbox.find_one({"_id": row["_id"]})
    assert stored["status"] == "SENDING" and stored["payload"]
    send = AsyncMock()
    assert await dispatch_outbox(db, send=send) == 0
    clock.set_now(stored["lease_until"] + timedelta(seconds=1))
    assert await dispatch_outbox(db, send=send) == 1
    assert send.call_args.args[0]["Message-ID"] == ids[0]
    assert (await db.outbox.find_one({"_id": row["_id"]}))["payload"] == {}


@pytest.mark.parametrize("fail_old_sender", [False, True])
async def test_stale_email_owner_cannot_overwrite_reclaimed_delivery(live_env, fail_old_sender):
    _, db, _ = live_env
    row = await queue_email(db)
    sending, finish = asyncio.Event(), asyncio.Event()

    async def old_send(message):
        sending.set()
        await finish.wait()
        if fail_old_sender:
            raise RuntimeError("old transport failed")

    old = asyncio.create_task(dispatch_outbox(db, send=old_send))
    try:
        await asyncio.wait_for(sending.wait(), 5)
        stored = await db.outbox.find_one({"_id": row["_id"]})
        clock.set_now(stored["lease_until"] + timedelta(seconds=1))
        assert await dispatch_outbox(db, send=AsyncMock()) == 1
        finish.set()
        assert await old == 0
    finally:
        await stop_task(old)
    stored = await db.outbox.find_one({"_id": row["_id"]})
    assert stored["status"] == "SENT" and stored["payload"] == {} and stored["attempts"] == 2


async def test_concurrent_dispatchers_claim_each_email_once(live_env):
    _, db, _ = live_env
    for _ in range(4):
        await queue_email(db)
    send = AsyncMock()
    counts = await asyncio.gather(dispatch_outbox(db, send=send), dispatch_outbox(db, send=send))
    assert sum(counts) == 4 and send.await_count == 4


@pytest.mark.parametrize("payload", [None, "legacy-invalid-payload"])
async def test_malformed_email_does_not_cancel_other_deliveries(live_env, payload):
    _, db, _ = live_env
    bad = await queue_email(db, payload=payload)
    await queue_email(db)
    assert await dispatch_outbox(db, send=AsyncMock()) == 1
    stored = await db.outbox.find_one({"_id": bad["_id"]})
    assert stored["status"] == "FAILED" and stored["payload"] == {}
    assert await db.outbox.count_documents({"status": "SENDING"}) == 0


async def test_retry_health_is_visible_without_secret_payloads(live_env, caplog):
    _, db, _ = live_env
    row = await queue_email(db)
    assert (
        await dispatch_outbox(
            db, send=AsyncMock(side_effect=RuntimeError("secret-link SMTP password"))
        )
        == 0
    )
    await record_outbox_stats(db)
    stats = await db.job_locks.find_one({"job_name": "email_outbox"})
    stored = await db.outbox.find_one({"_id": row["_id"]})
    assert stats["counts"]["PENDING"] == 1
    assert stats["pending_retries"] == 1
    assert stats["oldest_pending_at"] == stored["created_at"]
    assert stored["last_failed_at"] and stored["last_error_type"] == "RuntimeError"
    assert "secret-link" not in caplog.text and "SMTP password" not in caplog.text


async def test_failing_job_isolated_from_other_jobs_and_retains_health_on_recovery(
    live_env, caplog
):
    _, db, _ = live_env
    failed, healthy = asyncio.Event(), asyncio.Event()

    async def failure():
        failed.set()
        raise RuntimeError("secret-link")

    async def success():
        healthy.set()

    task = asyncio.create_task(
        run_jobs(db, "test_worker", [("broken", failure, 30), ("healthy", success, 30)], 5)
    )
    try:
        await asyncio.wait_for(asyncio.gather(failed.wait(), healthy.wait()), 5)

        async def recorded():
            return await db.job_locks.find_one(
                {"job_name": "test_worker:broken", "status": "FAILED"}
            )

        await wait_until(recorded)
    finally:
        await stop_task(task)
    assert await run_job(db, "test_worker:broken", success, 5)
    row = await db.job_locks.find_one({"job_name": "test_worker:broken"})
    assert row["last_success_at"] and row["last_failure_at"]
    assert row["failures"] == 1 and row["successes"] == 1 and row["last_duration_seconds"] >= 0
    assert "secret-link" not in caplog.text


async def test_hanging_job_times_out_without_hiding_failure(live_env):
    _, db, _ = live_env
    assert not await run_job(db, "test:hang", lambda: asyncio.Event().wait(), 0.1)
    row = await db.job_locks.find_one({"job_name": "test:hang"})
    assert row["status"] == "FAILED" and row["last_failure_type"] == "TimeoutError"


async def test_scheduler_keeps_other_jobs_running_while_one_is_hung(live_env):
    _, db, _ = live_env
    blocked, healthy = asyncio.Event(), asyncio.Event()

    async def hang():
        blocked.set()
        await asyncio.Event().wait()

    async def success():
        await blocked.wait()
        healthy.set()

    task = asyncio.create_task(
        run_jobs(db, "isolated", [("hung", hang, 30), ("healthy", success, 30)], 5)
    )
    try:
        await asyncio.wait_for(healthy.wait(), 5)
        assert await db.job_locks.find_one({"job_name": "isolated:hung", "status": "RUNNING"})
    finally:
        await stop_task(task)
    assert await db.job_locks.find_one({"job_name": "isolated:hung", "status": "INTERRUPTED"})


async def test_cleanup_cannot_be_undone_by_an_inflight_email(live_env):
    _, db, _ = live_env
    row = await queue_email(db)
    sending, finish = asyncio.Event(), asyncio.Event()

    async def send(message):
        sending.set()
        await finish.wait()

    task = asyncio.create_task(dispatch_outbox(db, send=send))
    try:
        await asyncio.wait_for(sending.wait(), 5)
        clock.set_now(row["expires_at"] + timedelta(seconds=1))
        assert await cleanup_expired_outbox(db) == 1
        finish.set()
        assert await task == 0
    finally:
        await stop_task(task)
    stored = await db.outbox.find_one({"_id": row["_id"]})
    assert stored["status"] == "EXPIRED" and stored["payload"] == {}


async def test_workers_start_as_separate_processes_and_settle_backlog_after_restart(live_env):
    client, db, _ = live_env
    _, _, cid, students, _, hold = await allocated(live_env)
    assert (
        await client.post(f"/api/v1/allotments/{hold['_id']}/accept", headers=students[0])
    ).status_code == 200
    await worker.run_close_cycle_check(db, db.client)
    env = {
        **os.environ,
        "MONGO_URI": get_settings().MONGO_URI,
        "MONGO_DB": db.name,
        "SMTP_HOST": "",
    }
    root = str(Path(__file__).resolve().parents[2])
    processes = []

    async def launch(module):
        process = await asyncio.create_subprocess_exec(
            sys.executable,
            "-m",
            module,
            cwd=root,
            env=env,
            stdout=asyncio.subprocess.DEVNULL,
            stderr=asyncio.subprocess.DEVNULL,
        )
        processes.append(process)
        return process

    async def stop(process):
        if process.returncode is None:
            process.terminate()
            try:
                await asyncio.wait_for(process.wait(), 5)
            except TimeoutError:
                process.kill()
                await process.wait()

    async def settled(cycle_id):
        return await db.cycles.find_one({"_id": ObjectId(cycle_id), "status": "SETTLED"})

    try:
        lifecycle = await launch("app.worker")
        email = await launch("app.email_worker")
        await wait_until(lambda: settled(cid))
        for name in ("worker_heartbeat", "email_worker_heartbeat"):
            await wait_until(lambda: db.job_locks.find_one({"job_name": name}))
        assert (
            lifecycle.pid != email.pid and lifecycle.returncode is None and email.returncode is None
        )
        await stop(lifecycle)
        backlog = ObjectId()
        await db.cycles.insert_one({"_id": backlog, "status": "CLOSED", "policy": {}})
        await launch("app.worker")
        await wait_until(lambda: settled(str(backlog)))
        assert await db.credit_ledger.count_documents({"cycle_id": cid}) == 1
    finally:
        for process in processes:
            await stop(process)
