"""Remaining release, rollback and provisioning acceptance criteria from T1–T27."""

import asyncio
from datetime import timedelta

import pytest
from bson import ObjectId
from pymongo.errors import WriteError

from app import worker
from app.core import clock
from app.services import allocation_service, allotment_service
from tests.conftest import auth_headers, seed_user
from tests.integration.test_allotments import _setup_hostel_and_rooms
from tests.integration.test_insights_api import _open_cycle_with_solo_apps, _submit
from tests.integration.test_review_regressions import allocated


async def inventory_fixture(live_env):
    client, db, _ = live_env
    await seed_user(db, email="root@accept.edu", role="SUPER_ADMIN")
    admin = await auth_headers(client, "root@accept.edu")
    hid, _ = await _setup_hostel_and_rooms(client, admin, code="HACC", room_numbers="101:1")
    return admin, hid


async def test_scheduled_open_extend_reopen_and_post_allocation_lock(live_env):
    client, db, raw = live_env
    admin, hid = await inventory_fixture(live_env)
    await seed_user(db, email="student@accept.edu", hostel_ids=[hid])
    student = await auth_headers(client, "student@accept.edu")
    now = clock.now()
    cid = (
        await client.post(
            "/api/v1/admin/cycles",
            headers=admin,
            json={"name": "Schedule", "hostel_id": hid},
        )
    ).json()["_id"]
    schedule = await client.post(
        f"/api/v1/admin/cycles/{cid}/schedule",
        headers=admin,
        json={
            "apply_open_at": (now + timedelta(hours=2)).isoformat(),
            "apply_close_at": (now + timedelta(hours=3)).isoformat(),
        },
    )
    assert schedule.status_code == 200
    assert (
        await client.post(f"/api/v1/cycles/{cid}/groups", headers=student, json={"solo": True})
    ).json()["error"]["code"] == "WINDOW_NOT_OPEN"
    clock.set_now(now + timedelta(hours=2, seconds=1))
    await worker.run_open_window(db, raw)
    opened = await db.cycles.find_one({"_id": ObjectId(cid)})
    assert opened["status"] == "APPLICATIONS_OPEN"
    extended = await client.post(
        f"/api/v1/admin/cycles/{cid}/extend",
        headers=admin,
        json={
            "new_close_at": (now + timedelta(hours=4)).isoformat(),
            "reason": "Extra application time",
        },
    )
    assert (
        extended.status_code == 200
        and extended.json()["seed_commitment"] == opened["seed_commitment"]
    )
    assert (
        await client.post(
            f"/api/v1/admin/cycles/{cid}/extend",
            headers=admin,
            json={"new_close_at": (now + timedelta(hours=3)).isoformat()},
        )
    ).status_code == 409
    assert (
        await client.post(f"/api/v1/admin/cycles/{cid}/close-window", headers=admin)
    ).status_code == 200
    assert (
        await client.post(
            f"/api/v1/admin/cycles/{cid}/reopen",
            headers=admin,
            json={"new_close_at": (now + timedelta(hours=5)).isoformat()},
        )
    ).status_code == 200
    await client.post(f"/api/v1/admin/cycles/{cid}/close-window", headers=admin)
    assert (
        await client.post(f"/api/v1/admin/cycles/{cid}/allocate", headers=admin)
    ).status_code == 200
    assert (
        await client.post(
            f"/api/v1/admin/cycles/{cid}/reopen",
            headers=admin,
            json={"new_close_at": (now + timedelta(hours=6)).isoformat()},
        )
    ).json()["error"]["code"] == "REOPEN_NOT_ALLOWED"


async def test_same_physical_room_cannot_open_in_two_releases(live_env):
    client, db, _ = live_env
    admin, hid = await inventory_fixture(live_env)
    ids = [
        (
            await client.post(
                "/api/v1/admin/cycles",
                headers=admin,
                json={"name": str(i), "hostel_id": hid},
            )
        ).json()["_id"]
        for i in range(2)
    ]
    responses = await asyncio.gather(
        *[client.post(f"/api/v1/admin/cycles/{cid}/open", headers=admin) for cid in ids]
    )
    assert sorted(r.status_code for r in responses) == [200, 409]
    assert await db.room_inventory.count_documents({"is_live": True}) == 1


