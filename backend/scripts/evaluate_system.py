#!/usr/bin/env python3
"""Local-only TCP load, three-node failover, process recovery, backup/restore drill.

Creates disposable mongod nodes and synthetic data. Never reads the configured
application database. Requires mongod/mongodump/mongorestore on PATH.
"""

import argparse
import asyncio
import json
import os
import platform
import secrets
import subprocess
import sys
import tempfile
import time
import uuid
from datetime import UTC, datetime, timedelta
from pathlib import Path

import httpx
from bson import ObjectId
from pymongo import AsyncMongoClient
from pymongo.errors import AutoReconnect, OperationFailure

BACKEND = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(BACKEND))


def percentiles(samples):
    values = sorted(samples)

    def p(q):
        position = (len(values) - 1) * q
        low = int(position)
        return values[low] + (values[min(low + 1, len(values) - 1)] - values[low]) * (
            position - low
        )

    return {
        "p50_ms": p(0.5),
        "p95_ms": p(0.95),
        "p99_ms": p(0.99),
        "max_ms": max(values),
    }


async def wait_until(operation, timeout=30):
    start = time.perf_counter()
    last = None
    while time.perf_counter() - start < timeout:
        try:
            value = await operation()
            if value:
                return time.perf_counter() - start
        except Exception as exc:
            last = type(exc).__name__
        await asyncio.sleep(0.1)
    raise TimeoutError(f"Condition did not become ready within {timeout}s ({last})")


