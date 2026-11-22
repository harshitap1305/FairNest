"""Encrypted snapshot round trips, point-in-time isolation, retention and failure safety."""

import uuid

import pytest

from app.ops.backup import BackupError, create_backup, restore_backup
from tests.integration.test_review_regressions import allocated


async def test_snapshot_restores_counts_allocation_and_invariants(
    live_env, tls_test_certificate, tmp_path
):
    client, db, mongo = live_env
    _, _, _, students, _, hold = await allocated(live_env)
    certificate, _ = tls_test_certificate
    result = await create_backup(db, tmp_path / "backups", certificate, retention=2)
    assert result["bytes"] > 0 and result["duration_seconds"] < 300
    archive = tmp_path / "backups" / result["archive"]
    assert archive.stat().st_mode & 0o777 == 0o600
    # Live state advances after the snapshot. Restored state must remain the captured one.
    assert (
        await client.post(f"/api/v1/allotments/{hold['_id']}/accept", headers=students[0])
    ).status_code == 200
    destination = "fairnest_restore_" + uuid.uuid4().hex
    try:
        report = await restore_backup(
            mongo, destination, archive, certificate, tmp_path / "smtp.key", db.name
        )
        assert report["duration_seconds"] < 300 and report["invariant_violations"] == 0
        assert report["allocation_records_verified"] > 0
        restored = mongo[destination]
        assert (await restored.allotments.find_one({"_id": hold["_id"]}))["status"] == "HELD"
        assert (await db.allotments.find_one({"_id": hold["_id"]}))["status"] == "CONFIRMED"
        assert report["counts"]["allotments"] == await restored.allotments.count_documents({})
        indexes = await restored.room_inventory.index_information()
        assert len(indexes) > 1
        with pytest.raises(BackupError, match="already exists"):
            await restore_backup(
                mongo, destination, archive, certificate, tmp_path / "smtp.key", db.name
            )
    finally:
        await mongo.drop_database(destination)


async def test_retention_only_after_success_and_encrypted_corruption_rejected(
    live_env, tls_test_certificate, tmp_path
):
    _, db, mongo = live_env
    certificate, _ = tls_test_certificate
    storage = tmp_path / "backups"
    for _ in range(3):
        await create_backup(db, storage, certificate, retention=2)
    archives = sorted(storage.glob("fairnest-*.cms"))
    assert len(archives) == 2
    with pytest.raises(BackupError):
        await create_backup(db, storage, tmp_path / "missing-certificate", retention=1)
    assert archives == sorted(storage.glob("fairnest-*.cms"))
    assert (await db.job_locks.find_one({"job_name": "backup"}))["failures"] == 1
    tampered = tmp_path / "tampered.cms"
    data = bytearray(archives[-1].read_bytes())
    data[len(data) // 2] ^= 1
    tampered.write_bytes(data)
    destination = "fairnest_restore_" + uuid.uuid4().hex
    with pytest.raises(BackupError):
        await restore_backup(
            mongo, destination, tampered, certificate, tmp_path / "smtp.key", db.name
        )
    assert destination not in await mongo.list_database_names()
    with pytest.raises(BackupError, match="fresh fairnest_restore"):
        await restore_backup(
            mongo, db.name, archives[-1], certificate, tmp_path / "smtp.key", db.name
        )
    assert not list(storage.glob("capture-*"))
