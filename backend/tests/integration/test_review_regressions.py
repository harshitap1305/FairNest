"""Regression cases from the codebase review, using real replica-set transactions."""

import asyncio
from datetime import timedelta
from unittest.mock import AsyncMock
from urllib.parse import parse_qs, urlparse

import pytest
from bson import ObjectId

from app import worker
from app.core import clock
from app.services import allocation_service, allotment_service, auth_service
from app.services.email_service import dispatch_outbox
from tests.conftest import auth_headers, seed_user
from tests.integration.test_insights_api import _open_cycle_with_solo_apps, _submit


async def allocated(env, n=1):
    client, db, _ = env
    admin, hid, cid, students, rooms = await _open_cycle_with_solo_apps(client, db, n, "101:1")
    for student in students:
        await _submit(client, cid, student, [rooms[0]["room_id"]])
    assert (
        await client.post(f"/api/v1/admin/cycles/{cid}/close-window", headers=admin)
    ).status_code == 200
    assert (
        await client.post(f"/api/v1/admin/cycles/{cid}/allocate", headers=admin)
    ).status_code == 200
    hold = await db["allotments"].find_one({"cycle_id": cid, "status": "HELD"})
    return admin, hid, cid, students, rooms, hold


async def test_group_edit_invalidates_submission_and_preserves_membership_history(
    live_env,
):
    client, db, _ = live_env
    admin, hid, cid, students, rooms = await _open_cycle_with_solo_apps(client, db, 2, "101:2")
    gid = (
        await client.post(f"/api/v1/cycles/{cid}/groups", headers=students[0], json={"solo": False})
    ).json()["_id"]
    invite = await client.post(
        f"/api/v1/groups/{gid}/invites",
        headers=students[0],
        json={"identifier": "B23001"},
    )
    iid = invite.json()["_id"]
    assert (
        await client.post(f"/api/v1/invites/{iid}/accept", headers=students[1])
    ).status_code == 200
    app = await client.post(
        f"/api/v1/groups/{gid}/application/submit",
        headers=students[0],
        json={"ranked_choices": [{"kind": "ROOM", "room_id": rooms[0]["room_id"]}]},
    )
    assert app.status_code == 200
    uid = str((await db["users"].find_one({"email": "s1@test.edu"}))["_id"])
    assert (
        await client.delete(f"/api/v1/groups/{gid}/members/{uid}", headers=students[0])
    ).status_code == 200
    saved = await db["applications"].find_one({"group_id": gid})
    assert saved["status"] == "DRAFT" and saved["version"] > app.json()["version"]
    # Reinvite after leaving: the current membership, rather than the historical one, is used.
    invite = await client.post(
        f"/api/v1/groups/{gid}/invites",
        headers=students[0],
        json={"identifier": "B23001"},
    )
    assert invite.status_code == 200
    assert (
        await client.post(f"/api/v1/invites/{invite.json()['_id']}/accept", headers=students[1])
    ).status_code == 200
    assert (
        await client.delete(f"/api/v1/groups/{gid}/members/{uid}", headers=students[0])
    ).status_code == 200
    await client.post(f"/api/v1/admin/cycles/{cid}/close-window", headers=admin)
    result = await client.post(f"/api/v1/admin/cycles/{cid}/allocate", headers=admin)
    assert result.json()["allotted"] == 0


async def test_expiry_rolls_back_after_failure_then_retries(live_env, monkeypatch):
    _, db, _ = live_env
    _, _, cid, _, _, hold = await allocated(live_env)
    clock.set_now(hold["expires_at"] + timedelta(minutes=20))
    original = allotment_service.repo.create_notification
    monkeypatch.setattr(
        allotment_service.repo,
        "create_notification",
        AsyncMock(side_effect=RuntimeError("injected failure")),
    )
    with pytest.raises(RuntimeError):
        await allotment_service.expire_hold(db, str(hold["_id"]))
    assert (await db["allotments"].find_one({"_id": hold["_id"]}))["status"] == "HELD"
    assert (await db["room_inventory"].find_one({"cycle_id": cid}))["status"] == "HELD"
    monkeypatch.setattr(allotment_service.repo, "create_notification", original)
    assert await allotment_service.expire_hold(db, str(hold["_id"]))
    assert not await allotment_service.expire_hold(db, str(hold["_id"]))
    assert await worker.run_invariant_check(db) == []