async def main(out):
    out = Path(out)
    out.mkdir(parents=True, exist_ok=True)
    result = {
        "recorded_at_utc": datetime.now(UTC).isoformat(),
        "host": {
            "platform": platform.platform(),
            "cpu_count": os.cpu_count(),
            "python": sys.version.split()[0],
        },
        "scope": "loopback TCP, two single-process Uvicorn instances, three local MongoDB nodes; synthetic data",
    }
    children = []
    logs = []
    scratch = tempfile.TemporaryDirectory(prefix="fairnest-evaluation-")
    root = Path(scratch.name)
    ports = [27220, 27221, 27222]
    uri = (
        "mongodb://"
        + ",".join(f"127.0.0.1:{p}" for p in ports)
        + "/?replicaSet=evalrs&serverSelectionTimeoutMS=10000"
    )
    dbname = "fairnest_eval_" + uuid.uuid4().hex[:8]
    os.environ.update(
        MONGO_URI=uri,
        MONGO_DB=dbname,
        JWT_SECRET=secrets.token_hex(32),
        ALLOWED_EMAIL_DOMAINS="",
        LOG_LEVEL="WARNING",
        SMTP_HOST="",
    )
    client = None

    def spawn(command, name):
        log = (root / f"{name}.log").open("w")
        logs.append(log)
        process = subprocess.Popen(
            command,
            cwd=BACKEND,
            env=os.environ.copy(),
            stdout=log,
            stderr=subprocess.STDOUT,
        )
        children.append(process)
        return process

    def mongo_node(index):
        data = root / f"mongo{index}"
        data.mkdir(exist_ok=True)
        return spawn(
            [
                "mongod",
                "--dbpath",
                str(data),
                "--port",
                str(ports[index]),
                "--bind_ip",
                "127.0.0.1",
                "--replSet",
                "evalrs",
                "--oplogSize",
                "64",
            ],
            f"mongo{index}",
        )

    try:
        nodes = [mongo_node(i) for i in range(3)]
        direct = AsyncMongoClient(
            f"mongodb://127.0.0.1:{ports[0]}/?directConnection=true",
            serverSelectionTimeoutMS=1000,
        )
        await wait_until(lambda: direct.admin.command("ping"))
        await direct.admin.command(
            "replSetInitiate",
            {
                "_id": "evalrs",
                "members": [{"_id": i, "host": f"127.0.0.1:{p}"} for i, p in enumerate(ports)],
                "settings": {"electionTimeoutMillis": 2000},
            },
        )
        await direct.close()
        client = AsyncMongoClient(uri, w="majority", tz_aware=True)
        await wait_until(lambda: client.admin.command("ping"))
        from app.core.security import create_access_token
        from app.db.indexes import create_indexes
        from app.db.validators import create_validators
        from app.worker import run_invariant_check

        db = client[dbname]
        await create_indexes(db)
        await create_validators(db)
        now = datetime.now(UTC)
        base_hostel, scale_hostel = str(ObjectId()), str(ObjectId())
        await db.hostels.insert_many(
            [
                {
                    "_id": ObjectId(h),
                    "name": name,
                    "code": name,
                    "active": True,
                    "allowed_gender": "ANY",
                }
                for h, name in [(base_hostel, "BASE"), (scale_hostel, "SCALE")]
            ]
        )
        users = [
            {
                "_id": ObjectId(),
                "email": f"u{i}@synthetic.invalid",
                "name": f"Synthetic {i}",
                "roll_no": f"R{i:05d}",
                "role": "STUDENT",
                "status": "ACTIVE",
                "token_version": 0,
                "hostel_ids": [base_hostel, scale_hostel],
                "gender": "M",
            }
            for i in range(5000)
        ]
        await db.users.insert_many(users)
        await db.credit_accounts.insert_many(
            [{"user_id": str(u["_id"]), "credits": 3} for u in users]
        )
        tokens = [create_access_token(str(u["_id"]), "STUDENT", 0) for u in users[:100]]

        async def hold_cycle(label):
            cid = str(ObjectId())
            await db.cycles.insert_one(
                {
                    "_id": ObjectId(cid),
                    "name": label,
                    "hostel_id": base_hostel,
                    "status": "ALLOTMENT_ACTIVE",
                    "freeze_hours": 48,
                    "policy": {},
                    "final_deadline_at": now + timedelta(days=3),
                    "updated_at": now,
                }
            )
            aids = []
            for i in range(50):
                rid, aid, appid, gid = (
                    str(ObjectId()),
                    str(ObjectId()),
                    str(ObjectId()),
                    str(ObjectId()),
                )
                members = [
                    {
                        "user_id": str(u["_id"]),
                        "accept_status": "PENDING",
                        "accepted_at": None,
                    }
                    for u in users[2 * i : 2 * i + 2]
                ]
                await db.rooms.insert_one(
                    {
                        "_id": ObjectId(rid),
                        "hostel_id": base_hostel,
                        "floor_no": i // 10,
                        "room_no": f"{label}-{i}",
                        "capacity": 2,
                        "status": "ACTIVE",
                    }
                )
                await db.room_inventory.insert_one(
                    {
                        "cycle_id": cid,
                        "room_id": rid,
                        "hostel_id": base_hostel,
                        "floor_no": i // 10,
                        "capacity": 2,
                        "status": "HELD",
                        "is_live": True,
                        "allotment_id": aid,
                        "version": 0,
                    }
                )
                await db.applications.insert_one(
                    {
                        "_id": ObjectId(appid),
                        "cycle_id": cid,
                        "group_id": gid,
                        "member_ids": [m["user_id"] for m in members],
                        "group_size": 2,
                        "status": "ALLOTTED",
                        "ranked_choices": [{"kind": "ROOM", "room_id": rid}],
                        "weight": 4,
                        "tier": 1,
                    }
                )
                await db.allotments.insert_one(
                    {
                        "_id": ObjectId(aid),
                        "cycle_id": cid,
                        "application_id": appid,
                        "group_id": gid,
                        "room_id": rid,
                        "group_size": 2,
                        "rank_obtained": 1,
                        "round_no": 1,
                        "members": members,
                        "status": "HELD",
                        "is_active": True,
                        "expires_at": now + timedelta(days=2),
                        "grace_used": False,
                        "created_at": now,
                    }
                )
                aids.append(aid)
            return cid, aids

        cid100, aids100 = await hold_cycle("C100")
        cid200, aids200 = await hold_cycle("C200")
        scale_cid = str(ObjectId())
        await db.cycles.insert_one(
            {
                "_id": ObjectId(scale_cid),
                "hostel_id": scale_hostel,
                "name": "Scale",
                "status": "APPLICATIONS_OPEN",
                "apply_close_at": now + timedelta(days=2),
                "updated_at": now,
            }
        )
        scale_rooms = [
            {
                "_id": ObjectId(),
                "hostel_id": scale_hostel,
                "floor_no": i // 100,
                "room_no": str(10000 + i),
                "capacity": 1 + i % 4,
                "status": "ACTIVE",
            }
            for i in range(1500)
        ]
        await db.rooms.insert_many(scale_rooms)
        await db.room_inventory.insert_many(
            [
                {
                    "cycle_id": scale_cid,
                    "room_id": str(r["_id"]),
                    "hostel_id": scale_hostel,
                    "floor_no": r["floor_no"],
                    "capacity": r["capacity"],
                    "status": "AVAILABLE",
                    "is_live": True,
                    "version": 0,
                }
                for r in scale_rooms
            ]
        )
        api_ports = [28220, 28221]
        backends = [
            spawn(
                [
                    sys.executable,
                    "-m",
                    "uvicorn",
                    "app.main:app",
                    "--host",
                    "127.0.0.1",
                    "--port",
                    str(p),
                    "--no-access-log",
                    "--log-level",
                    "warning",
                ],
                f"api{i}",
            )
            for i, p in enumerate(api_ports)
        ]
        async with httpx.AsyncClient(
            timeout=60,
            limits=httpx.Limits(max_connections=250, max_keepalive_connections=250),
        ) as http:

            async def ready(port):
                return (
                    await http.get(f"http://127.0.0.1:{port}/api/v1/health/ready")
                ).status_code == 200

            for port in api_ports:
                await wait_until(lambda p=port: ready(p))

            async def batch(label, requests, concurrency):
                semaphore = asyncio.Semaphore(concurrency)
                timings, errors = [], []

                async def one(index, method, path, uid):
                    async with semaphore:
                        start = time.perf_counter()
                        try:
                            response = await http.request(
                                method,
                                f"http://127.0.0.1:{api_ports[index % 2]}/api/v1{path}",
                                headers={"Authorization": f"Bearer {tokens[uid]}"},
                                json={} if method == "POST" else None,
                            )
                            if response.status_code != 200:
                                errors.append(
                                    {
                                        "status": response.status_code,
                                        "code": response.json().get("error", {}).get("code"),
                                    }
                                )
                        except Exception as exc:
                            errors.append({"exception": type(exc).__name__})
                        timings.append((time.perf_counter() - start) * 1000)

                start = time.perf_counter()
                await asyncio.gather(*[one(i, *r) for i, r in enumerate(requests)])
                elapsed = time.perf_counter() - start
                row = {
                    "name": label,
                    "concurrency": concurrency,
                    "requests": len(requests),
                    "seconds": elapsed,
                    "requests_per_second": len(requests) / elapsed,
                    "errors": len(errors),
                    "error_examples": errors[:5],
                    **percentiles(timings),
                }
                result.setdefault("load", []).append(row)
                print(json.dumps(row), flush=True)

            await batch(
                "browse_project_scale_cold",
                [("GET", f"/cycles/{cid100}/rooms", 0)] * 600,
                100,
            )
            for population in (100, 200):
                timings, errors = [], []

                async def paced_user(index):
                    await asyncio.sleep(index / population)
                    for _ in range(10):
                        start = time.perf_counter()
                        try:
                            response = await http.get(
                                f"http://127.0.0.1:{api_ports[index % 2]}/api/v1/cycles/{cid100}/rooms",
                                headers={"Authorization": f"Bearer {tokens[0]}"},
                            )
                            if response.status_code != 200:
                                errors.append(response.status_code)
                        except Exception as exc:
                            errors.append(type(exc).__name__)
                        timings.append((time.perf_counter() - start) * 1000)
                        await asyncio.sleep(1)

                started = time.perf_counter()
                await asyncio.gather(*[paced_user(i) for i in range(population)])
                row = {
                    "name": "browse_user_paced",
                    "users": population,
                    "think_seconds": 1,
                    "requests": len(timings),
                    "seconds": time.perf_counter() - started,
                    "errors": len(errors),
                    **percentiles(timings),
                }
                result.setdefault("load", []).append(row)
                print(json.dumps(row), flush=True)
            for concurrency in (100, 200):
                await batch(
                    "browse_project_scale_warm",
                    [("GET", f"/cycles/{cid100}/rooms", 0)] * 2000,
                    concurrency,
                )
            await batch(
                "browse_5000_students_1500_rooms",
                [("GET", f"/cycles/{scale_cid}/rooms", 0)] * 400,
                100,
            )
            scale_response = await http.get(
                f"http://127.0.0.1:{api_ports[0]}/api/v1/cycles/{scale_cid}/rooms",
                headers={"Authorization": f"Bearer {tokens[0]}"},
            )
            result["scale_rows_returned"] = len(scale_response.json())
            for concurrency, aids in [(100, aids100), (200, aids200)]:
                await batch(
                    "accept_group_holds",
                    [("POST", f"/allotments/{aids[i // 2]}/accept", i) for i in range(100)]
                    * (concurrency // 100),
                    concurrency,
                )

            result["invariants_after_load"] = await run_invariant_check(db)
            result["confirmed_after_load"] = await db.allotments.count_documents(
                {"status": "CONFIRMED"}
            )
            # Pure allocator timing is separate from MongoDB commit and HTTP latency.
            from app.allocator.core import AppIn, Choice, Policy, RoomIn, allocate

            rooms = {f"r{i}": RoomIn("H", i // 100, str(i), 1) for i in range(1500)}
            apps = [
                AppIn(f"a{i}", 1, 1, [Choice("ROOM", room_id=f"r{i}")], "NONE", 4)
                for i in range(1000)
            ]
            timings = []
            for seed in range(10):
                start = time.perf_counter()
                allocation = allocate(apps, rooms, set(rooms), str(seed).encode(), Policy())
                timings.append((time.perf_counter() - start) * 1000)
                assert len(allocation.allotments) == 1000
            result["allocator_1000_applications"] = percentiles(timings)
            result["explain"] = {}
            for collection, query in [
                ("users", {"_id": users[0]["_id"]}),
                ("room_inventory", {"cycle_id": cid100, "status": "CONFIRMED"}),
                (
                    "allotments",
                    {
                        "cycle_id": cid100,
                        "application_id": (await db.applications.find_one({"cycle_id": cid100}))[
                            "_id"
                        ].__str__(),
                        "is_active": True,
                    },
                ),
            ]:
                explain = await db.command(
                    "explain",
                    {"find": collection, "filter": query},
                    verbosity="executionStats",
                )
                stats = explain["executionStats"]
                result["explain"][collection] = {
                    "returned": stats["nReturned"],
                    "docs_examined": stats["totalDocsExamined"],
                    "keys_examined": stats["totalKeysExamined"],
                    "collection_scan": '"COLLSCAN"'
                    in json.dumps(explain["queryPlanner"], default=str),
                }

            # Actual primary step-down; sample readiness across election.
            hello = await client.admin.command("hello")
            old_primary = hello["primary"]
            primary_client = AsyncMongoClient(
                f"mongodb://{old_primary}/?directConnection=true",
                serverSelectionTimeoutMS=1000,
            )
            started = time.perf_counter()
            try:
                await primary_client.admin.command("replSetStepDown", 10, force=True)
            except (AutoReconnect, OperationFailure):
                pass
            await primary_client.close()

            async def new_primary():
                return (await client.admin.command("hello")).get("primary") != old_primary

            await wait_until(new_primary, 30)
            result["primary_election_seconds"] = time.perf_counter() - started
            result["confirmed_after_election"] = await db.allotments.count_documents(
                {"status": "CONFIRMED"}
            )
            assert result["confirmed_after_election"] == result["confirmed_after_load"]

            # Kill one backend; verify the survivor then restart the failed process.
            backends[0].kill()
            backends[0].wait(timeout=10)
            start = time.perf_counter()
            survivor = await http.get(
                f"http://127.0.0.1:{api_ports[1]}/api/v1/cycles/{cid100}/rooms",
                headers={"Authorization": f"Bearer {tokens[0]}"},
            )
            result["backend_survivor"] = {
                "status": survivor.status_code,
                "latency_ms": (time.perf_counter() - start) * 1000,
            }
            spawn(
                [
                    sys.executable,
                    "-m",
                    "uvicorn",
                    "app.main:app",
                    "--host",
                    "127.0.0.1",
                    "--port",
                    str(api_ports[0]),
                    "--no-access-log",
                    "--log-level",
                    "warning",
                ],
                "api_restarted",
            )
            result["backend_restart_seconds"] = await wait_until(lambda: ready(api_ports[0]))

            # Kill and restart a replica; majority-confirmed records survive.
            primary = (await client.admin.command("hello"))["primary"]
            index = ports.index(int(primary.rsplit(":", 1)[1]))
            nodes[index].kill()
            nodes[index].wait(timeout=10)
            start = time.perf_counter()
            await wait_until(lambda: db.allotments.count_documents({"status": "CONFIRMED"}), 30)
            result["primary_process_loss_recovery_seconds"] = time.perf_counter() - start
            nodes[index] = mongo_node(index)
            await asyncio.sleep(2)
            result["confirmed_after_primary_restart"] = await db.allotments.count_documents(
                {"status": "CONFIRMED"}
            )

            # Backlog recovery after a worker process dies, independent of HTTP.
            worker_process = spawn([sys.executable, "-m", "app.worker"], "worker_before_kill")
            await asyncio.sleep(0.5)
            worker_process.kill()
            worker_process.wait(timeout=10)
            recovery_cid, recovery_aids = await hold_cycle("RECOVERY")
            booking = await db.allotments.find_one({"_id": ObjectId(recovery_aids[0])})
            await db.allotments.update_one(
                {"_id": booking["_id"]},
                {"$set": {"expires_at": now - timedelta(hours=1), "grace_used": True}},
            )
            spawn([sys.executable, "-m", "app.worker"], "worker_restarted")

            async def expired():
                return (await db.allotments.find_one({"_id": booking["_id"]}))[
                    "status"
                ] == "EXPIRED"

            result["worker_backlog_recovery_seconds"] = await wait_until(expired, 30)
            result["invariants_after_recovery"] = await run_invariant_check(db)

        archive = root / "backup.archive.gz"
        dump = await asyncio.create_subprocess_exec(
            "mongodump",
            "--uri",
            uri,
            "--db",
            dbname,
            "--archive=" + str(archive),
            "--gzip",
            stdout=asyncio.subprocess.DEVNULL,
            stderr=asyncio.subprocess.DEVNULL,
        )
        assert await dump.wait() == 0
        restored_name = dbname + "_restore"
        start = time.perf_counter()
        restore = await asyncio.create_subprocess_exec(
            "mongorestore",
            "--uri",
            uri,
            "--archive=" + str(archive),
            "--gzip",
            "--nsFrom=" + dbname + ".*",
            "--nsTo=" + restored_name + ".*",
            stdout=asyncio.subprocess.DEVNULL,
            stderr=asyncio.subprocess.DEVNULL,
        )
        assert await restore.wait() == 0
        restored = client[restored_name]
        result["backup_restore"] = {
            "seconds": time.perf_counter() - start,
            "archive_bytes": archive.stat().st_size,
            "original_allotments": await db.allotments.count_documents({}),
            "restored_allotments": await restored.allotments.count_documents({}),
            "invariants": await run_invariant_check(restored),
        }
        assert (
            result["backup_restore"]["original_allotments"]
            == result["backup_restore"]["restored_allotments"]
        )
        result["completed"] = True
        (out / "results.json").write_text(json.dumps(result, indent=2) + "\n")
    finally:
        if client:
            await client.close()
        for child in reversed(children):
            if child.poll() is None:
                child.terminate()
        for child in reversed(children):
            try:
                child.wait(timeout=10)
            except subprocess.TimeoutExpired:
                child.kill()
                child.wait()
        # Preserve synthetic process logs for diagnosing failed drills.
        for log in logs:
            log.close()
        for log in root.glob("*.log"):
            (out / (log.stem + ".txt")).write_text(log.read_text(errors="replace"))
        if not result.get("completed"):
            (out / "partial-results.json").write_text(json.dumps(result, indent=2) + "\n")
        scratch.cleanup()


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--out", default="evaluation/system")
    args = parser.parse_args()
    asyncio.run(main(args.out))