async def test_allocation_commit_failure_is_fully_rolled_back(live_env, monkeypatch):
    client, db, raw = live_env
    admin, _, cid, students, rooms = await _open_cycle_with_solo_apps(client, db, 1, "101:1")
    await _submit(client, cid, students[0], [rooms[0]["room_id"]])
    await client.post(f"/api/v1/admin/cycles/{cid}/close-window", headers=admin)
    original = allocation_service.cat_repo.hold_room

    async def fail_after_inventory_write(*args, **kwargs):
        await original(*args, **kwargs)
        raise RuntimeError("Injected post-inventory failure")

    monkeypatch.setattr(allocation_service.cat_repo, "hold_room", fail_after_inventory_write)
    with pytest.raises(RuntimeError):
        await allocation_service.run_allocation(db, raw, cid, "test")
    assert (await db.cycles.find_one({"_id": ObjectId(cid)}))["status"] == "APPLICATIONS_CLOSED"
    assert (await db.room_inventory.find_one({"cycle_id": cid}))["status"] == "AVAILABLE"
    assert await db.allotments.count_documents({"cycle_id": cid}) == 0
    assert await db.allocation_runs.count_documents({"cycle_id": cid}) == 0


async def test_pending_email_grant_activates_and_revocation_invalidates_token(live_env):
    client, db, _ = live_env
    admin, hid = await inventory_fixture(live_env)
    response = await client.post(
        "/api/v1/admin/role-grants",
        headers=admin,
        json={"email": "future@accept.edu", "role": "ADMIN", "hostel_ids": [hid]},
    )
    assert response.status_code == 200 and response.json()["status"] == "PENDING"
    grant_id = response.json()["_id"]
    csv = "roll_no,name,email,gender,year,program,hostel_code\nF001,Future,future@accept.edu,M,1,BTech,HACC"
    imported = await client.post(
        "/api/v1/admin/users/import",
        headers=admin,
        files={"file": ("users.csv", csv, "text/csv")},
    )
    token = imported.json()["activation_tokens"][0]["token"]
    assert (
        await client.post(
            "/api/v1/auth/activate", json={"token": token, "password": "StrongPass123!"}
        )
    ).status_code == 200
    staff = await auth_headers(client, "future@accept.edu")
    assert (await client.get("/api/v1/me", headers=staff)).json()["managed_hostel_ids"] == [hid]
    assert (
        await client.delete(f"/api/v1/admin/role-grants/{grant_id}", headers=admin)
    ).status_code == 200
    assert (await client.get("/api/v1/me", headers=staff)).status_code == 401


async def test_expired_accept_and_acceptance_racing_finalization(live_env):
    client, db, raw = live_env
    _, _, cid, students, _, hold = await allocated(live_env)
    clock.set_now(hold["expires_at"])
    assert (
        await client.post(f"/api/v1/allotments/{hold['_id']}/accept", headers=students[0])
    ).json()["error"]["code"] == "HOLD_EXPIRED"
    clock.set_now(None)
    await asyncio.gather(
        client.post(f"/api/v1/allotments/{hold['_id']}/accept", headers=students[0]),
        allotment_service.finalize_cycle(db, cid, deadline=True),
    )
    assert (await db.cycles.find_one({"_id": ObjectId(cid)}))["status"] == "CLOSED"
    assert (await db.allotments.find_one({"_id": hold["_id"]}))["status"] in (
        "CONFIRMED",
        "EXPIRED",
    )
    assert await worker.run_invariant_check(db) == []


async def test_inventory_validator_rejects_nonpositive_capacity(live_env):
    _, db, _ = live_env
    with pytest.raises(WriteError):
        await db.room_inventory.insert_one(
            {"cycle_id": "c", "room_id": "r", "capacity": 0, "status": "AVAILABLE"}
        )