async def test_deadline_resolves_holds_before_settlement(live_env):
    client, db, _ = live_env
    admin, _, cid, students, _, hold = await allocated(live_env)
    await db["cycles"].update_one(
        {"_id": ObjectId(cid)},
        {"$set": {"final_deadline_at": clock.now() - timedelta(seconds=1)}},
    )
    assert (
        await client.post(f"/api/v1/allotments/{hold['_id']}/accept", headers=students[0])
    ).status_code == 409
    await worker.run_close_cycle_check(db, live_env[2])
    assert (await db["allotments"].find_one({"_id": hold["_id"]}))["status"] == "EXPIRED"
    assert (
        await client.post(f"/api/v1/admin/cycles/{cid}/settle", headers=admin)
    ).status_code == 200
    assert await worker.run_invariant_check(db) == []


async def test_closed_cycle_with_hold_cannot_settle(live_env):
    client, db, _ = live_env
    admin, _, cid, _, _, _ = await allocated(live_env)
    await db["cycles"].update_one({"_id": ObjectId(cid)}, {"$set": {"status": "CLOSED"}})
    assert (
        await client.post(f"/api/v1/admin/cycles/{cid}/settle", headers=admin)
    ).status_code == 409


async def test_manual_assignment_rejects_settled_cycle(live_env):
    client, db, _ = live_env
    admin, _, cid, students, rooms = await _open_cycle_with_solo_apps(client, db, 1, "101:1")
    await _submit(client, cid, students[0], [rooms[0]["room_id"]])
    app = await db["applications"].find_one({"cycle_id": cid})
    await db["cycles"].update_one({"_id": ObjectId(cid)}, {"$set": {"status": "SETTLED"}})
    await db["applications"].update_one({"_id": app["_id"]}, {"$set": {"status": "UNALLOTTED"}})
    response = await client.post(
        f"/api/v1/admin/applications/{app['_id']}/assign",
        headers=admin,
        json={"cycle_id": cid, "room_id": rooms[0]["room_id"]},
    )
    assert response.status_code == 409
    assert await db["allotments"].count_documents({}) == 0


async def test_password_reset_email_contains_working_single_use_link(live_env):
    client, db, _ = live_env
    await seed_user(db, email="reset@test.edu")
    response = await client.post("/api/v1/auth/forgot", json={"email": "reset@test.edu"})
    assert response.status_code == 200
    row = await db["outbox"].find_one({})
    token = parse_qs(urlparse(row["payload"]["url"]).query)["token"][0]
    assert urlparse(row["payload"]["url"]).path == "/reset"
    assert len(token) > 8 and token not in response.text
    send = AsyncMock()
    assert await dispatch_outbox(db, send=send) == 1
    assert token in send.call_args.args[0].get_content()
    assert (await db["outbox"].find_one({}))["payload"] == {}
    response = await client.post(
        "/api/v1/auth/reset", json={"token": token, "new_password": "NewStrongPass123!"}
    )
    assert response.status_code == 200
    assert (
        await client.post(
            "/api/v1/auth/reset",
            json={"token": token, "new_password": "OtherStrongPass123!"},
        )
    ).status_code == 401
    assert (
        await client.post(
            "/api/v1/auth/login",
            json={"identifier": "reset@test.edu", "password": "NewStrongPass123!"},
        )
    ).status_code == 200


