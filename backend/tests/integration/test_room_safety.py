"""Room maintenance, release snapshots, and concurrent staff/student actions."""

import asyncio
from unittest.mock import AsyncMock

import pytest
from bson import ObjectId

from app import worker
from app.repositories import catalogue as cat_repo
from app.services import allotment_service
from tests.conftest import auth_headers, seed_user
from tests.integration.test_allotments import _setup_hostel_and_rooms
from tests.integration.test_insights_api import _open_cycle_with_solo_apps, _submit
from tests.integration.test_review_regressions import allocated

REASON = "Unsafe room requires immediate maintenance"


@pytest.mark.parametrize("confirmed", [False, True])
async def test_revoke_and_block_keeps_unsafe_room_out_of_cascade(live_env, confirmed):
    client, db, raw = live_env
    admin, _, cid, students, _, hold = await allocated(live_env)
    aid, rid = str(hold["_id"]), hold["room_id"]
    if confirmed:
        assert (
            await client.post(f"/api/v1/allotments/{aid}/accept", headers=students[0])
        ).status_code == 200
    response = await client.post(
        f"/api/v1/admin/allotments/{aid}/revoke-and-block", headers=admin, json={"reason": REASON}
    )
    assert response.status_code == 200, response.text
    assert response.json()["status"] == "REVOKED" and response.json()["room_blocked"]
    inv = await db.room_inventory.find_one({"cycle_id": cid, "room_id": rid})
    assert inv["status"] == "BLOCKED" and inv["allotment_id"] is None and inv["is_live"]
    assert (await cat_repo.get_room(db, rid))["status"] == "MAINTENANCE"
    assert await db.allotments.count_documents({"room_id": rid, "is_active": True}) == 0
    app = await db.applications.find_one({"cycle_id": cid})
    assert app["status"] == "WAITLISTED" and app["reinsert"]
    assert (
        await db.audit_logs.count_documents({"action": "BLOCK_UNSAFE_ROOM", "target_id": rid}) == 1
    )
    assert (
        await db.audit_logs.count_documents({"action": "REVOKE_AND_BLOCK_ROOM", "target_id": aid})
        == 1
    )
    assert await db.notifications.count_documents({"type": "ALLOTMENT_REVOKED"}) == 1
    assert await worker.run_invariant_check(db) == []
    # Repeating the command cannot duplicate notifications, audits, or offers.
    assert (
        await client.post(
            f"/api/v1/admin/allotments/{aid}/revoke-and-block",
            headers=admin,
            json={"reason": REASON},
        )
    ).status_code == 409
    await allotment_service.settle_cycle(db, raw, cid)
    ledger = await db.credit_ledger.find_one({"cycle_id": cid})
    assert ledger["delta"] == 0


async def test_displaced_application_can_receive_another_safe_room(live_env):
    client, db, _ = live_env
    admin, _, cid, students, rooms = await _open_cycle_with_solo_apps(client, db, 1, "101:1,102:1")
    await _submit(client, cid, students[0], [r["room_id"] for r in rooms])
    assert (
        await client.post(f"/api/v1/admin/cycles/{cid}/close-window", headers=admin)
    ).status_code == 200
    assert (
        await client.post(f"/api/v1/admin/cycles/{cid}/allocate", headers=admin)
    ).status_code == 200
    held = await db.allotments.find_one({"cycle_id": cid, "is_active": True})
    response = await client.post(
        f"/api/v1/admin/allotments/{held['_id']}/revoke-and-block",
        headers=admin,
        json={"reason": REASON},
    )
    assert response.status_code == 200, response.text
    replacement = await db.allotments.find_one({"cycle_id": cid, "is_active": True})
    assert replacement["room_id"] != held["room_id"]
    assert replacement["application_id"] == held["application_id"]
    assert await worker.run_invariant_check(db) == []


