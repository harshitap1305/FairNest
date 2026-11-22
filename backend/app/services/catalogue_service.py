"""Catalogue service: room list parsing and availability summary."""

from __future__ import annotations

import re

from app.core.errors import ConflictError, NotFoundError, ValidationError
from app.db.transactions import transactional
from app.repositories import catalogue as cat_repo
from app.repositories import core_repos as repo

_VALID_ROOM_NO = re.compile(r"^[A-Z0-9\-/]{1,10}$")


def parse_room_list(raw: str) -> list[dict]:
    """
    Split a comma-separated string of room numbers, strip whitespace,
    skip empty tokens, deduplicate, and return a list of dicts.

    Returns:
        list of {"room_no": str, "is_duplicate": bool}
    """
    tokens = [t.strip() for t in re.split(r"[,\n]", raw or "") if t.strip()]
    seen: set[str] = set()
    result: list[dict] = []

    for token in tokens:
        no = token.split(":", 1)[0].strip().upper()
        is_dup = no in seen
        seen.add(no)
        result.append({"room_no": no, "is_duplicate": is_dup})

    return result


def parse_room_entries(
    room_numbers: str,
    default_capacity: int,
    *,
    max_tokens: int = 200,
) -> tuple[list[dict], list[str], list[dict]]:
    """
    Parse comma/newline-separated room entries (supporting '203:3' capacity overrides).
    Returns (parsed_rooms, duplicates_in_input, invalid).
    """
    tokens = [t.strip() for t in re.split(r"[,\n]", room_numbers or "") if t.strip()]
    if len(tokens) > max_tokens:
        from app.core.errors import ValidationError

        raise ValidationError(f"Maximum {max_tokens} rooms per batch (got {len(tokens)})")

    seen: set[str] = set()
    dups: list[str] = []
    parsed: list[dict] = []
    invalid: list[dict] = []

    for token in tokens:
        capacity = default_capacity
        if ":" in token:
            parts = token.split(":", 1)
            token_no = parts[0].strip().upper()
            try:
                capacity = int(parts[1].strip())
                if capacity < 1 or capacity > 8:
                    invalid.append({"token": token, "reason": "Capacity must be 1-8"})
                    continue
            except ValueError:
                invalid.append({"token": token, "reason": "Invalid capacity"})
                continue
        else:
            token_no = token.upper()

        if not _VALID_ROOM_NO.match(token_no):
            invalid.append({"token": token, "reason": "Invalid characters or length"})
            continue

        if token_no in seen:
            dups.append(token_no)
            continue

        seen.add(token_no)
        parsed.append({"room_no": token_no, "capacity": capacity})

    return parsed, dups, invalid


async def get_availability_summary(db, cycle_id: str) -> dict:
    """Query room_inventory for the given cycle and return a summary of bed counts."""
    pipeline = [
        {"$match": {"cycle_id": cycle_id}},
        {"$group": {"_id": "$status", "beds": {"$sum": "$capacity"}}},
    ]
    cursor = await db["room_inventory"].aggregate(pipeline)
    rows = await cursor.to_list(length=20)
    counts: dict[str, int] = {row["_id"]: row["beds"] for row in rows}

    total = sum(counts.values())
    occupied = counts.get("CONFIRMED", 0)
    held = counts.get("HELD", 0)
    available = counts.get("AVAILABLE", 0)

    return {
        "total_beds": total,
        "occupied_beds": occupied,
        "available_beds": available,
        "held_beds": held,
    }


@transactional
async def update_room(db, room_id: str, body: dict, user: dict) -> dict:
    """Edit catalogue and live inventory atomically, coordinated with release opening."""
    room = await cat_repo.get_room(db, room_id)
    if not room:
        raise NotFoundError("Room not found")
    await cat_repo.lock_rooms(db, [room_id])

    allowed_fields = {"status", "capacity", "features", "room_no"}
    update = {k: v for k, v in body.items() if k in allowed_fields}
    if not update:
        return {"message": "No changes"}

    if "status" in update and update["status"] not in ("ACTIVE", "MAINTENANCE"):
        raise ValidationError("Status must be ACTIVE or MAINTENANCE")
    if "capacity" in update:
        try:
            cap = int(update["capacity"])
        except (ValueError, TypeError, OverflowError) as exc:
            raise ValidationError("Capacity must be an integer between 1 and 8") from exc
        if cap < 1 or cap > 8:
            raise ValidationError("Capacity must be 1-8")
        update["capacity"] = cap
        if cap != room["capacity"] and await db["room_inventory"].find_one(
            {"room_id": room_id, "is_live": True}
        ):
            raise ConflictError(
                "Capacity cannot change while the room belongs to a live release",
                code="ROOM_IN_LIVE_RELEASE",
            )

    # Guard against altering rooms with active HELD/CONFIRMED allotments
    if update.get("status") == "MAINTENANCE":
        live_busy = await db["room_inventory"].find_one(
            {
                "room_id": room_id,
                "is_live": True,
                "status": {"$in": ["HELD", "CONFIRMED"]},
            }
        )
        if live_busy:
            raise ConflictError(
                "Room has an active HELD or CONFIRMED allotment; use Revoke and block room to mark it unavailable",
                code="ROOM_BUSY",
            )
        await db["room_inventory"].update_many(
            {"room_id": room_id, "is_live": True, "status": "AVAILABLE"},
            {"$set": {"status": "BLOCKED"}, "$inc": {"version": 1}},
        )
    elif update.get("status") == "ACTIVE":
        await db["room_inventory"].update_many(
            {"room_id": room_id, "is_live": True, "status": "BLOCKED"},
            {"$set": {"status": "AVAILABLE"}, "$inc": {"version": 1}},
        )

    await cat_repo.update_room(db, room_id, update)
    await repo.create_audit_log(
        db,
        {
            "actor_id": str(user["_id"]),
            "role": user["role"],
            "action": "UPDATE_ROOM",
            "target_type": "room",
            "target_id": room_id,
            "before": {"status": room.get("status"), "capacity": room.get("capacity")},
            "after": update,
            "request_id": "",
            "ip": "",
        },
    )
    return {"message": "Room updated"}