async def test_all_imported_users_receive_activation_and_resend(live_env):
    client, db, _ = live_env
    await seed_user(db, email="root@test.edu", role="SUPER_ADMIN")
    admin = await auth_headers(client, "root@test.edu")
    csv = "roll_no,name,email,gender,year,program\n" + "\n".join(
        f"R{i},Student {i},u{i}@test.edu,M,1,BTech" for i in range(25)
    )
    response = await client.post(
        "/api/v1/admin/users/import",
        headers=admin,
        files={"file": ("users.csv", csv, "text/csv")},
    )
    assert response.status_code == 200
    tokens = response.json()["activation_tokens"]
    assert len(tokens) == 25
    assert await db["outbox"].count_documents({"status": "PENDING"}) == 25
    user = tokens[-1]
    resend = await client.post(f"/api/v1/admin/users/{user['user_id']}/activation", headers=admin)
    assert resend.status_code == 200 and resend.json()["token"] != user["token"]
    assert (
        await client.post(
            "/api/v1/auth/activate",
            json={"token": user["token"], "password": "StrongNewPass123!"},
        )
    ).status_code == 401
    assert (
        await client.post(
            "/api/v1/auth/activate",
            json={"token": resend.json()["token"], "password": "StrongNewPass123!"},
        )
    ).status_code == 200


async def test_concurrent_preference_edits_have_one_winner(live_env):
    client, db, _ = live_env
    _, _, cid, students, rooms = await _open_cycle_with_solo_apps(client, db, 1, "101:1,102:1")
    await _submit(client, cid, students[0], [rooms[0]["room_id"]])
    app = await db["applications"].find_one({"cycle_id": cid})
    responses = await asyncio.gather(
        *[
            client.put(
                f"/api/v1/groups/{app['group_id']}/application",
                headers=students[0],
                json={
                    "version": app["version"],
                    "ranked_choices": [{"kind": "ROOM", "room_id": r["room_id"]}],
                },
            )
            for r in rooms
        ]
    )
    assert sorted(r.status_code for r in responses) == [200, 409]


async def test_deadline_enforced_without_worker(live_env):
    client, db, _ = live_env
    _, _, cid, students, _ = await _open_cycle_with_solo_apps(client, db, 1, "101:1")
    await db["cycles"].update_one({"_id": ObjectId(cid)}, {"$set": {"apply_close_at": clock.now()}})
    response = await client.post(
        f"/api/v1/cycles/{cid}/groups", headers=students[0], json={"solo": True}
    )
    assert response.status_code == 409 and response.json()["error"]["code"] == "WINDOW_CLOSED"


async def test_concurrent_refresh_replay_revokes_successor_family(live_env):
    client, db, _ = live_env
    await seed_user(db, email="rotate@test.edu")
    response = await client.post(
        "/api/v1/auth/login",
        json={"identifier": "rotate@test.edu", "password": "StrongPass123!"},
    )
    cookie = response.cookies["refresh_token"]
    results = await asyncio.gather(
        auth_service.refresh_token(db, cookie),
        auth_service.refresh_token(db, cookie),
        return_exceptions=True,
    )
    assert sum(isinstance(r, tuple) for r in results) == 1
    assert await db["refresh_tokens"].count_documents({"revoked": False}) == 0


async def test_verification_detects_room_and_policy_tampering(live_env):
    _, db, _ = live_env
    _, _, cid, _, _, hold = await allocated(live_env)
    assert (await allocation_service.verify_allocation(db, cid))["ok"]
    await db["rooms"].update_one({"_id": ObjectId(hold["room_id"])}, {"$set": {"room_no": "999"}})
    verification = await allocation_service.verify_allocation(db, cid)
    assert not verification["input_hash_valid"]
    assert verification[
        "output_hash_valid"
    ]  # immutable input snapshot still reproduces the original draw