@pytest.mark.parametrize("failure", ["notification", "audit"])
async def test_revoke_and_block_rolls_back_all_changes(live_env, monkeypatch, failure):
    client, db, raw = live_env
    _, _, cid, _, _, hold = await allocated(live_env)
    before_notifications = await db.notifications.count_documents({})
    before_audits = await db.audit_logs.count_documents({})
    if failure == "notification":
        monkeypatch.setattr(
            allotment_service.repo,
            "create_notification",
            AsyncMock(side_effect=RuntimeError("injected")),
        )
    else:
        original = allotment_service.repo.create_audit_log

        async def fail_last_audit(db, doc, **kwargs):
            if doc["action"] == "REVOKE_AND_BLOCK_ROOM":
                raise RuntimeError("injected")
            return await original(db, doc, **kwargs)

        monkeypatch.setattr(allotment_service.repo, "create_audit_log", fail_last_audit)
    with pytest.raises(RuntimeError, match="injected"):
        await allotment_service.revoke_allotment(
            db, raw, str(hold["_id"]), REASON, "staff", block_room=True
        )
    assert (await cat_repo.get_room(db, hold["room_id"]))["status"] == "ACTIVE"
    assert (await db.room_inventory.find_one({"cycle_id": cid}))["status"] == "HELD"
    assert (await db.allotments.find_one({"_id": hold["_id"]}))["status"] == "HELD"
    assert (await db.applications.find_one({"cycle_id": cid}))["status"] == "ALLOTTED"
    assert await db.notifications.count_documents({}) == before_notifications
    assert await db.audit_logs.count_documents({}) == before_audits
    assert await worker.run_invariant_check(db) == []
    monkeypatch.undo()
    response = await client.post(
        f"/api/v1/admin/allotments/{hold['_id']}/revoke-and-block",
        headers=(await auth_headers(client, "admin@test.edu")),
        json={"reason": REASON},
    )
    assert response.status_code == 200, response.text
    assert await db.notifications.count_documents({"type": "ALLOTMENT_REVOKED"}) == 1


async def test_room_maintenance_update_rolls_back_when_audit_fails(live_env, monkeypatch):
    client, db, _ = live_env
    admin, _, cid, _, rooms = await _open_cycle_with_solo_apps(client, db, 1, "101:1")
    rid = rooms[0]["room_id"]
    from app.services import catalogue_service

    monkeypatch.setattr(
        catalogue_service.repo,
        "create_audit_log",
        AsyncMock(side_effect=RuntimeError("injected")),
    )
    user = await db.users.find_one({"email": "admin@test.edu"})
    with pytest.raises(RuntimeError, match="injected"):
        await catalogue_service.update_room(db, rid, {"status": "MAINTENANCE"}, user)
    assert (await cat_repo.get_room(db, rid))["status"] == "ACTIVE"
    assert (await db.room_inventory.find_one({"cycle_id": cid}))["status"] == "AVAILABLE"
    monkeypatch.undo()
    response = await client.patch(
        f"/api/v1/admin/rooms/{rid}", headers=admin, json={"status": "MAINTENANCE"}
    )
    assert response.status_code == 200, response.text
    assert (await db.room_inventory.find_one({"cycle_id": cid}))["status"] == "BLOCKED"
    response = await client.patch(
        f"/api/v1/admin/rooms/{rid}", headers=admin, json={"status": "ACTIVE"}
    )
    assert response.status_code == 200, response.text
    assert (await db.room_inventory.find_one({"cycle_id": cid}))["status"] == "AVAILABLE"


async def test_accept_and_cascade_racing_with_block_cannot_reoffer_unsafe_room(live_env):
    client, db, raw = live_env
    admin, _, cid, students, _, hold = await allocated(live_env, n=2)
    owner = None
    for headers in students:
        if (await client.get(f"/api/v1/cycles/{cid}/allotments/mine", headers=headers)).json():
            owner = headers
            break
    assert owner is not None
    aid = str(hold["_id"])
    accepted, blocked, _ = await asyncio.gather(
        client.post(f"/api/v1/allotments/{aid}/accept", headers=owner),
        client.post(
            f"/api/v1/admin/allotments/{aid}/revoke-and-block",
            headers=admin,
            json={"reason": REASON},
        ),
        allotment_service.run_cascade(db, raw, cid),
    )
    assert accepted.status_code in (200, 409)
    assert blocked.status_code == 200, blocked.text
    assert (await db.room_inventory.find_one({"cycle_id": cid}))["status"] == "BLOCKED"
    assert await db.allotments.count_documents({"cycle_id": cid, "is_active": True}) == 0
    assert await worker.run_invariant_check(db) == []


@pytest.mark.parametrize(
    "role,in_scope,expected",
    [("STUDENT", True, 403), ("AUDITOR", True, 403), ("WARDEN", False, 403), ("WARDEN", True, 200)],
)
async def test_revoke_and_block_enforces_role_and_hostel_scope(live_env, role, in_scope, expected):
    client, db, _ = live_env
    _, hid, _, _, _, hold = await allocated(live_env)
    await seed_user(
        db, email="staff@safety.edu", role=role, managed_hostel_ids=[hid] if in_scope else []
    )
    headers = await auth_headers(client, "staff@safety.edu")
    response = await client.post(
        f"/api/v1/admin/allotments/{hold['_id']}/revoke-and-block",
        headers=headers,
        json={"reason": REASON},
    )
    assert response.status_code == expected, response.text


