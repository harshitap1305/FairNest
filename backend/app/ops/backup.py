"""Consistent BSON snapshots, authenticated encryption, retention, and isolated restore.

A read-only snapshot transaction supplies every BSON record and its count/hash.
Schema changes during capture abort the backup. No production restore/drop is supported.
"""

import asyncio
import hashlib
import json
import os
import re
import shutil
import subprocess
import tarfile
import tempfile
import time
import uuid
from datetime import UTC, datetime
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

from bson import BSON, json_util
from pymongo import AsyncMongoClient
from pymongo.read_concern import ReadConcern

from app.ops.invariants import check_invariants
from app.services.allocation_service import verify_allocation


class BackupError(Exception):
    pass


def run(command, timeout=300):
    # Child stderr can include sensitive data. Only its error class escapes.
    try:
        subprocess.run(command, check=True, capture_output=True, timeout=timeout)
    except (subprocess.SubprocessError, OSError) as exc:
        raise BackupError(f"Operational command failed ({type(exc).__name__})") from None


def private_directory(directory):
    directory = Path(directory)
    directory.mkdir(mode=0o700, parents=True, exist_ok=True)
    if directory.stat().st_mode & 0o077 or directory.is_symlink():
        raise BackupError("Backup storage must be a private directory (0700)")
    return directory


async def catalogue(db):
    result = {}
    async for item in await db.list_collections():
        name = item["name"]
        if name.startswith("system."):
            continue
        if item["type"] != "collection" or not re.fullmatch(r"[A-Za-z0-9_-]+", name):
            raise BackupError("Unsupported collection name/type; backup stopped")
        indexes = await (await db[name].list_indexes()).to_list()
        result[name] = {
            "options": item.get("options", {}),
            "indexes": [dict(index) for index in indexes],
        }
    return result


async def capture(db, directory):
    schema = await catalogue(db)
    manifest = {
        "format": 1,
        "database": db.name,
        "created_at": datetime.now(UTC).isoformat(),
        "collections": {},
        "allocation_runs": [],
        "credit_bounds": [int(os.environ.get("C_MIN", "0")), int(os.environ.get("C_MAX", "10"))],
    }
    async with db.client.start_session() as session:
        async with await session.start_transaction(read_concern=ReadConcern("snapshot")):
            for name, metadata in sorted(schema.items()):
                path = directory / f"{name}.bson"
                digest, count = hashlib.sha256(), 0
                with path.open("wb") as stream:
                    async for row in db[name].find({}, session=session):
                        data = BSON.encode(row)
                        stream.write(data)
                        digest.update(data)
                        count += 1
                        if name == "allocation_runs":
                            manifest["allocation_runs"].append(
                                {
                                    "id": str(row["_id"]),
                                    "cycle_id": row.get("cycle_id"),
                                    "type": row.get("type"),
                                    "sha256": hashlib.sha256(data).hexdigest(),
                                }
                            )
                path.chmod(0o600)
                (directory / f"{name}.metadata.json").write_text(json_util.dumps(metadata))
                manifest["collections"][name] = {"count": count, "sha256": digest.hexdigest()}
    if json_util.dumps(schema, sort_keys=True) != json_util.dumps(
        await catalogue(db), sort_keys=True
    ):
        raise BackupError("Schema changed during snapshot; retry outside migrations")
    (directory / "manifest.json").write_text(json.dumps(manifest, sort_keys=True))
    return manifest


