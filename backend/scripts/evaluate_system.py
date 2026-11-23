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
from collections import defaultdict
from contextlib import AsyncExitStack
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


def capture_profile(response, elapsed_ms, profiles):
    for timing in response.headers.get("server-timing", "").split(","):
        name, _, duration = timing.strip().partition(";dur=")
        if duration:
            profiles[name].append(float(duration))
    if "server-timing" in response.headers:
        server = dict(
            item.strip().split(";dur=") for item in response.headers["server-timing"].split(",")
        )["server"]
        profiles["outside_app"].append(max(0, elapsed_ms - float(server)))
    profiles["decoded_bytes"].append(len(response.content))
    profiles["wire_bytes"].append(
        response.extensions.get("wire_bytes", response.num_bytes_downloaded)
    )
    for header, name in [
        ("x-db-commands", "db_commands"),
        ("x-transaction-retries", "transaction_retries"),
    ]:
        if header in response.headers:
            profiles[name].append(int(response.headers[header]))


def summarize_profiles(profiles):
    return {
        name: {
            "samples": len(values),
            "mean": sum(values) / len(values),
            **{k.removesuffix("_ms"): v for k, v in percentiles(values).items()},
        }
        for name, values in profiles.items()
        if values
    }


async def seed_allocation_case(db, users, now, index):
    """Seed a frozen 1,000-application/1,500-room cohort; setup is outside timing."""
    import hashlib

    hid, cid = str(ObjectId()), str(ObjectId())
    seed = secrets.token_hex(32)
    await db.hostels.insert_one(
        {
            "_id": ObjectId(hid),
            "name": "Allocation benchmark",
            "code": f"ALLOC{index}",
            "active": True,
        }
    )
    await db.users.update_many(
        {"_id": {"$in": [u["_id"] for u in users[:1000]]}}, {"$addToSet": {"hostel_ids": hid}}
    )
    await db.cycles.insert_one(
        {
            "_id": ObjectId(cid),
            "hostel_id": hid,
            "name": "Full allocation benchmark",
            "status": "APPLICATIONS_CLOSED",
            "freeze_hours": 48,
            "policy": {},
            "seed_secret": seed,
            "seed_commitment": hashlib.sha256(bytes.fromhex(seed)).hexdigest(),
            "updated_at": now,
        }
    )
    rooms = [
        {
            "_id": ObjectId(),
            "hostel_id": hid,
            "floor_no": i // 100,
            "room_no": str(10000 + i),
            "capacity": 1,
            "status": "ACTIVE",
        }
        for i in range(1500)
    ]
    await db.rooms.insert_many(rooms)
    await db.room_inventory.insert_many(
        [
            {
                "cycle_id": cid,
                "room_id": str(r["_id"]),
                "hostel_id": hid,
                "floor_no": r["floor_no"],
                "capacity": 1,
                "status": "AVAILABLE",
                "is_live": True,
                "version": 0,
            }
            for r in rooms
        ]
    )
    groups, memberships, apps = [], [], []
    for i, user in enumerate(users[:1000]):
        gid, uid = str(ObjectId()), str(user["_id"])
        groups.append({"_id": ObjectId(gid), "cycle_id": cid, "leader_id": uid, "status": "LOCKED"})
        memberships.append({"cycle_id": cid, "group_id": gid, "user_id": uid, "status": "ACCEPTED"})
        apps.append(
            {
                "cycle_id": cid,
                "group_id": gid,
                "member_ids": [uid],
                "group_size": 1,
                "status": "SUBMITTED",
                "ranked_choices": [{"kind": "ROOM", "room_id": str(rooms[i]["_id"])}],
                "fallback": "NONE",
                "tier": 1,
                "weight": 4,
            }
        )
    await db.groups.insert_many(groups)
    await db.memberships.insert_many(memberships)
    await db.applications.insert_many(apps)
    return cid


