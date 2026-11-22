"""Retryable email outbox delivery with expiring, single-purpose links."""

from datetime import timedelta
from email.message import EmailMessage

import aiosmtplib
from pymongo import ReturnDocument

from app.core import clock
from app.core.config import get_settings


async def dispatch_outbox(db, send=None):
    settings = get_settings()
    if send is None and not settings.SMTP_HOST:
        return 0
    sent = 0
    for _ in range(100):
        now = clock.now()
        row = await db["outbox"].find_one_and_update(
            {
                "$or": [
                    {"status": "PENDING", "next_attempt_at": {"$lte": now}},
                    {"status": "SENDING", "lease_until": {"$lte": now}},
                ]
            },
            {
                "$set": {
                    "status": "SENDING",
                    "lease_until": now + timedelta(minutes=2),
                },
                "$inc": {"attempts": 1},
            },
            return_document=ReturnDocument.AFTER,
        )
        if not row:
            break
        if row.get("expires_at") and row["expires_at"] <= now:
            await db["outbox"].update_one(
                {"_id": row["_id"]}, {"$set": {"status": "EXPIRED", "payload": {}}}
            )
            continue
        if not row.get("payload", {}).get("url"):
            # Retire legacy prefix-only events: they cannot produce a usable link.
            await db["outbox"].update_one(
                {"_id": row["_id"]}, {"$set": {"status": "FAILED", "payload": {}}}
            )
            continue
        message = EmailMessage()
        message["From"] = settings.SMTP_FROM
        message["To"] = row["to"]
        message["Subject"] = (
            "FairNest account activation"
            if row["payload"]["type"] == "ACTIVATION"
            else "FairNest password reset"
        )
        message["Message-ID"] = f"<{row['_id']}@fairnest>"
        message.set_content(
            f"Follow this link to continue:\n{row['payload']['url']}\n\nThis link expires and can only be used once."
        )
        try:
            if send:
                await send(message)
            else:
                await aiosmtplib.send(
                    message,
                    hostname=settings.SMTP_HOST,
                    port=settings.SMTP_PORT,
                    username=settings.SMTP_USER or None,
                    password=settings.SMTP_PASSWORD or None,
                    start_tls=settings.SMTP_STARTTLS,
                    timeout=30,
                )
        except Exception:
            # Never record an exception that might expose the link or SMTP credentials.
            await db["outbox"].update_one(
                {"_id": row["_id"]},
                {
                    "$set": {
                        "status": "PENDING",
                        "next_attempt_at": now
                        + timedelta(seconds=min(3600, 30 * 2 ** min(row["attempts"], 7))),
                    }
                },
            )
        else:
            await db["outbox"].update_one(
                {"_id": row["_id"]},
                {"$set": {"status": "SENT", "sent_at": now, "payload": {}}},
            )
            sent += 1
    return sent