async def create_backup(db, storage, certificate, retention=96, timeout=300):
    if retention < 1:
        raise BackupError("Retention must keep at least one successful backup")
    storage = private_directory(storage)
    started = time.monotonic()
    stamp = datetime.now(UTC).strftime("%Y%m%dT%H%M%S%fZ")
    final = storage / f"fairnest-{stamp}-{uuid.uuid4().hex[:8]}.cms"
    # Advisory lock prevents overlapping schedulers/retention races on this volume.
    import fcntl

    with (storage / ".backup.lock").open("w") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise BackupError("A backup is already running") from None
        try:
            with tempfile.TemporaryDirectory(
                prefix="fairnest-capture-", dir=os.environ.get("BACKUP_SCRATCH_DIR")
            ) as temporary:
                root = Path(temporary)
                payload = root / "payload"
                payload.mkdir(mode=0o700)
                async with asyncio.timeout(timeout):
                    manifest = await capture(db, payload)
                archive = root / "snapshot.tar.gz"

                def package():
                    def remaining():
                        budget = timeout - (time.monotonic() - started)
                        if budget <= 0:
                            raise TimeoutError("Backup deadline exceeded")
                        return budget

                    run(
                        [
                            "tar",
                            "-czf",
                            str(archive),
                            "-C",
                            str(payload),
                            *[path.name for path in sorted(payload.iterdir())],
                        ],
                        remaining(),
                    )
                    encrypted = root / "snapshot.cms"
                    run(
                        [
                            "openssl",
                            "cms",
                            "-encrypt",
                            "-stream",
                            "-aes-256-gcm",
                            "-binary",
                            "-outform",
                            "DER",
                            "-in",
                            str(archive),
                            "-out",
                            str(encrypted),
                            str(certificate),
                        ],
                        remaining(),
                    )
                    # Only encrypted bytes enter the retained/off-host storage.
                    pending = storage / f".pending-{uuid.uuid4().hex}.cms"
                    descriptor = os.open(pending, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
                    try:
                        with (
                            os.fdopen(descriptor, "wb") as destination,
                            encrypted.open("rb") as source,
                        ):
                            shutil.copyfileobj(source, destination)
                            destination.flush()
                            os.fsync(destination.fileno())
                        os.replace(pending, final)
                    finally:
                        pending.unlink(missing_ok=True)
                    descriptor = os.open(storage, os.O_RDONLY)
                    try:
                        os.fsync(descriptor)
                    finally:
                        os.close(descriptor)

                await asyncio.to_thread(package)
            await db.job_locks.update_one(
                {"job_name": "backup"},
                {
                    "$set": {
                        "last_success_at": datetime.now(UTC),
                        "last_duration_seconds": time.monotonic() - started,
                        "last_bytes": final.stat().st_size,
                        "last_snapshot_at": datetime.fromisoformat(manifest["created_at"]),
                    },
                    "$inc": {"successes": 1},
                },
                upsert=True,
            )
            for old in sorted(storage.glob("fairnest-*.cms"), reverse=True)[retention:]:
                old.unlink()
            return {
                "archive": final.name,
                "bytes": final.stat().st_size,
                "duration_seconds": time.monotonic() - started,
                "collections": len(manifest["collections"]),
            }
        except Exception as exc:
            await db.job_locks.update_one(
                {"job_name": "backup"},
                {
                    "$set": {
                        "last_failure_at": datetime.now(UTC),
                        "last_failure_type": type(exc).__name__,
                    },
                    "$inc": {"failures": 1},
                },
                upsert=True,
            )
            raise


def unpack(archive, certificate, key, root, timeout):
    clear = root / "snapshot.tar.gz"
    run(
        [
            "openssl",
            "cms",
            "-decrypt",
            "-binary",
            "-inform",
            "DER",
            "-in",
            str(archive),
            "-recip",
            str(certificate),
            "-inkey",
            str(key),
            "-out",
            str(clear),
        ],
        timeout,
    )
    payload = root / "payload"
    payload.mkdir(mode=0o700)
    with tarfile.open(clear, "r:gz") as tar:
        members = tar.getmembers()
        if len(members) > 10000 or sum(m.size for m in members) > 20 * 1024**3:
            raise BackupError("Archive exceeds restore limits")
        for member in members:
            if not member.isfile() or not re.fullmatch(
                r"(?:[A-Za-z0-9_-]+\.(?:bson|metadata\.json)|manifest\.json)", member.name
            ):
                raise BackupError("Unsafe archive entry")
            target = payload / member.name
            if target.exists():
                raise BackupError("Duplicate archive entry")
            with tar.extractfile(member) as source, target.open("wb") as destination:
                shutil.copyfileobj(source, destination)
    manifest = json.loads((payload / "manifest.json").read_text())
    if manifest.get("format") != 1 or not isinstance(manifest.get("collections"), dict):
        raise BackupError("Unsupported backup format")
    for name, entry in manifest["collections"].items():
        if not re.fullmatch(r"[A-Za-z0-9_-]+", name):
            raise BackupError("Invalid manifest collection")
        digest = hashlib.sha256()
        with (payload / f"{name}.bson").open("rb") as stream:
            for block in iter(lambda: stream.read(1024 * 1024), b""):
                digest.update(block)
        if digest.hexdigest() != entry["sha256"]:
            raise BackupError("BSON checksum mismatch")
    return payload, manifest


async def restore_backup(client, database, archive, certificate, key, source_database, timeout=300):
    if not re.fullmatch(r"fairnest_restore_[a-zA-Z0-9_]+", database) or database == source_database:
        raise BackupError(
            "Restore requires a fresh fairnest_restore_* database distinct from the source"
        )
    if database in await client.list_database_names():
        raise BackupError("Restore destination already exists; no data was changed")
    started = time.monotonic()
    with tempfile.TemporaryDirectory(prefix="fairnest-restore-") as temporary:
        payload, manifest = await asyncio.to_thread(
            unpack, archive, certificate, key, Path(temporary), timeout
        )
        if database == manifest["database"]:
            raise BackupError("Restore cannot target the source database")
        db = client[database]
        # Decode only after authentication/checksum verification. Batches bound RAM use.
        from bson import decode_file_iter

        async with asyncio.timeout(max(0.001, timeout - (time.monotonic() - started))):
            for name, entry in manifest["collections"].items():
                metadata = json_util.loads((payload / f"{name}.metadata.json").read_text())
                options = dict(metadata.get("options", {}))
                # Expired links/session records must survive verification unchanged;
                # TTL indexes are installed only after count and integrity checks.
                await db.create_collection(name, **options)
                with (payload / f"{name}.bson").open("rb") as stream:
                    batch = []
                    for row in decode_file_iter(stream):
                        batch.append(row)
                        if len(batch) == 500:
                            await db[name].insert_many(batch, bypass_document_validation=True)
                            batch = []
                    if batch:
                        await db[name].insert_many(batch, bypass_document_validation=True)
                if await db[name].count_documents({}) != entry["count"]:
                    raise BackupError("Restored collection count mismatch")
            for item in manifest["allocation_runs"]:
                from bson import ObjectId

                row = await db.allocation_runs.find_one({"_id": ObjectId(item["id"])})
                if not row or hashlib.sha256(BSON.encode(row)).hexdigest() != item["sha256"]:
                    raise BackupError("Restored allocation record mismatch")
                if (
                    item["type"] == "MAIN"
                    and not (await verify_allocation(db, item["cycle_id"]))["passed"]
                ):
                    raise BackupError("Allocation verification failed")
            violations = await check_invariants(db, *manifest.get("credit_bounds", [0, 10]))
            if violations:
                raise BackupError(f"Restore invariant violations ({len(violations)})")
            for name in manifest["collections"]:
                metadata = json_util.loads((payload / f"{name}.metadata.json").read_text())
                for index in metadata.get("indexes", []):
                    if index.get("name") == "_id_":
                        continue
                    index = dict(index)
                    keys = list(index.pop("key").items())
                    index.pop("v", None)
                    index.pop("ns", None)
                    await db[name].create_index(keys, **index)
    return {
        "database": database,
        "duration_seconds": time.monotonic() - started,
        "counts": {name: item["count"] for name, item in manifest["collections"].items()},
        "allocation_records_verified": len(manifest["allocation_runs"]),
        "invariant_violations": 0,
    }


def client_from_environment(prefix="BACKUP"):
    filename = os.environ.get(f"{prefix}_MONGO_URI_FILE")
    if filename and os.environ.get(f"{prefix}_MONGO_URI"):
        raise BackupError("Configure a URI or a URI file, not both")
    uri = Path(filename).read_text().strip() if filename else os.environ.get(f"{prefix}_MONGO_URI")
    if not uri:
        raise BackupError(f"{prefix}_MONGO_URI_FILE or {prefix}_MONGO_URI is required")
    if os.environ.get("ENVIRONMENT") == "production":
        parsed = urlsplit(uri)
        options = {k.lower(): v[-1].lower() for k, v in parse_qs(parsed.query).items()}
        tls = options.get(
            "tls", options.get("ssl", "true" if parsed.scheme == "mongodb+srv" else "false")
        )
        unsafe = any(
            options.get(k) in ("true", "1")
            for k in ("tlsinsecure", "tlsallowinvalidcertificates", "tlsallowinvalidhostnames")
        )
        if (
            parsed.scheme not in ("mongodb", "mongodb+srv")
            or not parsed.username
            or not parsed.password
            or tls != "true"
            or unsafe
        ):
            raise BackupError(
                "Production operational database access requires credentials and verified TLS"
            )
    ca = os.environ.get(f"{prefix}_MONGO_TLS_CA_FILE")
    return AsyncMongoClient(
        uri,
        tz_aware=True,
        serverSelectionTimeoutMS=5000,
        w="majority",
        wTimeoutMS=5000,
        **({"tlsCAFile": ca} if ca else {}),
    )
