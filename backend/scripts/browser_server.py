"""Test-only browser server/fixture. Destructive resets are limited to fairnest_browser_*.

Run with --seed to reset synthetic fixtures, or without arguments to serve the real API.
Never imports or launches this helper from the production entry point.
"""

import asyncio
import json
import os
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))


def configure():
    from app.core.config import Settings, get_settings

    uri = os.environ.get("FAIRNEST_BROWSER_MONGO_URI", "mongodb://127.0.0.1:27017/?replicaSet=rs0")
    database = os.environ.get("FAIRNEST_BROWSER_MONGO_DB", "fairnest_browser_verification")
    if not database.startswith("fairnest_browser_"):
        raise ValueError("Browser fixtures require a dedicated fairnest_browser_* database")
    # Override every app field, so a developer's local production .env cannot
    # select real SMTP, secret files, or application data for this test process.
    for name, field in Settings.model_fields.items():
        os.environ[name] = str(field.default)
    os.environ.update(
        ENVIRONMENT="test",
        MONGO_URI=uri,
        MONGO_DB=database,
        JWT_SECRET="browser-test-only-secret-0123456789abcdef",
        CORS_ORIGINS="http://127.0.0.1:5174",
        APP_URL="http://127.0.0.1:5174",
        SMTP_HOST="",
        METRICS_PORT="0",
        COOKIE_SECURE="false",
    )
    get_settings.cache_clear()
    return get_settings()


async def seed(settings):
    from bson import ObjectId
    from pymongo import AsyncMongoClient

    from app.core.security import (
        create_access_token,
        generate_opaque_token,
        hash_password,
        hash_token,
    )
    from app.db.indexes import create_indexes
    from app.db.validators import create_validators

    async with AsyncMongoClient(settings.MONGO_URI, tz_aware=True) as mongo:
        await mongo.drop_database(settings.MONGO_DB)
        db = mongo[settings.MONGO_DB]
        await create_indexes(db)
        await create_validators(db)
        password = "BrowserCourse123!"
        users = {}
        for name, role, status in [
            ("admin", "SUPER_ADMIN", "ACTIVE"),
            ("leader", "STUDENT", "ACTIVE"),
            ("member", "STUDENT", "ACTIVE"),
            ("outsider", "STUDENT", "ACTIVE"),
            ("warden", "WARDEN", "ACTIVE"),
            ("invited", "STUDENT", "INVITED"),
        ]:
            uid = ObjectId()
            doc = {
                "_id": uid,
                "email": f"{name}@browser.university.edu",
                "name": name.title(),
                "roll_no": f"BROWSER-{name.upper()}",
                "role": role,
                "status": status,
                "password_hash": hash_password(password),
                "hostel_ids": [],
                "managed_hostel_ids": [],
                "gender": "M",
                "year": 1,
                "token_version": 0,
                "failed_logins": 0,
                "locked_until": None,
            }
            if status == "INVITED":
                from datetime import UTC, datetime, timedelta

                token = generate_opaque_token()
                doc.update(
                    activation_token_hash=hash_token(token),
                    activation_expires_at=datetime.now(UTC) + timedelta(hours=1),
                )
                users["activation_token"] = token
            await db.users.insert_one(doc)
            if role == "STUDENT":
                await db.credit_accounts.insert_one({"user_id": str(uid), "credits": 3})
            users[name] = {"id": str(uid), "email": doc["email"], "roll": doc["roll_no"]}
        users.update(
            password=password,
            admin_token=create_access_token(users["admin"]["id"], "SUPER_ADMIN", 0),
        )
        print(json.dumps(users))


if __name__ == "__main__":
    settings = configure()
    if sys.argv[1:] == ["--seed"]:
        asyncio.run(seed(settings))
    elif not sys.argv[1:]:
        import uvicorn

        uvicorn.run("app.main:app", host="127.0.0.1", port=8001, proxy_headers=False)
    else:
        raise SystemExit("Use --seed or no arguments")
