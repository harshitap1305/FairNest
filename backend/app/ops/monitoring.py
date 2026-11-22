"""Private Prometheus exporter; database failures remain observable as failed collection."""

import asyncio
import json
import time
from contextlib import asynccontextmanager

from app.core import clock, metrics

_heartbeat = 0.0
_job_success = {}
_job_failures = {}
_transaction_failures = {"database": 0, "application": 0}
_transaction_retries = 0


def register_jobs(names):
    for name in names:
        _job_success.setdefault(name, 0)
        _job_failures.setdefault(name, 0)


def heartbeat_seen():
    global _heartbeat
    _heartbeat = time.time()


def job_finished(name, succeeded):
    if succeeded:
        _job_success[name] = time.time()
    else:
        _job_failures[name] = _job_failures.get(name, 0) + 1


def transaction_finished(retries, failure=None):
    global _transaction_retries
    _transaction_retries += retries
    if failure:
        _transaction_failures[failure] += 1


async def collect(db, role):
    lines = [metrics.render(), "# TYPE fairnest_operational_collection_success gauge"]
    for kind, count in _transaction_failures.items():
        lines.append(f'fairnest_transaction_failures_total{{kind="{kind}"}} {count}')
    lines.append(f"fairnest_transaction_retries_total {_transaction_retries}")
    if role in ("worker", "email_worker"):
        lines.append(
            f'fairnest_worker_last_heartbeat_timestamp_seconds{{worker="{role}"}} {_heartbeat}'
        )
        for name, value in _job_success.items():
            lines.append(
                f"fairnest_job_last_success_timestamp_seconds{{job_name={json.dumps(name)}}} {value}"
            )
        for name, value in _job_failures.items():
            lines.append(f"fairnest_job_failures_total{{job_name={json.dumps(name)}}} {value}")
    try:
        async with asyncio.timeout(5):
            now = clock.now()
            overdue = await db.allotments.count_documents(
                {"status": "HELD", "expires_at": {"$lt": now}}
            )
            oldest_hold = await db.allotments.find_one(
                {"status": "HELD", "expires_at": {"$lt": now}},
                {"expires_at": 1},
                sort=[("expires_at", 1)],
            )
            pending = await db.outbox.count_documents({"status": {"$in": ["PENDING", "SENDING"]}})
            oldest = await db.outbox.find_one(
                {"status": {"$in": ["PENDING", "SENDING"]}},
                {"created_at": 1},
                sort=[("created_at", 1)],
            )
            invariant = await db.job_locks.find_one({"job_name": "invariant_result"}) or {}
            backup = await db.job_locks.find_one({"job_name": "backup"}) or {}
            lines += [
                f"fairnest_overdue_holds {overdue}",
                f"fairnest_oldest_overdue_hold_seconds {max(0, (now - oldest_hold['expires_at']).total_seconds()) if oldest_hold else 0}",
                f"fairnest_email_backlog {pending}",
                f"fairnest_email_oldest_pending_seconds {max(0, (now - oldest['created_at']).total_seconds()) if oldest and oldest.get('created_at') else 0}",
                f"fairnest_invariant_violations {invariant.get('violations', 0)}",
                f"fairnest_invariant_last_check_timestamp_seconds {invariant['checked_at'].timestamp() if invariant.get('checked_at') else 0}",
                f"fairnest_backup_last_success_timestamp_seconds {backup['last_success_at'].timestamp() if backup.get('last_success_at') else 0}",
                f"fairnest_backup_failures_total {backup.get('failures', 0)}",
                f"fairnest_backup_last_snapshot_timestamp_seconds {backup['last_snapshot_at'].timestamp() if backup.get('last_snapshot_at') else 0}",
                "fairnest_operational_collection_success 1",
            ]
    except Exception:
        lines.append("fairnest_operational_collection_success 0")
    return "\n".join(lines) + "\n"


@asynccontextmanager
async def exporter(db, role, settings):
    if not settings.METRICS_PORT:
        yield
        return

    async def handle(reader, writer):
        try:
            async with asyncio.timeout(8):
                request = await reader.readuntil(b"\r\n\r\n")
                if request.split(b"\r\n", 1)[0] != b"GET /metrics HTTP/1.1":
                    status, body = "404 Not Found", b"Not found\n"
                else:
                    status, body = "200 OK", (await collect(db, role)).encode()
                writer.write(
                    f"HTTP/1.1 {status}\r\nContent-Type: text/plain; version=0.0.4\r\nContent-Length: {len(body)}\r\nConnection: close\r\n\r\n".encode()
                    + body
                )
                await writer.drain()
        except (
            TimeoutError,
            ConnectionError,
            asyncio.IncompleteReadError,
            asyncio.LimitOverrunError,
        ):
            pass
        finally:
            writer.close()
            try:
                await writer.wait_closed()
            except ConnectionError:
                pass

    server = await asyncio.start_server(
        handle, settings.METRICS_HOST, settings.METRICS_PORT, limit=4096
    )
    try:
        yield
    finally:
        server.close()
        await server.wait_closed()