async def main(
    out,
    load_only=False,
    api_instances=2,
    allocation_runs=3,
    driver="users",
    distinct_accepts=False,
    journal_interval_ms=100,
):
    out = Path(out)
    out.mkdir(parents=True, exist_ok=True)
    result = {
        "recorded_at_utc": datetime.now(UTC).isoformat(),
        "host": {
            "platform": platform.platform(),
            "cpu_count": os.cpu_count(),
            "python": sys.version.split()[0],
        },
        "scope": f"loopback TCP, {api_instances} single-process Uvicorn instances, three local MongoDB nodes; synthetic data",
        "configuration": {
            "api_instances": api_instances,
            "allocation_runs": allocation_runs,
            "http_max_connections": 250,
            "load_only": load_only,
            "driver": driver,
            "distinct_accepts": distinct_accepts,
            "journal_interval_ms": journal_interval_ms,
            "write_concern": "majority",
        },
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
        PERFORMANCE_DIAGNOSTICS="true",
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
                "--journalCommitInterval",
                str(journal_interval_ms),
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
        replica_config = (await client.admin.command("replSetGetConfig"))["config"]
        result["configuration"]["majority_journaling"] = replica_config.get(
            "writeConcernMajorityJournalDefault", True
        )
        from app.core.config import get_settings
        from app.core.security import create_access_token
        from app.db.indexes import create_indexes
        from app.db.validators import create_validators
        from app.worker import run_invariant_check

        db = client[dbname]
        settings = get_settings()
        result["configuration"]["mongo_pool"] = {
            name: getattr(settings, name)
            for name in (
                "MONGO_MAX_POOL_SIZE",
                "MONGO_MIN_POOL_SIZE",
                "MONGO_MAX_CONNECTING",
                "MONGO_WAIT_QUEUE_TIMEOUT_MS",
            )
        }
        result["mongo_version"] = (await client.admin.command("buildInfo"))["version"]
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
        tokens = [create_access_token(str(u["_id"]), "STUDENT", 0) for u in users[:200]]

        async def hold_cycle(label, group_count=50):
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
            for i in range(group_count):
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
        api_ports = list(range(28220, 28220 + api_instances))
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
        async with (
            httpx.AsyncClient(
                timeout=60,
                limits=httpx.Limits(max_connections=250, max_keepalive_connections=250),
            ) as http,
            AsyncExitStack() as driver_stack,
        ):
            aio_driver = None
            if driver == "aiohttp":
                import aiohttp

                session = await driver_stack.enter_async_context(
                    aiohttp.ClientSession(
                        timeout=aiohttp.ClientTimeout(total=60),
                        connector=aiohttp.TCPConnector(limit=250),
                        auto_decompress=False,
                    )
                )

                class AioDriver:
                    async def request(self, method, url, **kwargs):
                        async with session.request(
                            method, url, allow_redirects=False, **kwargs
                        ) as response:
                            wire = await response.read()
                            return httpx.Response(
                                response.status,
                                headers=response.headers,
                                content=wire,
                                request=httpx.Request(method, url),
                                extensions={"wire_bytes": len(wire)},
                            )

                    async def get(self, url, **kwargs):
                        return await self.request("GET", url, **kwargs)

                aio_driver = AioDriver()
                result["configuration"]["aiohttp_version"] = aiohttp.__version__
            user_clients = (
                [
                    await driver_stack.enter_async_context(
                        httpx.AsyncClient(
                            timeout=60,
                            verify=False,
                            limits=httpx.Limits(
                                max_connections=api_instances,
                                max_keepalive_connections=api_instances,
                            ),
                        )
                    )
                    for _ in range(200)
                ]
                if driver == "users"
                else []
            )

            async def ready(port):
                return (
                    await http.get(f"http://127.0.0.1:{port}/api/v1/health/ready")
                ).status_code == 200

            for port in api_ports:
                await wait_until(lambda p=port: ready(p))

            async def snapshot_metrics(label):
                files = []
                for i, port in enumerate(api_ports):
                    response = await http.get(f"http://127.0.0.1:{port}/api/v1/metrics")
                    response.raise_for_status()
                    filename = f"{label}-api{i}.prom"
                    (out / filename).write_text(response.text)
                    files.append(filename)
                return files

            async def batch(label, requests, concurrency):
                semaphore = asyncio.Semaphore(concurrency)
                timings, errors = [], []
                profiles = defaultdict(list)
                before = await snapshot_metrics(f"{len(result.get('load', []))}-before")

                async def one(index, method, path, uid, transport=http):
                    async with semaphore:
                        start = time.perf_counter()
                        try:
                            response = await transport.request(
                                method,
                                f"http://127.0.0.1:{api_ports[index % len(api_ports)]}/api/v1{path}",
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
                            capture_profile(
                                response, (time.perf_counter() - start) * 1000, profiles
                            )
                        except Exception as exc:
                            errors.append({"exception": type(exc).__name__})
                        timings.append((time.perf_counter() - start) * 1000)

                start = time.perf_counter()
                if driver == "shared":
                    await asyncio.gather(*[one(i, *r) for i, r in enumerate(requests)])
                else:

                    async def user(slot):
                        for index in range(slot, len(requests), concurrency):
                            await one(
                                index,
                                *requests[index],
                                transport=user_clients[slot] if driver == "users" else aio_driver,
                            )

                    await asyncio.gather(*(user(slot) for slot in range(concurrency)))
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
                    "profiles": summarize_profiles(profiles),
                    "metric_snapshots": {
                        "before": before,
                        "after": await snapshot_metrics(f"{len(result.get('load', []))}-after"),
                    },
                    "api_target_ms": 300,
                    "availability_target_ms": 150 if label.startswith("browse") else None,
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
                profiles = defaultdict(list)
                before = await snapshot_metrics(f"{len(result.get('load', []))}-before")

                async def paced_user(index):
                    transport = (
                        user_clients[index]
                        if driver == "users"
                        else aio_driver if driver == "aiohttp" else http
                    )
                    await asyncio.sleep(index / population)
                    for _ in range(10):
                        start = time.perf_counter()
                        try:
                            response = await transport.get(
                                f"http://127.0.0.1:{api_ports[index % len(api_ports)]}/api/v1/cycles/{cid100}/rooms",
                                headers={"Authorization": f"Bearer {tokens[0]}"},
                            )
                            if response.status_code != 200:
                                errors.append(response.status_code)
                            capture_profile(
                                response, (time.perf_counter() - start) * 1000, profiles
                            )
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
                    "profiles": summarize_profiles(profiles),
                    "metric_snapshots": {
                        "before": before,
                        "after": await snapshot_metrics(f"{len(result.get('load', []))}-after"),
                    },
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

            if distinct_accepts:
                _, distinct_aids = await hold_cycle("C200DISTINCT", group_count=100)
                await batch(
                    "accept_200_distinct_members",
                    [
                        ("POST", f"/allotments/{distinct_aids[i // 2]}/accept", i)
                        for i in range(200)
                    ],
                    200,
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
                ("rooms", {"_id": {"$in": [r["_id"] for r in scale_rooms]}}),
                ("cycles", {"_id": ObjectId(scale_cid)}),
                ("hostels", {"_id": ObjectId(base_hostel)}),
                ("credit_accounts", {"user_id": str(users[0]["_id"])}),
                ("applications", {"cycle_id": cid100}),
                ("memberships", {"cycle_id": cid100, "user_id": str(users[0]["_id"])}),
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

            if allocation_runs:
                from app.repositories.catalogue import (
                    AVAILABILITY_INVENTORY_PROJECTION,
                    AVAILABILITY_ROOM_PROJECTION,
                )

                indexes = set()

                def collect_indexes(value):
                    if isinstance(value, dict):
                        for name, item in value.items():
                            if name == "indexName":
                                indexes.add(item)
                            collect_indexes(item)
                    elif isinstance(value, list):
                        for item in value:
                            collect_indexes(item)

                plans = {}
                for name, collection, query, projection in [
                    (
                        "inventory",
                        "room_inventory",
                        {"cycle_id": scale_cid},
                        AVAILABILITY_INVENTORY_PROJECTION,
                    ),
                    (
                        "room_metadata",
                        "rooms",
                        {"_id": {"$in": [r["_id"] for r in scale_rooms]}},
                        AVAILABILITY_ROOM_PROJECTION,
                    ),
                ]:
                    plan = await db.command(
                        "explain",
                        {"find": collection, "filter": query, "projection": projection},
                        verbosity="executionStats",
                    )
                    collect_indexes(plan)
                    plans[name] = {
                        "collection_scan": '"COLLSCAN"'
                        in json.dumps(plan["queryPlanner"], default=str),
                        "returned": plan["executionStats"]["nReturned"],
                        "docs_examined": plan["executionStats"]["totalDocsExamined"],
                    }
                result["availability_query_plan"] = {
                    "strategy": "batched_indexed_reads",
                    "collection_scan": any(plan["collection_scan"] for plan in plans.values()),
                    "indexes_used": sorted(indexes),
                    "queries": plans,
                }
                admin_id = ObjectId()
                await db.users.insert_one(
                    {
                        "_id": admin_id,
                        "email": "allocation-admin@synthetic.invalid",
                        "role": "SUPER_ADMIN",
                        "status": "ACTIVE",
                        "token_version": 0,
                    }
                )
                admin_token = create_access_token(str(admin_id), "SUPER_ADMIN", 0)
                durations, profiles = [], defaultdict(list)
                for index in range(allocation_runs):
                    allocation_cid = await seed_allocation_case(db, users, now, index)
                    start = time.perf_counter()
                    response = await http.post(
                        f"http://127.0.0.1:{api_ports[0]}/api/v1/admin/cycles/{allocation_cid}/allocate",
                        headers={"Authorization": f"Bearer {admin_token}"},
                    )
                    elapsed = (time.perf_counter() - start) * 1000
                    response.raise_for_status()
                    durations.append(elapsed)
                    capture_profile(response, elapsed, profiles)
                    assert (
                        await db.allotments.count_documents(
                            {"cycle_id": allocation_cid, "status": "HELD"}
                        )
                        == 1000
                    )
                    assert (
                        await db.allocation_runs.count_documents(
                            {"cycle_id": allocation_cid, "type": "MAIN"}
                        )
                        == 1
                    )
                result["allocation_api_1000_applications"] = {
                    "samples": allocation_runs,
                    "applications": 1000,
                    "rooms": 1500,
                    "errors": 0,
                    "target_ms": 5000,
                    **percentiles(durations),
                    "profiles": summarize_profiles(profiles),
                }
                print(
                    json.dumps(
                        {
                            "name": "allocation_api_1000_applications",
                            **result["allocation_api_1000_applications"],
                        }
                    ),
                    flush=True,
                )
                result["allocation_api_1000_applications"]["target_met"] = (
                    result["allocation_api_1000_applications"]["p95_ms"] < 5000
                )
                result["invariants_after_allocation"] = await run_invariant_check(db)

            for row in result["load"]:
                row["api_target_met"] = row["errors"] == 0 and row["p95_ms"] < 300
                row["availability_target_met"] = (
                    row["errors"] == 0 and row["p95_ms"] < 150
                    if row["name"].startswith("browse")
                    else None
                )
            result["all_api_latency_targets_met"] = all(
                row["api_target_met"] for row in result["load"]
            )
            result["all_availability_latency_targets_met"] = all(
                row["availability_target_met"]
                for row in result["load"]
                if row["name"].startswith("browse")
            )
            if load_only:
                result["completed"] = True
                (out / "results.json").write_text(json.dumps(result, indent=2) + "\n")
                return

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
    parser.add_argument(
        "--load-only",
        action="store_true",
        help="Run unchanged load cases and allocation, skipping recovery/backup drills",
    )
    parser.add_argument("--api-instances", type=int, choices=range(2, 9), default=2)
    parser.add_argument(
        "--distinct-accepts",
        action="store_true",
        help="Add a separate 200-distinct-member acceptance case; retain both original acceptance cases",
    )
    parser.add_argument("--allocation-runs", type=int, choices=range(0, 11), default=3)
    parser.add_argument(
        "--journal-interval-ms",
        type=int,
        choices=range(1, 501),
        default=100,
        help="Explicit MongoDB journal interval; lower intervals trade more disk I/O for shorter journal waits, without disabling majority journaling",
    )
    parser.add_argument(
        "--driver",
        choices=("users", "shared", "aiohttp"),
        default="users",
        help="HTTPX per-user, original HTTPX shared pool, or optional aiohttp cross-check; request counts/concurrency stay unchanged",
    )
    args = parser.parse_args()
    asyncio.run(
        main(
            args.out,
            args.load_only,
            args.api_instances,
            args.allocation_runs,
            args.driver,
            args.distinct_accepts,
            args.journal_interval_ms,
        )
    )
