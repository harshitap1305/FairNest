"""HTTP regression tests for account status authorization without a live database."""

from unittest.mock import AsyncMock, MagicMock

import pytest
import pytest_asyncio
from bson import ObjectId
from httpx import ASGITransport, AsyncClient

from app.api.deps import current_admin, get_db
from app.api.routes import admin
from app.db.transactions import SessionDatabase
from app.main import create_app


@pytest_asyncio.fixture
async def status_api(monkeypatch):
    actor = {"_id": ObjectId(), "role": "ADMIN", "managed_hostel_ids": ["A"]}
    target = {
        "_id": ObjectId(),
        "role": "STUDENT",
        "hostel_ids": ["A"],
        "managed_hostel_ids": [],
        "status": "ACTIVE",
        "token_version": 3,
    }
    lookup = AsyncMock(return_value=target)
    update = AsyncMock()
    bump = AsyncMock()
    audit = AsyncMock()
    monkeypatch.setattr(admin.user_repo, "find_user_by_id", lookup)
    monkeypatch.setattr(admin.user_repo, "update_user", update)
    monkeypatch.setattr(admin.user_repo, "bump_token_version", bump)
    monkeypatch.setattr(admin.repo, "create_audit_log", audit)
    db = MagicMock()
    db["users"].count_documents = AsyncMock(return_value=1)
    db["job_locks"].update_one = AsyncMock()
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
    app.dependency_overrides[get_db] = lambda: db
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        yield client, actor, target, lookup, update, bump, audit, db


@pytest.mark.parametrize("action", ["enable", "disable", "unlock"])
@pytest.mark.parametrize(
    "role,hostels",
    [
        ("STUDENT", ["B"]),
        ("STUDENT", ["A", "B"]),
        ("STUDENT", []),
        ("WARDEN", ["B"]),
        ("WARDEN", ["A", "B"]),
        ("WARDEN", []),
    ],
)
async def test_admin_cannot_change_accounts_outside_full_scope(status_api, action, role, hostels):
    client, actor, target, _, update, bump, audit, _ = status_api
    target.update(role=role, hostel_ids=hostels, managed_hostel_ids=hostels)
    response = await client.put(f"/api/v1/admin/users/{target['_id']}/{action}")
    assert response.status_code == 403
    assert response.json()["error"]["code"] == "HOSTEL_SCOPE_DENIED"
    update.assert_not_awaited()
    bump.assert_not_awaited()
    audit.assert_awaited_once()
    event = audit.call_args.args[1]
    assert event["action"] == f"SCOPE_DENIED:{action.upper()}_USER"
    assert event["actor_id"] == str(actor["_id"])
    assert event["target_id"] == str(target["_id"])
    assert event["request_id"] == response.headers["X-Request-ID"]
    assert event["ip"]


@pytest.mark.parametrize("action", ["enable", "disable", "unlock"])
@pytest.mark.parametrize("role", ["ADMIN", "AUDITOR", "SUPER_ADMIN"])
async def test_admin_cannot_change_peer_or_privileged_accounts(status_api, action, role):
    client, _, target, _, update, bump, _, _ = status_api
    target.update(role=role, hostel_ids=["A"], managed_hostel_ids=["A"])
    response = await client.put(f"/api/v1/admin/users/{target['_id']}/{action}")
    assert response.status_code == 403
    update.assert_not_awaited()
    bump.assert_not_awaited()


@pytest.mark.parametrize("action", ["enable", "disable", "unlock"])
@pytest.mark.parametrize("role", ["STUDENT", "WARDEN"])
async def test_admin_can_manage_accounts_fully_in_scope(status_api, action, role):
    client, actor, target, _, update, bump, audit, _ = status_api
    actor["managed_hostel_ids"] = ["A", "B"]
    target.update(role=role, hostel_ids=["A", "B"], managed_hostel_ids=["A", "B"])
    response = await client.put(f"/api/v1/admin/users/{target['_id']}/{action}")
    assert response.status_code == 200
    expected = {
        "enable": {"status": "ACTIVE"},
        "disable": {"status": "DISABLED"},
        "unlock": {"status": "ACTIVE", "locked_until": None, "failed_logins": 0},
    }
    update.assert_awaited_once()
    assert isinstance(update.call_args.args[0], SessionDatabase)
    assert update.call_args.args[1:] == (str(target["_id"]), expected[action])
    assert bump.await_count == (1 if action == "disable" else 0)
    audit.assert_not_awaited()


@pytest.mark.parametrize("action", ["enable", "disable", "unlock"])
@pytest.mark.parametrize("role", ["STUDENT", "WARDEN", "ADMIN", "AUDITOR", "SUPER_ADMIN"])
async def test_super_admin_retains_global_account_management(status_api, action, role):
    client, actor, target, _, update, _, _, db = status_api
    actor.update(role="SUPER_ADMIN", managed_hostel_ids=[])
    target.update(role=role, hostel_ids=["B"], managed_hostel_ids=["B"])
    db["users"].count_documents.return_value = 2
    response = await client.put(f"/api/v1/admin/users/{target['_id']}/{action}")
    assert response.status_code == 200
    update.assert_awaited_once()


async def test_last_super_admin_disable_protection_remains(status_api):
    client, actor, target, _, update, bump, _, _ = status_api
    actor["role"] = target["role"] = "SUPER_ADMIN"
    response = await client.put(f"/api/v1/admin/users/{target['_id']}/disable")
    assert response.status_code == 409
    assert response.json()["error"]["code"] == "LAST_SUPER_ADMIN"
    update.assert_not_awaited()
    bump.assert_not_awaited()


@pytest.mark.parametrize("action", ["enable", "disable", "unlock"])
async def test_missing_target_still_returns_not_found(status_api, action):
    client, _, target, lookup, update, bump, _, _ = status_api
    lookup.return_value = None
    response = await client.put(f"/api/v1/admin/users/{target['_id']}/{action}")
    assert response.status_code == 404
    update.assert_not_awaited()
    bump.assert_not_awaited()