async def test_carry_over_applies_once_to_previously_settled_history(live_env):
    client, db, _ = live_env
    admin, hid, cid, _, rooms = await _open_cycle_with_solo_apps(client, db, 1, "101:1,102:1,103:1")
    uid = str((await db["users"].find_one({"email": "s0@test.edu"}))["_id"])
    await db["credit_accounts"].update_one(
        {"user_id": uid}, {"$set": {"credits": 9, "last_settled_cycle": "previous"}}
    )
    await db["room_inventory"].update_many({"cycle_id": cid}, {"$set": {"is_live": False}})
    for room in rooms[:2]:
        new = await client.post(
            "/api/v1/admin/cycles",
            headers=admin,
            json={"name": "Next", "hostel_id": hid, "room_ids": [room["room_id"]]},
        )
        assert (
            await client.post(f"/api/v1/admin/cycles/{new.json()['_id']}/open", headers=admin)
        ).status_code == 200
    assert (await db["credit_accounts"].find_one({"user_id": uid}))["credits"] == 6
    assert (
        await db["credit_ledger"].count_documents({"user_id": uid, "event_type": "CARRY_OVER"}) == 1
    )


async def test_concurrent_invites_cannot_overfill_group(live_env):
    client, db, _ = live_env
    _, hid, cid, students, _ = await _open_cycle_with_solo_apps(client, db, 6, "101:4")
    gid = (
        await client.post(f"/api/v1/cycles/{cid}/groups", headers=students[0], json={"solo": False})
    ).json()["_id"]
    responses = await asyncio.gather(
        *[
            client.post(
                f"/api/v1/groups/{gid}/invites",
                headers=students[0],
                json={"identifier": f"B2300{i}"},
            )
            for i in range(1, 6)
        ]
    )
    assert sum(r.status_code == 200 for r in responses) == 3
    assert (
        await db["memberships"].count_documents(
            {"group_id": gid, "status": {"$in": ["ACCEPTED", "INVITED"]}}
        )
        == 4
    )


@pytest.mark.parametrize(
    "settings",
    [
        {"freeze_hours": 0},
        {"freeze_hours": -1},
        {"policy": {"fill_rule": "invalid"}},
        {"policy": {"c_min": 8, "c_init": 3}},
        {"apply_open_at": "nonsense"},
    ],
)
async def test_invalid_cycle_configuration_rejected(live_env, settings):
    client, db, _ = live_env
    admin, hid, _, _, _ = await _open_cycle_with_solo_apps(client, db, 1, "101:1")
    response = await client.post(
        "/api/v1/admin/cycles",
        headers=admin,
        json={"name": "Invalid", "hostel_id": hid, **settings},
    )
    assert response.status_code == 422


async def test_invalid_resource_id_is_not_a_server_error(live_env):
    client, db, _ = live_env
    await seed_user(db, email="id@test.edu")
    headers = await auth_headers(client, "id@test.edu")
    assert (await client.get("/api/v1/cycles/not-an-id", headers=headers)).status_code == 404


