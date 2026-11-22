"""Background worker: runs periodic allotment & cycle lifecycle jobs."""

from __future__ import annotations

import asyncio
import logging
from datetime import timedelta

from bson import ObjectId
from pymongo import ReturnDocument

from app.core import clock as _clock
from app.core.config import get_settings
from app.core.logging import configure_logging
from app.db.client import connect_db, get_client, get_db
from app.db.indexes import create_indexes
from app.db.transactions import transactional
from app.db.validators import create_validators
from app.jobs.runner import run_jobs

logger = logging.getLogger(__name__)

FAST_INTERVAL = 30  # seconds


async def run_expire_holds(db, client):
    from app.repositories.core_repos import list_expired_held, try_extend_grace
    from app.services.allotment_service import run_cascade

    now = _clock.now()
    expired = await list_expired_held(db, now)
    for allotment in expired:
        allotment_id = str(allotment["_id"])
        grace_minutes = 10
        # Atomic one-time grace extension if pending members exist
        extended = await try_extend_grace(
            db,
            allotment_id,
            new_expires_at=allotment["expires_at"] + timedelta(minutes=grace_minutes),
            now=now,
        )
        if extended:
            logger.info("Grace extended for allotment %s", allotment_id)
            continue

        from app.services.allotment_service import expire_hold

        if await expire_hold(db, allotment_id):
            await run_cascade(db, client, allotment["cycle_id"], actor_id="system")


async def run_hold_reminders(db, now=None, reminder_hours: int | None = None) -> int:
    """Commit each hold's reminder notifications and completion marker together."""
    now = now or _clock.now()
    hours = reminder_hours if reminder_hours is not None else get_settings().HOLD_REMINDER_HOURS
    if hours <= 0:
        return 0
    horizon = now + timedelta(hours=hours)
    candidates = (
        await db["allotments"]
        .find(
            {
                "status": "HELD",
                "expires_at": {"$gt": now, "$lte": horizon},
                "reminder_sent_at": None,
            },
            {"_id": 1},
        )
        .to_list(length=1000)
    )
    sent = 0
    for candidate in candidates:
        sent += await _remind_hold(db, candidate["_id"], now, horizon)
    return sent


