"""Exercise role-grant authorization through HTTP with mocked persistence."""

from unittest.mock import AsyncMock, MagicMock

import pytest
import pytest_asyncio
from bson import ObjectId
from httpx import ASGITransport, AsyncClient

from app.api.deps import current_admin, current_super_admin, get_db
from app.core.config import get_settings
from app.main import create_app
from app.services import user_service


@pytest_asyncio.fixture
async def role_api(monkeypatch):
    monkeypatch.setattr(get_settings(), "ALLOWED_EMAIL_DOMAINS", "")
    actor = {
        "_id": ObjectId(),
        "email": "actor@test.edu",
        "role": "ADMIN",
        "managed_hostel_ids": ["A"],
    }
    target = {
        "_id": ObjectId(),
        "email": "target@test.edu",
        "role": "STUDENT",
        "status": "ACTIVE",
        "managed_hostel_ids": [],
    }
    grants = MagicMock()
    grants.find_one = AsyncMock(return_value=None)
    grants.update_one = AsyncMock()
    grants.update_many = AsyncMock()
    users = MagicMock()
    users.count_documents = AsyncMock(return_value=2)
    db = MagicMock()
    locks = MagicMock()
    locks.update_one = AsyncMock()
    db.__getitem__.side_effect = {
        "users": users,
        "role_grants": grants,
        "job_locks": locks,
    }.__getitem__
    mocks = {}
    for name, result in [
        ("find_user_by_email", target),
        ("find_user_by_id", target),
        ("create_role_grant", str(ObjectId())),
        ("update_user", True),
        ("bump_token_version", None),
        ("revoke_grant", None),
    ]:
        mocks[name] = AsyncMock(return_value=result)
        monkeypatch.setattr(user_service.user_repo, name, mocks[name])
    mocks["audit"] = AsyncMock()
    monkeypatch.setattr(user_service.repo, "create_audit_log", mocks["audit"])
    monkeypatch.setattr(user_service.cat_repo, "get_hostel", AsyncMock(return_value={"_id": "A"}))
    session = MagicMock()

    async def with_transaction(callback):
        return await callback(session)

    session.with_transaction = with_transaction
    context = MagicMock()
    context.__aenter__ = AsyncMock(return_value=session)
    context.__aexit__ = AsyncMock(return_value=False)
    db.client.start_session.return_value = context
    app = create_app()
    app.dependency_overrides[current_admin] = lambda: actor
    app.dependency_overrides[current_super_admin] = lambda: actor
    app.dependency_overrides[get_db] = lambda: db
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        yield client, actor, target, grants, users, mocks


def assert_no_role_writes(grants, mocks):
    grants.update_one.assert_not_awaited()
    grants.update_many.assert_not_awaited()
    for name in (
        "create_role_grant",
        "update_user",
        "bump_token_version",
        "revoke_grant",
        "audit",
    ):
        mocks[name].assert_not_awaited()


async def grant(client, **overrides):
    body = {"email": "target@test.edu", "role": "WARDEN", "hostel_ids": ["A"]}
    return await client.post("/api/v1/admin/role-grants", json={**body, **overrides})


@pytest.mark.parametrize("role", ["ADMIN", "AUDITOR", "SUPER_ADMIN"])
@pytest.mark.parametrize("status", ["ACTIVE", "INVITED", "DISABLED", "LOCKED"])
async def test_admin_cannot_overwrite_privileged_account(role_api, role, status):
    client, _, target, grants, _, mocks = role_api
    target.update(role=role, status=status, managed_hostel_ids=["A"])
    response = await grant(client)
    assert response.status_code == 403
    assert_no_role_writes(grants, mocks)


@pytest.mark.parametrize("hostels", [["B"], ["A", "B"], []])
async def test_admin_cannot_take_over_warden_outside_scope(role_api, hostels):
    client, _, target, grants, _, mocks = role_api
    target.update(role="WARDEN", managed_hostel_ids=hostels)
    response = await grant(client)
    assert response.status_code == 403
    assert response.json()["error"]["code"] == "HOSTEL_SCOPE_DENIED"
    assert_no_role_writes(grants, mocks)


