"""Performance changes preserve current data, authorization, and transaction rollback."""

import asyncio
from datetime import timedelta

import pytest
from bson import ObjectId
from pymongo.asynchronous.collection import AsyncCollection

from app.core import clock
from app.core.config import get_settings
from app.services import allotment_service
from tests.integration.test_insights_api import _open_cycle_with_solo_apps, _submit
from tests.integration.test_review_regressions import allocated


async def test_projected_catalogue_keeps_filters_natural_order_and_live_metadata(
    live_env, monkeypatch
):
    client, _, _ = live_env
    monkeypatch.setattr(get_settings(), "PERFORMANCE_DIAGNOSTICS", True)
    admin, _, cid, students, _ = await _open_cycle_with_solo_apps(
        client, live_env[1], 1, "2:1,10:2,21:3"
    )
    response = await client.get(f"/api/v1/cycles/{cid}/rooms", headers=students[0])
    rooms = response.json()
    assert [r["room_no"] for r in rooms] == ["2", "10", "21"]
    assert all(
        set(r) == {"room_id", "room_no", "floor_no", "hostel_id", "capacity", "status", "features"}
        for r in rooms
    )
    assert int(response.headers["x-db-commands"]) > 0
    filtered = await client.get(f"/api/v1/cycles/{cid}/rooms?capacity=2", headers=students[0])
    assert [r["room_no"] for r in filtered.json()] == ["10"]
    rid = rooms[1]["room_id"]
    assert (
        await client.patch(
            f"/api/v1/admin/rooms/{rid}",
            headers=admin,
            json={"status": "MAINTENANCE", "features": ["updated"]},
        )
    ).status_code == 200
    filtered = await client.get(f"/api/v1/cycles/{cid}/rooms?status=BLOCKED", headers=students[0])
    assert len(filtered.json()) == 1 and filtered.json()[0]["room_id"] == rid
    assert filtered.json()[0]["features"] == ["updated"]
    metrics = await client.get("/api/v1/metrics")
    assert rid not in metrics.text and cid not in metrics.text


async def test_allocation_bulk_failure_rolls_back_holds_applications_and_run(live_env, monkeypatch):
    client, db, _ = live_env
    admin, _, cid, students, rooms = await _open_cycle_with_solo_apps(client, db, 2, "101:1,102:1")
    for student, room in zip(students, rooms):
        await _submit(client, cid, student, [room["room_id"]])
    assert (
        await client.post(f"/api/v1/admin/cycles/{cid}/close-window", headers=admin)
    ).status_code == 200
    original = AsyncCollection.bulk_write

    async def fail_after_bulk(self, *args, **kwargs):
        result = await original(self, *args, **kwargs)
        if self.name == "applications":
            raise RuntimeError("injected bulk failure")
        return result

    monkeypatch.setattr(AsyncCollection, "bulk_write", fail_after_bulk)
    from app.services.allocation_service import run_allocation

    with pytest.raises(RuntimeError, match="injected bulk failure"):
        await run_allocation(db, db.client, cid, "staff")
    assert await db.allotments.count_documents({"cycle_id": cid}) == 0
    assert await db.applications.count_documents({"cycle_id": cid, "status": "SUBMITTED"}) == 2
    assert await db.room_inventory.count_documents({"cycle_id": cid, "status": "AVAILABLE"}) == 2
    assert await db.allocation_runs.count_documents({"cycle_id": cid}) == 0
    assert (await db.cycles.find_one({"_id": ObjectId(cid)}))["status"] == "APPLICATIONS_CLOSED"
    monkeypatch.undo()
    assert (
        await client.post(f"/api/v1/admin/cycles/{cid}/allocate", headers=admin)
    ).status_code == 200


async def test_confirmation_notification_bulk_failure_rolls_back_acceptance(live_env, monkeypatch):
    _, db, raw = live_env
    _, _, cid, _, _, hold = await allocated(live_env)
    original = AsyncCollection.insert_many

    async def fail_after_notifications(self, *args, **kwargs):
        result = await original(self, *args, **kwargs)
        if self.name == "notifications":
            raise RuntimeError("injected notification failure")
        return result

    monkeypatch.setattr(AsyncCollection, "insert_many", fail_after_notifications)
    with pytest.raises(RuntimeError, match="injected notification failure"):
        await allotment_service.accept_allotment(
            db, raw, str(hold["_id"]), hold["members"][0]["user_id"]
        )
    stored = await db.allotments.find_one({"_id": hold["_id"]})
    assert stored["status"] == "HELD" and stored["members"][0]["accept_status"] == "PENDING"
    assert (await db.room_inventory.find_one({"cycle_id": cid}))["status"] == "HELD"
    assert (await db.applications.find_one({"cycle_id": cid}))["status"] == "ALLOTTED"
    assert await db.notifications.count_documents({"type": "ALLOTMENT_CONFIRMED"}) == 0