@pytest.mark.parametrize("state", ["AVAILABLE", "HELD", "CONFIRMED", "BLOCKED"])
async def test_capacity_change_rejected_for_every_live_inventory_state(live_env, state):
    client, db, _ = live_env
    if state in ("HELD", "CONFIRMED"):
        admin, _, _, students, rooms, hold = await allocated(live_env)
        if state == "CONFIRMED":
            assert (
                await client.post(f"/api/v1/allotments/{hold['_id']}/accept", headers=students[0])
            ).status_code == 200
    else:
        admin, _, _, _, rooms = await _open_cycle_with_solo_apps(client, db, 1, "101:1")
        if state == "BLOCKED":
            assert (
                await client.patch(
                    f"/api/v1/admin/rooms/{rooms[0]['room_id']}",
                    headers=admin,
                    json={"status": "MAINTENANCE"},
                )
            ).status_code == 200
    rid = rooms[0]["room_id"]
    response = await client.patch(
        f"/api/v1/admin/rooms/{rid}", headers=admin, json={"capacity": 2, "features": ["changed"]}
    )
    assert (
        response.status_code == 409 and response.json()["error"]["code"] == "ROOM_IN_LIVE_RELEASE"
    )
    room = await cat_repo.get_room(db, rid)
    assert room["capacity"] == 1 and room.get("features") != ["changed"]
    assert (
        await client.patch(f"/api/v1/admin/rooms/{rid}", headers=admin, json={"capacity": 1})
    ).status_code == 200


async def test_capacity_can_change_after_settlement_preserving_historical_snapshot(live_env):
    client, db, raw = live_env
    admin, _, cid, students, rooms, hold = await allocated(live_env)
    assert (
        await client.post(f"/api/v1/allotments/{hold['_id']}/accept", headers=students[0])
    ).status_code == 200
    await allotment_service.settle_cycle(db, raw, cid)
    rid = rooms[0]["room_id"]
    assert (
        await client.patch(f"/api/v1/admin/rooms/{rid}", headers=admin, json={"capacity": 2})
    ).status_code == 200
    assert (await cat_repo.get_room(db, rid))["capacity"] == 2
    assert (await db.room_inventory.find_one({"cycle_id": cid}))["capacity"] == 1


async def test_release_opening_retries_snapshot_after_concurrent_capacity_edit(
    live_env, monkeypatch
):
    client, db, _ = live_env
    await seed_user(db, email="admin@safety.edu", role="SUPER_ADMIN")
    admin = await auth_headers(client, "admin@safety.edu")
    hid, _ = await _setup_hostel_and_rooms(client, admin, code="SAFE", room_numbers="101:1")
    room = await db.rooms.find_one({"hostel_id": hid})
    cid = (
        await client.post(
            "/api/v1/admin/cycles", headers=admin, json={"name": "Race", "hostel_id": hid}
        )
    ).json()["_id"]
    snapshot_read, edit_finished = asyncio.Event(), asyncio.Event()
    original = cat_repo.list_rooms_by_hostel

    async def paused_snapshot(*args, **kwargs):
        rooms = await original(*args, **kwargs)
        if not snapshot_read.is_set():
            snapshot_read.set()
            await asyncio.wait_for(edit_finished.wait(), timeout=10)
        return rooms

    monkeypatch.setattr(cat_repo, "list_rooms_by_hostel", paused_snapshot)

    async def edit_capacity():
        await asyncio.wait_for(snapshot_read.wait(), timeout=10)
        try:
            return await client.patch(
                f"/api/v1/admin/rooms/{room['_id']}", headers=admin, json={"capacity": 2}
            )
        finally:
            edit_finished.set()

    opened, edited = await asyncio.gather(
        client.post(f"/api/v1/admin/cycles/{cid}/open", headers=admin), edit_capacity()
    )
    assert edited.status_code == 200, edited.text
    assert opened.status_code == 200, opened.text
    inv = await db.room_inventory.find_one({"cycle_id": cid})
    assert inv["capacity"] == 2
    assert (await db.cycles.find_one({"_id": ObjectId(cid)}))["status"] == "APPLICATIONS_OPEN"
