"""Operational endpoints, worker settlement, and advertised catalogue scale."""

from bson import ObjectId

from app import worker
from tests.integration.test_insights_api import _open_cycle_with_solo_apps
from tests.integration.test_review_regressions import allocated


async def test_worker_settles_closed_cycles_once(live_env):
    client, db, raw = live_env
    _, _, cid, students, _, held = await allocated(live_env)
    assert (
        await client.post(f"/api/v1/allotments/{held['_id']}/accept", headers=students[0])
    ).status_code == 200
    await worker.run_close_cycle_check(db, raw)
    await worker.run_settlement(db, raw)
    assert (await db.cycles.find_one({"_id": ObjectId(cid)}))["status"] == "SETTLED"
    count = await db.credit_ledger.count_documents({"cycle_id": cid})
    await worker.run_settlement(db, raw)
    assert count == 1 and await db.credit_ledger.count_documents({"cycle_id": cid}) == 1


async def test_1500_rooms_are_not_truncated(live_env):
    client, db, _ = live_env
    _, hid, cid, students, _ = await _open_cycle_with_solo_apps(client, db, 1, "101:1")
    rooms = [
        {
            "_id": ObjectId(),
            "hostel_id": hid,
            "floor_no": 2,
            "room_no": str(10000 + i),
            "capacity": 1,
            "status": "ACTIVE",
        }
        for i in range(1499)
    ]
    await db.rooms.insert_many(rooms)
    await db.room_inventory.insert_many(
        [
            {
                "cycle_id": cid,
                "room_id": str(r["_id"]),
                "hostel_id": hid,
                "floor_no": 2,
                "capacity": 1,
                "status": "AVAILABLE",
                "is_live": True,
            }
            for r in rooms
        ]
    )
    response = await client.get(f"/api/v1/cycles/{cid}/rooms", headers=students[0])
    assert response.status_code == 200 and len(response.json()) == 1500
    assert len({r["room_id"] for r in response.json()}) == 1500
