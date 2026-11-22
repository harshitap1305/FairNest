"""Synthetic-only database probes shared by native and Docker HA drills."""

import asyncio
import hashlib
import json
import os
import secrets
import sys
from datetime import UTC, datetime, timedelta
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from bson import ObjectId
from pymongo import AsyncMongoClient

from app.core.security import create_access_token
from app.db.indexes import create_indexes
from app.db.validators import create_validators


async def probe(action, db):
    if not db.name.startswith("fairnest_ha_drill_"):
        raise ValueError("Drills require a dedicated fairnest_ha_drill_* database")
    if action == "seed":
        await create_indexes(db)
        await create_validators(db)
        now = datetime.now(UTC)
        admin, student1, student2, hostel, cycle = (ObjectId() for _ in range(5))
        seed = secrets.token_bytes(32)
        await db.users.insert_many(
            [
                {
                    "_id": uid,
                    "email": f"synthetic-{i}@university.edu",
                    "name": "Synthetic",
                    "role": "SUPER_ADMIN" if i == 0 else "STUDENT",
                    "status": "ACTIVE",
                    "token_version": 0,
                    "hostel_ids": [str(hostel)],
                    "gender": "M",
                    "year": 1,
                }
                for i, uid in enumerate([admin, student1, student2])
            ]
        )
        await db.hostels.insert_one(
            {
                "_id": hostel,
                "code": "DRILL",
                "name": "Synthetic drill",
                "allowed_gender": "ANY",
                "active": True,
            }
        )
        await db.cycles.insert_one(
            {
                "_id": cycle,
                "hostel_id": str(hostel),
                "name": "Recovery drill",
                "status": "APPLICATIONS_CLOSED",
                "policy": {},
                "freeze_hours": 48,
                "seed_secret": seed.hex(),
                "seed_commitment": hashlib.sha256(seed).hexdigest(),
                "updated_at": now,
                "final_deadline_at": now + timedelta(days=3),
            }
        )
        for i, uid in enumerate([student1, student2]):
            room, group = ObjectId(), ObjectId()
            await db.rooms.insert_one(
                {
                    "_id": room,
                    "hostel_id": str(hostel),
                    "floor_no": 1,
                    "room_no": str(101 + i),
                    "capacity": 1,
                    "status": "ACTIVE",
                }
            )
            await db.room_inventory.insert_one(
                {
                    "cycle_id": str(cycle),
                    "room_id": str(room),
                    "hostel_id": str(hostel),
                    "floor_no": 1,
                    "capacity": 1,
                    "status": "AVAILABLE",
                    "is_live": True,
                    "version": 0,
                }
            )
            await db.groups.insert_one(
                {"_id": group, "cycle_id": str(cycle), "leader_id": str(uid), "status": "LOCKED"}
            )
            await db.memberships.insert_one(
                {
                    "cycle_id": str(cycle),
                    "group_id": str(group),
                    "user_id": str(uid),
                    "status": "ACCEPTED",
                }
            )
            await db.credit_accounts.insert_one({"user_id": str(uid), "credits": 3})
            await db.applications.insert_one(
                {
                    "cycle_id": str(cycle),
                    "group_id": str(group),
                    "member_ids": [str(uid)],
                    "group_size": 1,
                    "status": "SUBMITTED",
                    "ranked_choices": [{"kind": "ROOM", "room_id": str(room)}],
                    "fallback": "NONE",
                    "tier": 1,
                    "weight": 4,
                }
            )
        return {
            "cycle": str(cycle),
            "admin_token": create_access_token(str(admin), "SUPER_ADMIN", 0),
            "student_tokens": {
                str(uid): create_access_token(str(uid), "STUDENT", 0)
                for uid in [student1, student2]
            },
        }
    if action == "state":
        return {
            "confirmed": await db.allotments.count_documents({"status": "CONFIRMED"}),
            "holds": [
                {"id": str(a["_id"]), "user": a["members"][0]["user_id"]}
                async for a in db.allotments.find({"is_active": True})
            ],
            "primary": (await db.client.admin.command("hello"))["primary"],
        }
    if action == "stepdown":
        try:
            await db.client.admin.command({"replSetStepDown": 5, "force": True})
        except Exception:
            pass
        return {"requested": True}
    if action == "inject":
        now = datetime.now(UTC)
        await db.allotments.insert_one(
            {
                "status": "HELD",
                "expires_at": now - timedelta(minutes=5),
                "is_active": False,
                "ops_drill": True,
            }
        )
        await db.outbox.insert_one(
            {
                "to": "synthetic@university.edu",
                "status": "PENDING",
                "attempts": 0,
                "created_at": now - timedelta(minutes=10),
                "next_attempt_at": now,
                "expires_at": now + timedelta(hours=1),
                "payload": {"type": "ACTIVATION", "url": "https://synthetic.invalid/activate"},
                "ops_drill": True,
            }
        )
        await db.credit_accounts.insert_one(
            {"user_id": "synthetic-fault", "credits": -1, "ops_drill": True},
            bypass_document_validation=True,
        )
        from app.worker import run_invariant_check

        return {"violations": len(await run_invariant_check(db))}
    if action == "clear":
        for name in ("allotments", "outbox", "credit_accounts"):
            await db[name].delete_many({"ops_drill": True})
        from app.worker import run_invariant_check

        return {"violations": len(await run_invariant_check(db))}
    raise ValueError("Unknown probe")


async def main():
    uri = os.environ.get("MONGO_URI") or os.environ.get("BACKUP_MONGO_URI")
    async with AsyncMongoClient(
        uri, tz_aware=True, w="majority", serverSelectionTimeoutMS=5000
    ) as client:
        print(json.dumps(await probe(sys.argv[1], client[os.environ["MONGO_DB"]])))


if __name__ == "__main__":
    asyncio.run(main())