@pytest.mark.parametrize("role", ["STUDENT", "WARDEN"])
async def test_admin_can_grant_warden_to_allowed_target(role_api, role):
    client, _, target, _, _, mocks = role_api
    target.update(role=role, managed_hostel_ids=["A"] if role == "WARDEN" else [])
    response = await grant(client)
    assert response.status_code == 200
    assert response.json()["status"] == "ACTIVE"
    mocks["update_user"].assert_awaited_once()
    assert mocks["update_user"].call_args.args[2] == {
        "role": "WARDEN",
        "managed_hostel_ids": ["A"],
    }
    mocks["bump_token_version"].assert_awaited_once()


@pytest.mark.parametrize("status", ["PENDING", "ACTIVE"])
@pytest.mark.parametrize("role", ["ADMIN", "AUDITOR", "SUPER_ADMIN"])
async def test_admin_cannot_replace_privileged_reserved_grant(role_api, role, status):
    client, _, _, grants, _, mocks = role_api
    mocks["find_user_by_email"].return_value = None
    grants.find_one.return_value = {"role": role, "status": status}
    response = await grant(client)
    assert response.status_code == 403
    assert_no_role_writes(grants, mocks)


async def test_admin_can_create_pending_warden_grant(role_api):
    client, _, _, _, _, mocks = role_api
    mocks["find_user_by_email"].return_value = None
    response = await grant(client)
    assert response.status_code == 200
    assert response.json()["status"] == "PENDING"
    mocks["create_role_grant"].assert_awaited_once()
    mocks["update_user"].assert_not_awaited()


async def test_admin_cannot_rescope_existing_warden_grant_from_another_hostel(role_api):
    client, _, _, grants, _, mocks = role_api
    grants.find_one.side_effect = [None, {"_id": ObjectId(), "hostel_ids": ["A", "B"]}]
    response = await grant(client)
    assert response.status_code == 403
    assert response.json()["error"]["code"] == "HOSTEL_SCOPE_DENIED"
    assert_no_role_writes(grants, mocks)


@pytest.mark.parametrize("new_role", ["STUDENT", "WARDEN", "ADMIN", "AUDITOR"])
async def test_last_active_super_admin_cannot_be_demoted_by_grant(role_api, new_role):
    client, actor, target, grants, users, mocks = role_api
    actor["role"] = target["role"] = "SUPER_ADMIN"
    users.count_documents.return_value = 1
    response = await grant(client, role=new_role)
    assert response.status_code == 409
    assert response.json()["error"]["code"] == "LAST_SUPER_ADMIN"
    assert_no_role_writes(grants, mocks)


@pytest.mark.parametrize("new_role", ["STUDENT", "WARDEN", "ADMIN", "AUDITOR", "SUPER_ADMIN"])
async def test_super_admin_can_change_roles_with_another_active_super_admin(role_api, new_role):
    client, actor, target, _, _, mocks = role_api
    actor["role"] = target["role"] = "SUPER_ADMIN"
    response = await grant(client, role=new_role)
    assert response.status_code == 200
    assert mocks["update_user"].call_args.args[2]["role"] == new_role


@pytest.mark.parametrize("historical_role", ["WARDEN", "ADMIN", "SUPER_ADMIN"])
async def test_revocation_checks_current_super_admin_role(role_api, historical_role):
    client, actor, target, grants, users, mocks = role_api
    actor["role"] = target["role"] = "SUPER_ADMIN"
    users.count_documents.return_value = 1
    grant_id = str(ObjectId())
    grants.find_one.return_value = {
        "_id": ObjectId(grant_id),
        "role": historical_role,
        "status": "ACTIVE",
        "applied_user_id": str(target["_id"]),
    }
    response = await client.delete(f"/api/v1/admin/role-grants/{grant_id}")
    assert response.status_code == 409
    assert response.json()["error"]["code"] == "LAST_SUPER_ADMIN"
    assert_no_role_writes(grants, mocks)


async def test_revocation_still_demotes_when_another_super_admin_exists(role_api):
    client, actor, target, grants, _, mocks = role_api
    actor["role"] = target["role"] = "SUPER_ADMIN"
    grant_id = str(ObjectId())
    grants.find_one.return_value = {
        "_id": ObjectId(grant_id),
        "role": "ADMIN",
        "status": "ACTIVE",
        "applied_user_id": str(target["_id"]),
    }
    response = await client.delete(f"/api/v1/admin/role-grants/{grant_id}")
    assert response.status_code == 200
    mocks["revoke_grant"].assert_awaited_once()
    mocks["update_user"].assert_awaited_once()
    mocks["bump_token_version"].assert_awaited_once()
