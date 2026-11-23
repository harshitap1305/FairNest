#!/usr/bin/env python3
"""Disposable HA acceptance drill through frontend Nginx, with real Prometheus alerts.

Native mode uses local executables. Docker mode archives committed HEAD into a fresh
checkout and creates its own project/volumes. Neither reads application settings.
"""

import argparse
import asyncio
import json
import os
import secrets
import shutil
import socket
import subprocess
import sys
import tarfile
import tempfile
import time
import uuid
from pathlib import Path

import httpx
from pymongo import AsyncMongoClient

BACKEND = Path(__file__).resolve().parents[1]
ROOT = BACKEND.parent
sys.path.insert(0, str(BACKEND))

from app.ops.backup import create_backup, restore_backup  # noqa: E402
from scripts.ops_scenario import probe  # noqa: E402


def port():
    with socket.socket() as listener:
        listener.bind(("127.0.0.1", 0))
        return listener.getsockname()[1]


async def wait(callback, timeout=30):
    start = time.monotonic()
    while time.monotonic() - start < timeout:
        try:
            value = await callback()
            if value:
                return time.monotonic() - start
        except Exception:
            pass
        await asyncio.sleep(0.2)
    raise TimeoutError(f"Operational recovery did not complete within {timeout}s")


class Native:
    def __init__(self, root, args):
        self.root, self.args = root, args
        self.children, self.commands, self.logs = {}, {}, []
        self.database = "fairnest_ha_drill_" + uuid.uuid4().hex
        self.api_ports = [port(), port()]
        self.metric_ports = [port() for _ in range(4)]
        self.metrics = [f"http://127.0.0.1:{p}/metrics" for p in self.metric_ports]
        self.entry_port, self.lb_port, self.prom_port = port(), port(), port()
        self.entry = f"http://127.0.0.1:{self.entry_port}"
        self.prom = f"http://127.0.0.1:{self.prom_port}"
        self.uri = ""
        self.client = None

    def launch(self, name, command, environment=None):
        log = (self.root / f"{name}.log").open("ab")
        self.logs.append(log)
        self.commands[name] = (command, environment)
        self.children[name] = subprocess.Popen(
            command, cwd=BACKEND, env=environment, stdout=log, stderr=subprocess.STDOUT
        )

    async def stop(self, name):
        child = self.children[name]
        child.terminate()
        try:
            await asyncio.to_thread(child.wait, timeout=12)
        except subprocess.TimeoutExpired:
            child.kill()
            await asyncio.to_thread(child.wait)

    async def start(self, name):
        command, env = self.commands[name]
        self.launch(name, command, env)

    async def setup(self):
        mongo_ports = [port() for _ in range(3)]
        for i, p in enumerate(mongo_ports):
            directory = self.root / f"mongo{i}"
            directory.mkdir()
            self.launch(
                f"mongo{i}",
                [
                    "mongod",
                    "--dbpath",
                    str(directory),
                    "--bind_ip",
                    "127.0.0.1",
                    "--port",
                    str(p),
                    "--replSet",
                    "opsrs",
                    "--wiredTigerCacheSizeGB",
                    "0.25",
                ],
            )
        direct = AsyncMongoClient(
            f"mongodb://127.0.0.1:{mongo_ports[0]}/?directConnection=true",
            serverSelectionTimeoutMS=500,
        )
        await wait(lambda: direct.admin.command("ping"))
        await direct.admin.command(
            {
                "replSetInitiate": {
                    "_id": "opsrs",
                    "members": [
                        {"_id": i, "host": f"127.0.0.1:{p}"} for i, p in enumerate(mongo_ports)
                    ],
                    "settings": {"electionTimeoutMillis": 2000},
                }
            }
        )
        await direct.close()
        self.uri = (
            "mongodb://" + ",".join(f"127.0.0.1:{p}" for p in mongo_ports) + "/?replicaSet=opsrs"
        )
        self.client = AsyncMongoClient(
            self.uri, w="majority", tz_aware=True, serverSelectionTimeoutMS=5000
        )
        await wait(lambda: self.client.admin.command("ping"))
        env = {
            key: value
            for key, value in os.environ.items()
            if key not in ("JWT_SECRET_FILE", "MONGO_URI_FILE", "SMTP_PASSWORD_FILE")
        }
        env.update(
            ENVIRONMENT="test",
            MONGO_URI=self.uri,
            MONGO_DB=self.database,
            JWT_SECRET=secrets.token_hex(32),
            SMTP_HOST="",
            METRICS_HOST="127.0.0.1",
        )
        os.environ.update(
            {key: env[key] for key in ("ENVIRONMENT", "MONGO_URI", "MONGO_DB", "JWT_SECRET")}
        )
        for index, name in enumerate(["api1", "api2", "worker", "email_worker"]):
            current = {**env, "METRICS_PORT": str(self.metric_ports[index])}
            command = (
                [
                    sys.executable,
                    "-m",
                    "uvicorn",
                    "app.main:app",
                    "--host",
                    "127.0.0.1",
                    "--port",
                    str(self.api_ports[index]),
                    "--no-proxy-headers",
                    "--no-access-log",
                ]
                if index < 2
                else [sys.executable, "-m", f"app.{name}"]
            )
            self.launch(name, command, current)
        lb = (
            (ROOT / "ops/ha-nginx.conf")
            .read_text()
            .replace("api1:8000", f"127.0.0.1:{self.api_ports[0]}")
            .replace("api2:8000", f"127.0.0.1:{self.api_ports[1]}")
            .replace("listen 8000;", f"listen 127.0.0.1:{self.lb_port};")
        )
        edge = (
            (ROOT / "frontend/nginx.conf")
            .read_text()
            .replace("listen 80;", f"listen 127.0.0.1:{self.entry_port};")
            .replace("backend:8000", f"127.0.0.1:{self.lb_port}")
            .replace(
                "/etc/nginx/snippets/fairnest-security-headers.conf",
                str(ROOT / "frontend/nginx-security-headers.conf"),
            )
            .replace("/usr/share/nginx/html", str(self.root / "html"))
        )
        (self.root / "html").mkdir()
        (self.root / "html/index.html").write_text(
            "<!doctype html><title>FairNest synthetic HA drill</title>"
        )
        config = self.root / "nginx.conf"
        config.write_text(
            f"daemon off; master_process off; pid {self.root}/nginx.pid; error_log stderr; events {{}} http {{ access_log off; client_body_temp_path {self.root}/body; proxy_temp_path {self.root}/proxy; fastcgi_temp_path {self.root}/fcgi; uwsgi_temp_path {self.root}/uwsgi; scgi_temp_path {self.root}/scgi; {edge} {lb} }}"
        )
        self.launch("nginx", [self.args.nginx, "-p", str(self.root), "-c", str(config)])
        prom = {
            "global": {"scrape_interval": "2s", "evaluation_interval": "2s"},
            "rule_files": [str(ROOT / "ops/monitoring/alerts.yml")],
            "scrape_configs": [
                {
                    "job_name": job,
                    "static_configs": [{"targets": [f"127.0.0.1:{p}" for p in ports]}],
                }
                for job, ports in [
                    ("fairnest-api", self.metric_ports[:2]),
                    ("fairnest-worker", self.metric_ports[2:3]),
                    ("fairnest-email-worker", self.metric_ports[3:]),
                ]
            ],
        }
        (self.root / "prometheus.json").write_text(json.dumps(prom))
        self.launch(
            "prometheus",
            [
                self.args.prometheus,
                f"--config.file={self.root}/prometheus.json",
                f"--storage.tsdb.path={self.root}/prom-data",
                f"--web.listen-address=127.0.0.1:{self.prom_port}",
            ],
        )
        await asyncio.to_thread(
            subprocess.run,
            [
                "openssl",
                "req",
                "-x509",
                "-newkey",
                "rsa:2048",
                "-nodes",
                "-days",
                "1",
                "-subj",
                "/CN=synthetic-backup",
                "-keyout",
                str(self.root / "backup.key"),
                "-out",
                str(self.root / "backup.crt"),
            ],
            check=True,
            capture_output=True,
        )

    async def probe(self, action):
        return await probe(action, self.client[self.database])

    async def backup_restore(self):
        backup = await create_backup(
            self.client[self.database], self.root / "backups", self.root / "backup.crt"
        )
        restored = "fairnest_restore_" + uuid.uuid4().hex
        result = await restore_backup(
            self.client,
            restored,
            self.root / "backups" / backup["archive"],
            self.root / "backup.crt",
            self.root / "backup.key",
            self.database,
        )
        return {"backup": backup, "restore": result}

    async def close(self):
        for child in self.children.values():
            if child.poll() is None:
                child.terminate()
        for child in self.children.values():
            try:
                await asyncio.to_thread(child.wait, timeout=15)
            except subprocess.TimeoutExpired:
                child.kill()
                await asyncio.to_thread(child.wait)
        if self.client is not None:
            await self.client.close()
        for log in self.logs:
            log.close()


