"""Optional native MongoDB verification with authentication, verified TLS, and scoped roles."""

import asyncio
import base64
import secrets
import shutil
import socket
import subprocess

import pytest
from pymongo import AsyncMongoClient
from pymongo.errors import OperationFailure, ServerSelectionTimeoutError

from app.core.config import Settings
from app.db.indexes import create_indexes
from app.db.validators import create_validators
from scripts.check_production import verify
from tests.unit.test_production_security import production_values


@pytest.mark.skipif(
    not shutil.which("mongod"),
    reason="Optional native authenticated TLS MongoDB check requires mongod",
)
async def test_authenticated_tls_mongo_and_application_scoped_permissions(
    tmp_path, tls_test_certificate
):
    certificate, _ = tls_test_certificate
    pem = tmp_path / "mongo.pem"
    pem.write_bytes((tmp_path / "smtp.key").read_bytes() + certificate.read_bytes())
    pem.chmod(0o600)
    key = tmp_path / "replica.key"
    key.write_bytes(base64.b64encode(secrets.token_bytes(384)))
    key.chmod(0o600)
    data = tmp_path / "data"
    data.mkdir()
    with socket.socket() as listener:
        listener.bind(("127.0.0.1", 0))
        port = listener.getsockname()[1]
    logfile = (tmp_path / "mongo.log").open("wb")
    process = subprocess.Popen(
        [
            "mongod",
            "--dbpath",
            str(data),
            "--bind_ip",
            "127.0.0.1",
            "--port",
            str(port),
            "--replSet",
            "secure_rs",
            "--keyFile",
            str(key),
            "--tlsMode",
            "requireTLS",
            "--tlsCertificateKeyFile",
            str(pem),
            "--tlsCAFile",
            str(certificate),
            "--tlsAllowConnectionsWithoutCertificates",
            "--wiredTigerCacheSizeGB",
            "0.25",
        ],
        stdout=logfile,
        stderr=subprocess.STDOUT,
    )
    uri = f"mongodb://127.0.0.1:{port}/?directConnection=true&tls=true"
    options = dict(tlsCAFile=str(certificate), serverSelectionTimeoutMS=500)
    bootstrap = AsyncMongoClient(uri, **options)
    root = app = wrong = untrusted = None
    try:
        for _ in range(100):
            try:
                await bootstrap.admin.command("ping")
                break
            except ServerSelectionTimeoutError:
                assert process.poll() is None, "Native TLS MongoDB failed to start"
                await asyncio.sleep(0.05)
        else:
            pytest.fail("Native TLS MongoDB did not become ready")
        await bootstrap.admin.command(
            {
                "replSetInitiate": {
                    "_id": "secure_rs",
                    "members": [{"_id": 0, "host": f"127.0.0.1:{port}"}],
                }
            }
        )
        for _ in range(100):
            if (await bootstrap.admin.command("hello")).get("isWritablePrimary"):
                break
            await asyncio.sleep(0.1)
        await bootstrap.admin.command(
            {"createUser": "bootstrap-root", "pwd": "LocalRootPassword123!", "roles": ["root"]}
        )
        root = AsyncMongoClient(
            uri,
            username="bootstrap-root",
            password="LocalRootPassword123!",
            authSource="admin",
            **options,
        )
        db_name = "fairnest_secure_test"
        await root[db_name].command(
            {
                "createUser": "fairnest_app",
                "pwd": "LocalAppPassword123!",
                "roles": ["readWrite", "dbAdmin"],
            }
        )
        app_uri = f"mongodb://fairnest_app:LocalAppPassword123!@127.0.0.1:{port}/{db_name}?authSource={db_name}&replicaSet=secure_rs&tls=true"
        app = AsyncMongoClient(app_uri, **options)
        await create_indexes(app[db_name])
        await create_validators(app[db_name])
        await app[db_name].rate_limits.insert_one({"_id": "synthetic"})
        with pytest.raises(OperationFailure) as denied:
            await app.admin.command({"usersInfo": 1})
        assert denied.value.code == 13
        values = production_values()
        values.update(MONGO_URI=app_uri, MONGO_DB=db_name, MONGO_TLS_CA_FILE=str(certificate))
        await verify(Settings(_env_file=None, **values), check_db=True)
        wrong = AsyncMongoClient(
            app_uri.replace("LocalAppPassword123!", "WrongPassword123!"), **options
        )
        with pytest.raises(OperationFailure):
            await wrong[db_name].command("ping")
        untrusted = AsyncMongoClient(app_uri, serverSelectionTimeoutMS=500)
        with pytest.raises(ServerSelectionTimeoutError):
            await untrusted[db_name].command("ping")
    finally:
        for client in (bootstrap, root, app, wrong, untrusted):
            if client is not None:
                await client.close()
        process.terminate()
        await asyncio.to_thread(process.wait, timeout=15)
        logfile.close()
