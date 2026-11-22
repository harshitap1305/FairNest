"""One recorded MongoDB input through the production and simulator entry points."""

import sys
from pathlib import Path

from bson import ObjectId

from app.services.allocation_service import _load_snapshot, run_allocation
from tests.integration.test_insights_api import _open_cycle_with_solo_apps, _submit

sys.path.insert(0, str(Path(__file__).resolve().parents[3] / "simulator"))
from simulator.engine import _build_core_inputs, allocate_detailed
from simulator.generators import SimCycleInput, SimGroup, SimRoom, SimStudent


async def test_database_application_and_simulator_produce_identical_round_one(live_env):
    client, db, raw_client = live_env
    admin, hid, cid, students, rooms = await _open_cycle_with_solo_apps(
        client, db, 4, "101:1,102:1"
    )
    for student in students:
        await _submit(client, cid, student, [r["room_id"] for r in rooms])
    assert (
        await client.post(f"/api/v1/admin/cycles/{cid}/close-window", headers=admin)
    ).status_code == 200
    cycle = await db.cycles.find_one({"_id": ObjectId(cid)})
    apps, room_map, free = await _load_snapshot(db, cycle)
    sim_students, groups = [], []
    applications, fallbacks = {}, {}
    for app in apps:
        doc = await db.applications.find_one({"_id": ObjectId(app.id)})
        uid = doc["member_ids"][0]
        sim_students.append(
            SimStudent(uid, "M", doc["credit_snapshot"]["members"][0]["credits"], hid)
        )
        groups.append(SimGroup(app.id, hid, [uid], tier=app.tier))
        applications[app.id] = app.choices
        fallbacks[app.id] = app.fallback
    ci = SimCycleInput(
        cid,
        sim_students,
        [
            SimRoom(rid, r.hostel_id, r.floor_no, r.room_no, "M", r.capacity)
            for rid, r in room_map.items()
        ],
        groups,
        applications,
        fallbacks,
    )
    # The simulator derives its seed from cycle ID + replicate seed. Publish
    # that exact seed as this test cycle's commit before invoking the app.
    import hashlib

    sim_seed = _build_core_inputs(ci, "credit_weighted", 17)[-1]
    await db.cycles.update_one(
        {"_id": cycle["_id"]},
        {
            "$set": {
                "seed_secret": sim_seed.hex(),
                "seed_commitment": hashlib.sha256(sim_seed).hexdigest(),
            }
        },
    )
    simulation, _, _, _ = allocate_detailed(ci, "credit_weighted", 17)
    await run_allocation(db, raw_client, cid, "test-auditor")
    stored = [row async for row in db.allotments.find({"cycle_id": cid})]
    assert {
        (r["application_id"], r["room_id"], r["rank_obtained"], r["order_index"]) for r in stored
    } == {(r.app_id, r.room_id, r.rank_obtained, r.order_index) for r in simulation.allotments}
    waitlisted = [
        row async for row in db.applications.find({"cycle_id": cid, "status": "WAITLISTED"})
    ]
    assert {(r["_id"].__str__(), r["order_index"]) for r in waitlisted} == {
        (r.app_id, r.order_index) for r in simulation.waitlisted
    }