class Docker:
    def __init__(self, root, args):
        self.root, self.args = root, args
        self.database = "fairnest_ha_drill_" + uuid.uuid4().hex
        self.project = "fairnest-drill-" + uuid.uuid4().hex[:10]
        self.checkout = root / "checkout"
        self.compose = []
        self.environment = {
            key: value
            for key, value in os.environ.items()
            if not key.startswith(("FAIRNEST_", "COMPOSE_"))
            and key not in ("MONGO_DB", "C_MIN", "C_MAX", "BACKUP_CERTIFICATE_FILE")
        }

    async def command(self, *arguments):
        process = await asyncio.create_subprocess_exec(
            *self.compose,
            *arguments,
            env=self.environment,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        output, error = await process.communicate()
        if process.returncode:
            (self.root / "docker-error.log").write_bytes(error)
            raise RuntimeError("Docker command failed; inspect the private drill logs")
        return output.decode().strip()

    async def setup(self):
        # Only committed source is used: no local .env, datasets, or secrets copied.
        self.checkout.mkdir()
        archive = self.root / "checkout.tar"
        with archive.open("wb") as stream:
            subprocess.run(["git", "archive", "HEAD"], cwd=ROOT, stdout=stream, check=True)
        with tarfile.open(archive) as tar:
            tar.extractall(self.checkout, filter="data")
        if not (self.checkout / "backend/scripts/ops_scenario.py").is_file():
            raise RuntimeError(
                "Commit operational files before running the fresh-checkout Docker drill"
            )
        envfile = self.root / "drill.env"
        key = secrets.token_hex(32)
        certificate = self.root / "backup.crt"
        subprocess.run(
            [
                "openssl",
                "req",
                "-x509",
                "-newkey",
                "rsa:2048",
                "-nodes",
                "-days",
                "1",
                "-subj",
                "/CN=synthetic-backup",
                "-keyout",
                str(self.root / "backup.key"),
                "-out",
                str(certificate),
            ],
            check=True,
            capture_output=True,
        )
        # Parent stays private; one-off container reads the mounted offline key.
        (self.root / "backup.key").chmod(0o644)
        envfile.write_text(
            f"ENVIRONMENT=test\nMONGO_DB={self.database}\nJWT_SECRET={key}\nFAIRNEST_ENV_FILE={envfile}\nFAIRNEST_API_PORT=0\nFAIRNEST_FRONTEND_PORT=0\nFAIRNEST_PROMETHEUS_PORT=0\nFAIRNEST_ALERTMANAGER_PORT=0\nBACKUP_CERTIFICATE_FILE={certificate}\n"
        )
        self.compose = [
            "docker",
            "compose",
            "--project-name",
            self.project,
            "--project-directory",
            str(self.checkout),
            "--env-file",
            str(envfile),
            "-f",
            str(self.checkout / "docker-compose.ha.yml"),
            "--profile",
            "monitoring",
            "--profile",
            "backup",
        ]
        await self.command("up", "--build", "-d", "--wait", "--wait-timeout", "180")
        entry = await self.command("port", "frontend", "80")
        prom = await self.command("port", "prometheus", "9090")
        self.entry, self.prom = "http://" + entry, "http://" + prom
        self.metrics = []  # Prometheus /targets verifies all private targets.

    async def stop(self, name):
        await self.command("stop", "--timeout", "5", name)

    async def start(self, name):
        await self.command("start", name)

    async def probe(self, action):
        return json.loads(
            await self.command("exec", "-T", "api2", "python", "scripts/ops_scenario.py", action)
        )

    async def backup_restore(self):
        output = await self.command("run", "--rm", "backup", "once")
        result = json.loads(output.splitlines()[-1])
        destination = "fairnest_restore_" + uuid.uuid4().hex
        restored = await self.command(
            "run",
            "--rm",
            "-v",
            f"{self.root}/backup.key:/run/offline.key:ro",
            "-e",
            "RESTORE_MONGO_URI=mongodb://mongo1:27017,mongo2:27017,mongo3:27017/?replicaSet=rs0",
            "backup",
            "restore",
            "--key",
            "/run/offline.key",
            "--archive",
            "/backups/" + result["archive"],
            "--database",
            destination,
        )
        return {"backup": result, "restore": json.loads(restored.splitlines()[-1])}

    async def close(self):
        if self.compose:
            await self.command("down", "--volumes", "--remove-orphans")


async def scenario(driver):
    result = {
        "source_commit": subprocess.check_output(
            ["git", "rev-parse", "HEAD"], cwd=ROOT, text=True
        ).strip(),
        "uncommitted_source": (
            bool(
                subprocess.check_output(
                    ["git", "status", "--porcelain"], cwd=ROOT, text=True
                ).strip()
            )
            if isinstance(driver, Native)
            else False
        ),
        "mode": type(driver).__name__.lower(),
        "docker_runtime_verified": isinstance(driver, Docker),
        "targets_seconds": {
            "api_recovery": 15,
            "election_recovery": 30,
            "worker_recovery": 30,
            "restore": 300,
            "snapshot_rpo": 1800,
        },
    }
    async with httpx.AsyncClient(timeout=15, trust_env=False) as http:

        async def ready():
            return (await http.get(driver.entry + "/api/v1/health/ready")).status_code == 200

        async def targets_healthy():
            data = (await http.get(driver.prom + "/api/v1/targets")).json()["data"]["activeTargets"]
            return len(data) == 4 and all(target["health"] == "up" for target in data)

        await wait(ready, 60)
        await wait(targets_healthy, 60)
        result["scraped_targets"] = 4
        seed = await driver.probe("seed")
        admin = {"Authorization": "Bearer " + seed["admin_token"]}
        allocation = await http.post(
            driver.entry + f"/api/v1/admin/cycles/{seed['cycle']}/allocate", headers=admin
        )
        assert allocation.status_code == 200, allocation.text
        state = await driver.probe("state")
        for hold in state["holds"]:
            response = await http.post(
                driver.entry + f"/api/v1/allotments/{hold['id']}/accept",
                headers={"Authorization": "Bearer " + seed["student_tokens"][hold["user"]]},
            )
            assert response.status_code == 200, response.text
        assert (await driver.probe("state"))["confirmed"] == 2
        browsing = {"Authorization": "Bearer " + next(iter(seed["student_tokens"].values()))}
        running, samples = True, []

        async def traffic():
            while running:
                started = time.monotonic()
                try:
                    response = await http.get(
                        driver.entry + f"/api/v1/cycles/{seed['cycle']}/rooms", headers=browsing
                    )
                    samples.append(
                        {"status": response.status_code, "seconds": time.monotonic() - started}
                    )
                except httpx.HTTPError:
                    samples.append({"status": 0, "seconds": time.monotonic() - started})
                await asyncio.sleep(0.05)

        load = asyncio.create_task(traffic())
        try:
            await driver.stop("api1")
            result["api_failover_seconds"] = await wait(ready, 15)

            async def target_down_alert():
                alerts = (await http.get(driver.prom + "/api/v1/alerts")).json()["data"]["alerts"]
                return any(
                    a["labels"]["alertname"] == "FairNestTargetDown" and a["state"] == "firing"
                    for a in alerts
                )

            await wait(target_down_alert, 65)
            result["api_down_alert_fired"] = True
            await driver.start("api1")
            await wait(targets_healthy, 60)
            old_primary = (await driver.probe("state"))["primary"]
            started = time.monotonic()
            await driver.probe("stepdown")

            async def changed():
                return (await driver.probe("state"))["primary"] != old_primary and await ready()

            await wait(changed, 30)
            result["election_recovery_seconds"] = time.monotonic() - started
            assert result["election_recovery_seconds"] <= 30
            assert (await driver.probe("state"))["confirmed"] == 2
            await driver.stop("worker")
            assert await ready()
            injected = await driver.probe("inject")
            assert injected["violations"] > 0
            expected = {
                "FairNestOverdueHolds",
                "FairNestInvariantViolation",
                "FairNestEmailBacklog",
            }

            async def injected_alerts():
                alerts = (await http.get(driver.prom + "/api/v1/alerts")).json()["data"]["alerts"]
                return expected <= {
                    a["labels"]["alertname"] for a in alerts if a["state"] == "firing"
                }

            await wait(injected_alerts, 95)
            result["injected_alerts_fired"] = sorted(expected)
            assert (await driver.probe("clear"))["violations"] == 0

            async def fresh_heartbeat(role, since):
                response = await http.get(
                    driver.prom + "/api/v1/query",
                    params={
                        "query": f'fairnest_worker_last_heartbeat_timestamp_seconds{{worker="{role}"}}'
                    },
                )
                rows = response.json()["data"]["result"]
                return bool(rows) and all(float(row["value"][1]) >= since for row in rows)

            restarted_at = time.time()
            await driver.start("worker")
            result["lifecycle_worker_recovery_seconds"] = await wait(
                lambda: fresh_heartbeat("worker", restarted_at), 30
            )
            await driver.stop("email_worker")
            assert await ready()
            restarted_at = time.time()
            await driver.start("email_worker")
            result["email_worker_recovery_seconds"] = await wait(
                lambda: fresh_heartbeat("email_worker", restarted_at), 30
            )
            result["confirmed_after_failures"] = (await driver.probe("state"))["confirmed"]
        finally:
            running = False
            await load
        result["traffic"] = {
            "requests": len(samples),
            "errors": sum(sample["status"] != 200 for sample in samples),
            "max_seconds": max(sample["seconds"] for sample in samples),
        }
        result.update(await driver.backup_restore())
        assert result["restore"]["duration_seconds"] < 300
        assert result["restore"]["allocation_records_verified"] >= 1
        result["passed"] = True
    return result


async def main(args):
    output = Path(args.out).resolve()
    output.mkdir(parents=True, exist_ok=True)
    result = {"passed": False, "mode": args.mode}
    with tempfile.TemporaryDirectory(prefix="fairnest-operations-") as temporary:
        driver = (Native if args.mode == "native" else Docker)(Path(temporary), args)
        try:
            await driver.setup()
            result = await scenario(driver)
        except Exception as exc:
            result["error_type"] = type(exc).__name__
            for path in Path(temporary).glob("*.log"):
                shutil.copyfile(path, output / path.name)
            raise
        finally:
            try:
                await driver.close()
            finally:
                (output / "results.json").write_text(
                    json.dumps(result, indent=2, sort_keys=True) + "\n"
                )
    print(json.dumps(result, indent=2, sort_keys=True))


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--mode", choices=["native", "docker"], default="docker")
    parser.add_argument("--nginx", default=shutil.which("nginx"))
    parser.add_argument("--prometheus", default=shutil.which("prometheus"))
    parser.add_argument("--out", default="evaluation/operations-latest")
    args = parser.parse_args()
    if args.mode == "native" and not (args.nginx and args.prometheus):
        parser.error("Native mode requires --nginx and --prometheus executable paths")
    asyncio.run(main(args))