async def test_scoped_reads_and_audit_exports_hide_other_hostels(live_env):
    client, db, _ = live_env
    root, hid, cid, students, rooms = await _open_cycle_with_solo_apps(client, db, 1, "101:1")
    await _submit(client, cid, students[0], [rooms[0]["room_id"]])
    app = await db["applications"].find_one({"cycle_id": cid})
    await seed_user(db, email="local@test.edu", role="ADMIN", managed_hostel_ids=[hid])
    await seed_user(db, email="outsider@test.edu", role="ADMIN", managed_hostel_ids=["other"])
    local = await auth_headers(client, "local@test.edu")
    outsider = await auth_headers(client, "outsider@test.edu")
    assert (
        await client.get(f"/api/v1/groups/{app['group_id']}/application", headers=outsider)
    ).status_code == 403
    await db["audit_logs"].insert_many(
        [
            {
                "action": "LOCAL",
                "target_type": "cycle",
                "target_id": cid,
                "actor_id": "system",
                "ts": clock.now(),
            },
            {
                "action": "SECRET",
                "target_type": "cycle",
                "target_id": "other-cycle",
                "actor_id": "system",
                "ts": clock.now(),
            },
        ]
    )
    logs = (await client.get("/api/v1/admin/audit-logs", headers=local)).json()
    assert any(row["action"] == "LOCAL" for row in logs)
    assert not any(row["action"] == "SECRET" for row in logs)
    csv = await client.get("/api/v1/admin/audit-logs.csv", headers=local)
    assert "LOCAL" in csv.text and "SECRET" not in csv.text
    await db["role_grants"].insert_one(
        {
            "email": "secret@test.edu",
            "role": "WARDEN",
            "hostel_ids": ["other"],
            "status": "ACTIVE",
        }
    )
    assert (await client.get("/api/v1/admin/role-grants", headers=local)).json() == []
    await seed_user(db, email="other-student@test.edu", hostel_ids=["other"], credits=10)
    report = (await client.get("/api/v1/reports/fairness", headers=local)).json()
    assert not any(row["credits"] == 10 for row in report["credit_distribution"])
    assert await db["audit_logs"].count_documents({"action": "SCOPE_DENIED"}) > 0


async def test_stale_lifecycle_claims_recover(live_env):
    _, db, _ = live_env
    ids = [ObjectId(), ObjectId()]
    await db["cycles"].insert_many(
        [
            {
                "_id": ids[0],
                "status": "ALLOCATING",
                "updated_at": clock.now() - timedelta(minutes=10),
            },
            {
                "_id": ids[1],
                "status": "APPLICATIONS_OPEN_PENDING",
                "updated_at": clock.now() - timedelta(minutes=10),
            },
        ]
    )
    await worker.recover_lifecycle_claims(db)
    assert (await db["cycles"].find_one({"_id": ids[0]}))["status"] == "APPLICATIONS_CLOSED"
    assert (await db["cycles"].find_one({"_id": ids[1]}))["status"] == "SCHEDULED"


async def test_concurrent_super_admin_demotions_preserve_one_active_admin(live_env):
    client, db, _ = live_env
    first = await seed_user(db, email="first@test.edu", role="SUPER_ADMIN")
    second = await seed_user(db, email="second@test.edu", role="SUPER_ADMIN")
    headers = [await auth_headers(client, user["email"]) for user in (first, second)]
    responses = await asyncio.gather(
        *[
            client.post(
                "/api/v1/admin/role-grants",
                headers=header,
                json={"email": target["email"], "role": "STUDENT", "hostel_ids": []},
            )
            for header, target in zip(headers, (second, first))
        ]
    )
    assert sum(r.status_code == 200 for r in responses) == 1
    assert all(r.status_code in (200, 401, 409) for r in responses)
    assert await db["users"].count_documents({"role": "SUPER_ADMIN", "status": "ACTIVE"}) == 1


async def test_outbox_retries_transport_failure_and_clears_expired_secrets(live_env):
    _, db, _ = live_env
    await db["outbox"].insert_one(
        {
            "to": "student@test.edu",
            "payload": {
                "type": "PASSWORD_RESET",
                "url": "http://localhost/reset?token=test",
            },
            "status": "PENDING",
            "attempts": 0,
            "next_attempt_at": clock.now(),
            "expires_at": clock.now() + timedelta(minutes=10),
        }
    )
    assert await dispatch_outbox(db, send=AsyncMock(side_effect=RuntimeError("offline"))) == 0
    row = await db["outbox"].find_one({})
    assert (
        row["status"] == "PENDING" and row["attempts"] == 1 and row["next_attempt_at"] > clock.now()
    )
    clock.set_now(clock.now() + timedelta(minutes=20))
    send = AsyncMock()
    assert await dispatch_outbox(db, send=send) == 0
    send.assert_not_awaited()
    row = await db["outbox"].find_one({})
    assert row["status"] == "EXPIRED" and row["payload"] == {}