async def test_acceptance_rechecks_hold_expiry_when_transaction_actually_starts(
    live_env, monkeypatch
):
    client, db, _ = live_env
    _, _, _, students, _, hold = await allocated(live_env)
    original = allotment_service.tracked_transaction

    async def delayed(session, callback):
        clock.set_now(hold["expires_at"] + timedelta(seconds=1))
        return await original(session, callback)

    monkeypatch.setattr(allotment_service, "tracked_transaction", delayed)
    response = await client.post(f"/api/v1/allotments/{hold['_id']}/accept", headers=students[0])
    assert response.status_code == 409
    assert (await db.allotments.find_one({"_id": hold["_id"]}))["status"] == "HELD"


async def test_overlapping_accepts_share_transaction_and_completed_replays_recheck_state(
    live_env, monkeypatch
):
    client, db, _ = live_env
    admin, _, _, students, _, hold = await allocated(live_env)
    public, authoritative = allotment_service.accept_allotment, allotment_service._accept_allotment
    all_arrived = asyncio.Event()
    arrivals, executions = 0, 0

    async def observed(*args, **kwargs):
        nonlocal arrivals
        arrivals += 1
        if arrivals == 10:
            all_arrived.set()
        return await public(*args, **kwargs)

    async def delayed(*args, **kwargs):
        nonlocal executions
        executions += 1
        await asyncio.wait_for(all_arrived.wait(), 10)
        return await authoritative(*args, **kwargs)

    monkeypatch.setattr(allotment_service, "accept_allotment", observed)
    monkeypatch.setattr(allotment_service, "_accept_allotment", delayed)
    responses = await asyncio.gather(
        *(
            client.post(f"/api/v1/allotments/{hold['_id']}/accept", headers=students[0])
            for _ in range(10)
        )
    )
    assert all(response.status_code == 200 for response in responses)
    assert executions == 1
    assert await db.notifications.count_documents({"type": "ALLOTMENT_CONFIRMED"}) == 1
    assert (
        await client.post(
            f"/api/v1/admin/allotments/{hold['_id']}/revoke-and-block",
            headers=admin,
            json={"reason": "Unsafe room must be blocked"},
        )
    ).status_code == 200
    response = await client.post(f"/api/v1/allotments/{hold['_id']}/accept", headers=students[0])
    assert response.status_code == 409 and executions == 2


async def test_gzip_and_identity_catalogue_responses_have_identical_data(live_env):
    client, db, _ = live_env
    _, _, cid, students, _ = await _open_cycle_with_solo_apps(
        client, db, 1, ",".join(f"{i}:1" for i in range(1, 17))
    )
    gzip_response = await client.get(
        f"/api/v1/cycles/{cid}/rooms", headers={**students[0], "Accept-Encoding": "gzip"}
    )
    plain_response = await client.get(
        f"/api/v1/cycles/{cid}/rooms", headers={**students[0], "Accept-Encoding": "identity"}
    )
    assert gzip_response.headers["content-encoding"] == "gzip"
    assert "content-encoding" not in plain_response.headers
    assert len(gzip_response.content) > int(gzip_response.headers["content-length"])
    assert gzip_response.json() == plain_response.json() and len(plain_response.json()) == 16


async def test_batched_availability_preserves_inventory_when_room_metadata_is_missing(live_env):
    from app.repositories import catalogue

    client, db, _ = live_env
    _, hostel, cycle, students, rooms = await _open_cycle_with_solo_apps(
        client, db, 1, "101:1,102:1"
    )
    missing_id = rooms[0]["room_id"]
    await db.rooms.delete_one({"_id": ObjectId(missing_id)})
    await db.room_inventory.insert_one(
        {
            "cycle_id": cycle,
            "room_id": "invalid-room-reference",
            "hostel_id": hostel,
            "floor_no": 1,
            "capacity": 1,
            "status": "AVAILABLE",
            "is_live": True,
        }
    )
    response = await client.get(f"/api/v1/cycles/{cycle}/rooms", headers=students[0])
    assert response.status_code == 200
    rows = {row["room_id"]: row for row in response.json()}
    assert len(rows) == 3
    for room_id in (missing_id, "invalid-room-reference"):
        assert rows[room_id]["room_no"] == "" and rows[room_id]["features"] == []
        assert rows[room_id]["status"] == "AVAILABLE" and rows[room_id]["capacity"] == 1
    assert await catalogue.list_room_availability(db, cycle, status="BLOCKED") == []


async def test_confirmation_response_matches_committed_allotment_without_final_reread(live_env):
    client, db, _ = live_env
    _, _, _, students, _, hold = await allocated(live_env)
    response = await client.post(f"/api/v1/allotments/{hold['_id']}/accept", headers=students[0])
    assert response.status_code == 200
    stored = await db.allotments.find_one({"_id": hold["_id"]})
    body = response.json()
    assert body["status"] == stored["status"] == "CONFIRMED"
    assert (
        body["members"][0]["accept_status"] == stored["members"][0]["accept_status"] == "ACCEPTED"
    )
    for field in ("confirmed_at", "updated_at"):
        from datetime import datetime

        returned = datetime.fromisoformat(body[field].replace("Z", "+00:00"))
        assert returned == stored[field]