@transactional
async def _remind_hold(db, allotment_id, now, horizon):
    from app.repositories.core_repos import create_notification

    allotment = await db["allotments"].find_one_and_update(
        {
            "_id": allotment_id,
            "status": "HELD",
            "expires_at": {"$gt": now, "$lte": horizon},
            "reminder_sent_at": None,
        },
        {"$set": {"reminder_sent_at": now}},
        return_document=ReturnDocument.AFTER,
    )
    if not allotment:
        return 0
    minutes_left = max(1, int((allotment["expires_at"] - now).total_seconds() // 60))
    left = (
        f"{minutes_left // 60}h {minutes_left % 60}m" if minutes_left >= 60 else f"{minutes_left}m"
    )
    room = "your offered room"
    room_id = allotment.get("room_id")
    if room_id and ObjectId.is_valid(str(room_id)):
        room_doc = await db["rooms"].find_one({"_id": ObjectId(str(room_id))}, {"room_no": 1})
        if room_doc and room_doc.get("room_no"):
            room = f"room {room_doc['room_no']}"
    sent = 0
    for member in allotment.get("members", []):
        if member.get("accept_status") != "PENDING":
            continue
        await create_notification(
            db,
            {
                "user_id": member["user_id"],
                "type": "HOLD_EXPIRING_SOON",
                "title": "Action needed: room hold expiring soon",
                "body": f"Only {left} left to accept {room}. If every member has not accepted before the deadline, the room is released to the waitlist.",
                "allotment_id": str(allotment_id),
                "reminder_generation": allotment.get("reminder_generation", 0),
                "read": False,
            },
        )
        sent += 1
    return sent


async def run_open_window(db, client):
    from app.repositories.catalogue import get_scheduled_to_open
    from app.services.cycle_service import open_cycle_impl

    now = _clock.now()
    cycles = await get_scheduled_to_open(db, now)
    failures = 0
    for cycle in cycles:
        cycle_id = str(cycle["_id"])
        try:
            await open_cycle_impl(db, client, cycle_id, "system", allowed_from=("SCHEDULED",))
            logger.info("Cycle %s opened automatically", cycle_id)
        except Exception as exc:
            failures += 1
            logger.error("Failed opening scheduled cycle %s (%s)", cycle_id, type(exc).__name__)
    if failures:
        raise RuntimeError("Scheduled cycle opening failed")


async def run_close_window(db, client):
    from app.repositories.catalogue import get_open_to_close
    from app.services.cycle_service import close_window_impl

    now = _clock.now()
    cycles = await get_open_to_close(db, now)
    failures = 0
    for cycle in cycles:
        cycle_id = str(cycle["_id"])
        try:
            await close_window_impl(db, client, cycle_id, "system")
            logger.info("Cycle %s window closed automatically", cycle_id)
        except Exception as exc:
            failures += 1
            logger.warning("Close window failed for %s (%s)", cycle_id, type(exc).__name__)
    if failures:
        raise RuntimeError("Application window closing failed")


def _no_waitlisted_can_fit(cycle: dict, waitlisted: list[dict], available_inv: list[dict]) -> bool:
    if not waitlisted:
        return True
    fill_rule = cycle.get("policy", {}).get("fill_rule", "EXACT")
    avail_by_id = {inv["room_id"]: inv for inv in available_inv}
    for app in waitlisted:
        gsize = int(app.get("group_size", 1))
        if app.get("fallback") == "ANY_ELIGIBLE":
            for inv in available_inv:
                cap = int(inv["capacity"])
                if (fill_rule == "EXACT" and cap == gsize) or (
                    fill_rule == "AT_MOST" and gsize <= cap
                ):
                    return False
        for ch in app.get("ranked_choices", []):
            kind = ch.get("kind", "ROOM")
            if kind == "ROOM":
                inv = avail_by_id.get(ch.get("room_id"))
                if inv:
                    cap = int(inv["capacity"])
                    if (fill_rule == "EXACT" and cap == gsize) or (
                        fill_rule == "AT_MOST" and gsize <= cap
                    ):
                        return False
            elif kind == "FLOOR":
                fno = ch.get("floor_no")
                for inv in available_inv:
                    if inv.get("floor_no") == fno:
                        cap = int(inv["capacity"])
                        if (fill_rule == "EXACT" and cap == gsize) or (
                            fill_rule == "AT_MOST" and gsize <= cap
                        ):
                            return False
    return True


async def run_close_cycle_check(db, client):
    """Close ALLOTMENT_ACTIVE cycles if all rooms consumed, deadline reached, or nothing can fit."""
    from app.repositories.catalogue import (
        count_inventory_by_status,
        list_cycles,
        list_inventory,
    )
    from app.repositories.core_repos import list_waitlisted_by_cycle

    cycles = await list_cycles(db, status="ALLOTMENT_ACTIVE")
    now = _clock.now()
    for cycle in cycles:
        cycle_id = str(cycle["_id"])
        counts = await count_inventory_by_status(db, cycle_id)
        available = counts.get("AVAILABLE", 0)
        held = counts.get("HELD", 0)

        should_close = False
        reason = ""
        final_deadline = cycle.get("final_deadline_at")

        if available == 0 and held == 0:
            should_close = True
            reason = "all rooms consumed"
        elif final_deadline and now >= final_deadline:
            should_close = True
            reason = "final deadline reached"
        elif held == 0:
            waitlisted = await list_waitlisted_by_cycle(db, cycle_id)
            avail_inv = await list_inventory(db, cycle_id, status="AVAILABLE")
            if _no_waitlisted_can_fit(cycle, waitlisted, avail_inv):
                should_close = True
                reason = "no remaining waitlist group fits available rooms"

        if should_close:
            from app.services.allotment_service import finalize_cycle

            await finalize_cycle(
                db,
                cycle_id,
                deadline=bool(final_deadline and now >= final_deadline),
                automatic=True,
            )
            logger.info("Cycle %s closed (%s)", cycle_id, reason)


async def run_invariant_check(db):
    violations = []
    inventory = (
        await db["room_inventory"]
        .find({"status": {"$in": ["HELD", "CONFIRMED"]}})
        .to_list(length=5000)
    )
    for inv in inventory:
        active_allotments = await db["allotments"].count_documents(
            {"cycle_id": inv["cycle_id"], "room_id": inv["room_id"], "is_active": True}
        )
        if active_allotments != 1:
            violations.append(
                f"Room {inv['room_id']} in cycle {inv['cycle_id']} "
                f"has status {inv['status']} but {active_allotments} active allotments"
            )
    available = await db["room_inventory"].find({"status": "AVAILABLE"}).to_list(length=5000)
    for inv in available:
        active_allotments = await db["allotments"].count_documents(
            {"cycle_id": inv["cycle_id"], "room_id": inv["room_id"], "is_active": True}
        )
        if active_allotments > 0:
            violations.append(
                f"AVAILABLE room {inv['room_id']} has {active_allotments} active allotments"
            )
    if violations:
        logger.critical("INVARIANT VIOLATIONS DETECTED: %s", violations)
    else:
        logger.debug("Invariant check passed")
    return violations


async def recover_lifecycle_claims(db):
    cutoff = _clock.now() - timedelta(minutes=5)
    for old, restored in [
        ("ALLOCATING", "APPLICATIONS_CLOSED"),
        ("APPLICATIONS_OPEN_PENDING", "SCHEDULED"),
    ]:
        async for cycle in db["cycles"].find({"status": old, "updated_at": {"$lt": cutoff}}):
            await db["cycles"].update_one(
                {"_id": cycle["_id"], "status": old},
                {"$set": {"status": restored, "updated_at": _clock.now()}},
            )


async def run_settlement(db, client):
    from app.services.allotment_service import settle_cycle

    async for cycle in db["cycles"].find({"status": "CLOSED"}):
        await settle_cycle(db, client, str(cycle["_id"]))


async def run_cascades(db, client):
    from app.services.allotment_service import run_cascade

    async for cycle in db["cycles"].find({"status": "ALLOTMENT_ACTIVE"}):
        await run_cascade(db, client, str(cycle["_id"]))


def lifecycle_jobs(db, client):
    from app.services.email_service import cleanup_expired_outbox

    # Each job has its own schedule and failure boundary. Durable state is the queue.
    return [
        ("recover_lifecycle_claims", lambda: recover_lifecycle_claims(db), FAST_INTERVAL),
        ("hold_reminders", lambda: run_hold_reminders(db), FAST_INTERVAL),
        ("expire_holds", lambda: run_expire_holds(db, client), FAST_INTERVAL),
        ("open_windows", lambda: run_open_window(db, client), FAST_INTERVAL),
        ("close_windows", lambda: run_close_window(db, client), FAST_INTERVAL),
        ("cascades", lambda: run_cascades(db, client), FAST_INTERVAL),
        ("close_cycles", lambda: run_close_cycle_check(db, client), FAST_INTERVAL),
        ("settlement", lambda: run_settlement(db, client), FAST_INTERVAL),
        ("email_cleanup", lambda: cleanup_expired_outbox(db), FAST_INTERVAL),
        ("invariant_check", lambda: run_invariant_check(db), 600),
    ]


async def main():
    from app.db.client import close_db

    settings = get_settings()
    configure_logging(settings.LOG_LEVEL)
    await connect_db(settings.MONGO_URI)
    try:
        db = get_db(settings.MONGO_DB)
        await create_indexes(db)
        await create_validators(db)
        await run_jobs(
            db, "worker", lifecycle_jobs(db, get_client()), settings.WORKER_JOB_TIMEOUT_SECONDS
        )
    finally:
        await close_db()


if __name__ == "__main__":
    asyncio.run(main())
