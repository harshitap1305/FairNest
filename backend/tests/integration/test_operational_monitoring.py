"""Operational gauges, failures, and complete invariant scans over the real database."""

from datetime import timedelta
from unittest.mock import AsyncMock

import pytest
from bson import ObjectId
from pymongo.errors import ConnectionFailure

from app.core import clock
from app.db.transactions import tracked_transaction
from app.ops import monitoring
from app.worker import run_invariant_check


async def test_operational_metrics_report_injected_faults_without_private_labels(live_env):
    _, db, _ = live_env
    now = clock.now()
    await db.allotments.insert_one(
        {
            "_id": ObjectId(),
            "status": "HELD",
            "expires_at": now - timedelta(minutes=5),
            "is_active": False,
        }
    )
    await db.outbox.insert_one(
        {
            "to": "private-student@university.edu",
            "status": "PENDING",
            "created_at": now - timedelta(minutes=10),
        }
    )
    await db.job_locks.insert_one(
        {"job_name": "invariant_result", "violations": 2, "checked_at": now}
    )
    text = await monitoring.collect(db, "api")
    assert "fairnest_overdue_holds 1" in text
    assert "fairnest_email_backlog 1" in text
    assert "fairnest_invariant_violations 2" in text
    assert "fairnest_operational_collection_success 1" in text
    assert "private-student" not in text and "user_id=" not in text
    broken = AsyncMock()
    broken.allotments.count_documents.side_effect = ConnectionFailure("password=private")
    failed = await monitoring.collect(broken, "worker")
    assert "fairnest_operational_collection_success 0" in failed and "private" not in failed


async def test_transaction_failure_metric_counts_database_errors():
    before = monitoring._transaction_failures["database"]
    session = AsyncMock()
    session.with_transaction.side_effect = ConnectionFailure("synthetic-private-password")
    with pytest.raises(ConnectionFailure):
        await tracked_transaction(session, AsyncMock())
    assert monitoring._transaction_failures["database"] == before + 1


async def test_invariant_scan_covers_room_inventory_beyond_old_limit(live_env):
    _, db, _ = live_env
    await db.room_inventory.insert_many(
        [
            {
                "room_id": str(ObjectId()),
                "cycle_id": str(ObjectId()),
                "status": "AVAILABLE",
                "is_live": True,
                "capacity": 1,
            }
            for _ in range(5001)
        ]
    )
    room = await db.room_inventory.find_one({}, sort=[("_id", -1)])
    await db.room_inventory.update_one({"_id": room["_id"]}, {"$set": {"status": "HELD"}})
    violations = await run_invariant_check(db)
    assert len(violations) == 1
    result = await db.job_locks.find_one({"job_name": "invariant_result"})
    assert result["violations"] == 1 and result["checked_at"]
