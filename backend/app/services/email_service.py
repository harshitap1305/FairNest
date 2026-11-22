"""Bounded, leased email delivery with retry fencing and expiring link cleanup."""

import asyncio
import itertools
import logging
import ssl
import uuid
from datetime import timedelta
from email.message import EmailMessage

import aiosmtplib
from pymongo import ReturnDocument

from app.core import clock
from app.core.config import get_settings

logger = logging.getLogger(__name__)


async def send_message(message, settings=None):
    """Use explicit STARTTLS or implicit TLS, always verifying server certificates."""
    settings = settings or get_settings()
    context = ssl.create_default_context(cafile=settings.SMTP_TLS_CA_FILE or None)
    async with asyncio.timeout(settings.EMAIL_SEND_TIMEOUT_SECONDS):
        return await aiosmtplib.send(
            message,
            hostname=settings.SMTP_HOST,
            port=settings.SMTP_PORT,
            username=settings.SMTP_USER or None,
            password=settings.SMTP_PASSWORD or None,
            start_tls=settings.SMTP_STARTTLS,
            use_tls=settings.SMTP_USE_TLS,
            tls_context=context,
            validate_certs=True,
            timeout=settings.EMAIL_SEND_TIMEOUT_SECONDS,
        )


async def cleanup_expired_outbox(db):
    """Retire expired work even with no SMTP host or a future retry/active lease."""
    expired = {"expires_at": {"$lte": clock.now()}}
    result = await db["outbox"].update_many(
        {**expired, "status": {"$in": ["PENDING", "SENDING"]}},
        {
            "$set": {"status": "EXPIRED", "payload": {}},
            "$unset": {"lease_id": "", "lease_until": ""},
        },
    )
    await db["outbox"].update_many({**expired, "payload": {"$ne": {}}}, {"$set": {"payload": {}}})
    return result.modified_count


async def dispatch_outbox(db, send=None):
    settings = get_settings()
    await cleanup_expired_outbox(db)
    if send is None and not settings.SMTP_HOST:
        return 0
    budget = itertools.count()
    timeout = settings.EMAIL_SEND_TIMEOUT_SECONDS

    async def deliver():
        sent = 0
        while next(budget) < settings.EMAIL_BATCH_SIZE:
            now, lease_id = clock.now(), uuid.uuid4().hex
            row = await db["outbox"].find_one_and_update(
                {
                    "$and": [
                        {
                            "$or": [
                                {"status": "PENDING", "next_attempt_at": {"$lte": now}},
                                {"status": "SENDING", "lease_until": {"$lte": now}},
                            ]
                        },
                        {"$or": [{"expires_at": None}, {"expires_at": {"$gt": now}}]},
                    ]
                },
                {
                    "$set": {
                        "status": "SENDING",
                        "lease_id": lease_id,
                        "lease_until": now + timedelta(seconds=max(120, timeout + 30)),
                        "last_attempt_at": now,
                    },
                    "$inc": {"attempts": 1},
                },
                sort=[("next_attempt_at", 1), ("_id", 1)],
                return_document=ReturnDocument.AFTER,
            )
            if not row:
                break
            owned = {"_id": row["_id"], "status": "SENDING", "lease_id": lease_id}
            payload = row.get("payload", {})
            if (
                not isinstance(payload, dict)
                or not payload.get("url")
                or payload.get("type")
                not in (
                    "ACTIVATION",
                    "PASSWORD_RESET",
                )
            ):
                result = await db["outbox"].update_one(
                    owned,
                    {
                        "$set": {
                            "status": "FAILED",
                            "payload": {},
                            "last_error_type": "InvalidPayload",
                        },
                        "$unset": {"lease_id": "", "lease_until": ""},
                    },
                )
                continue
            try:
                message = EmailMessage()
                message["From"] = settings.SMTP_FROM
                message["To"] = row["to"]
                message["Subject"] = (
                    "FairNest account activation"
                    if payload["type"] == "ACTIVATION"
                    else "FairNest password reset"
                )
                message["Message-ID"] = f"<{row['_id']}@fairnest>"
                message.set_content(
                    f"Follow this link to continue:\n{payload['url']}\n\nThis link expires and can only be used once."
                )
                async with asyncio.timeout(timeout):
                    if send:
                        await send(message)
                    else:
                        await send_message(message, settings)
            except Exception as exc:
                failed_at = clock.now()
                result = await db["outbox"].update_one(
                    owned,
                    {
                        "$set": {
                            "status": "PENDING",
                            "last_failed_at": failed_at,
                            "last_error_type": type(exc).__name__,
                            "next_attempt_at": failed_at
                            + timedelta(seconds=min(3600, 30 * 2 ** min(row["attempts"], 7))),
                        },
                        "$unset": {"lease_id": "", "lease_until": ""},
                    },
                )
                if result.modified_count:
                    logger.warning("Email delivery failed (%s); retry queued", type(exc).__name__)
            else:
                result = await db["outbox"].update_one(
                    owned,
                    {
                        "$set": {
                            "status": "SENT",
                            "sent_at": clock.now(),
                            "payload": {},
                            "last_error_type": None,
                        },
                        "$unset": {"lease_id": "", "lease_until": ""},
                    },
                )
                sent += result.modified_count
        return sent

    # Claim work only when a sender is free; queued messages never consume lease time.
    async with asyncio.TaskGroup() as group:
        tasks = [
            group.create_task(deliver())
            for _ in range(min(settings.EMAIL_CONCURRENCY, settings.EMAIL_BATCH_SIZE))
        ]
    return sum(task.result() for task in tasks)


async def record_outbox_stats(db):
    counts = {status: 0 for status in ("PENDING", "SENDING", "SENT", "FAILED", "EXPIRED")}
    async for row in await db["outbox"].aggregate(
        [{"$group": {"_id": "$status", "count": {"$sum": 1}}}]
    ):
        counts[row["_id"]] = row["count"]
    oldest = await db["outbox"].find_one(
        {"status": "PENDING"}, {"created_at": 1}, sort=[("created_at", 1)]
    )
    retrying = await db["outbox"].count_documents({"status": "PENDING", "attempts": {"$gt": 0}})
    await db["job_locks"].update_one(
        {"job_name": "email_outbox"},
        {
            "$set": {
                "observed_at": clock.now(),
                "counts": counts,
                "pending_retries": retrying,
                "oldest_pending_at": oldest.get("created_at") if oldest else None,
                "smtp_configured": bool(get_settings().SMTP_HOST),
            }
        },
        upsert=True,
    )
