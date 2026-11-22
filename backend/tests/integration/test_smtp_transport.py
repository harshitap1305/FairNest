"""Real local TLS SMTP transports and single-use account links; no external mail."""

import asyncio
import base64
import re
import ssl
from contextlib import asynccontextmanager
from email import policy
from email.message import EmailMessage
from email.parser import BytesParser
from urllib.parse import parse_qs, urlsplit

import pytest

from app.core.config import get_settings
from app.services.email_service import dispatch_outbox, send_message
from app.services.user_service import reissue_activation
from tests.conftest import seed_user


@asynccontextmanager
async def local_smtp(context, implicit):
    messages, authentications, tasks = [], [], set()

    async def handle(reader, writer):
        task = asyncio.current_task()
        tasks.add(task)

        async def reply(value):
            writer.write(value.encode() + b"\r\n")
            await writer.drain()

        try:
            await reply("220 localhost synthetic SMTP")
            while line := await reader.readline():
                command = line.decode().strip()
                verb = command.split(" ", 1)[0].upper()
                if verb in ("EHLO", "HELO"):
                    if writer.get_extra_info("ssl_object"):
                        await reply("250-localhost\r\n250 AUTH PLAIN")
                    else:
                        await reply("250-localhost\r\n250 STARTTLS")
                elif verb == "STARTTLS":
                    await reply("220 Start TLS")
                    await writer.start_tls(context)
                elif verb == "AUTH":
                    assert writer.get_extra_info("ssl_object") is not None
                    authentications.append(base64.b64decode(command.split(" ", 2)[2]))
                    await reply("235 Authenticated")
                elif verb in ("MAIL", "RCPT", "RSET", "NOOP"):
                    await reply("250 OK")
                elif verb == "DATA":
                    await reply("354 Send message")
                    body = []
                    while (line := await reader.readline()) not in (b".\r\n", b""):
                        body.append(line[1:] if line.startswith(b"..") else line)
                    messages.append(BytesParser(policy=policy.default).parsebytes(b"".join(body)))
                    await reply("250 Queued")
                elif verb == "QUIT":
                    await reply("221 Bye")
                    break
                else:
                    await reply("500 Unsupported")
        except (ConnectionError, ssl.SSLError):
            pass
        finally:
            writer.close()
            try:
                async with asyncio.timeout(1):
                    await writer.wait_closed()
            except (ConnectionError, ssl.SSLError, TimeoutError):
                writer.transport.abort()
            tasks.discard(task)

    server = await asyncio.start_server(handle, "127.0.0.1", 0, ssl=context if implicit else None)
    try:
        yield server.sockets[0].getsockname()[1], messages, authentications
    finally:
        server.close()
        await server.wait_closed()
        for task in tuple(tasks):
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)


def configure(monkeypatch, certificate, port, implicit):
    settings = get_settings()
    for key, value in dict(
        SMTP_HOST="127.0.0.1",
        SMTP_PORT=port,
        SMTP_STARTTLS=not implicit,
        SMTP_USE_TLS=implicit,
        SMTP_TLS_CA_FILE=str(certificate),
        SMTP_USER="synthetic-sender",
        SMTP_PASSWORD="synthetic-password",
        SMTP_FROM="fairnest@university.edu",
        APP_URL="https://fairnest.university.edu",
    ).items():
        monkeypatch.setattr(settings, key, value)
    return settings


def delivered_token(message, path):
    assert message["To"] == "smtp-student@university.edu"
    url = re.search(r"https://\S+", message.get_content()).group()
    parsed = urlsplit(url)
    assert parsed.hostname == "fairnest.university.edu" and parsed.path == path
    return parse_qs(parsed.query)["token"][0]


@pytest.mark.parametrize("implicit", [False, True], ids=["starttls", "implicit-tls"])
async def test_encrypted_activation_and_reset_email_links(
    live_env, tls_test_certificate, monkeypatch, implicit
):
    client, db, _ = live_env
    certificate, context = tls_test_certificate
    async with local_smtp(context, implicit) as (port, messages, authentications):
        configure(monkeypatch, certificate, port, implicit)
        user = await seed_user(db, email="smtp-student@university.edu")
        await db.users.update_one({"_id": user["_id"]}, {"$set": {"status": "INVITED"}})
        await reissue_activation(db, str(user["_id"]))
        assert await dispatch_outbox(db) == 1
        token = delivered_token(messages[0], "/activate")
        body = {"token": token, "password": "ActivatedPassword123!"}
        assert (await client.post("/api/v1/auth/activate", json=body)).status_code == 200
        assert (await client.post("/api/v1/auth/activate", json=body)).status_code != 200
        assert (
            await client.post("/api/v1/auth/forgot", json={"email": user["email"]})
        ).status_code == 200
        assert await dispatch_outbox(db) == 1
        token = delivered_token(messages[1], "/reset")
        body = {"token": token, "password": "ResetPassword123!"}
        assert (await client.post("/api/v1/auth/reset", json=body)).status_code == 200
        assert (await client.post("/api/v1/auth/reset", json=body)).status_code != 200
        assert (
            await client.post(
                "/api/v1/auth/login",
                json={"identifier": user["email"], "password": body["password"]},
            )
        ).status_code == 200
        assert authentications == [b"\x00synthetic-sender\x00synthetic-password"] * 2
        rows = await db.outbox.find({}).to_list()
        assert len(rows) == 2 and all(
            row["status"] == "SENT" and row["payload"] == {} for row in rows
        )


async def test_untrusted_tls_test_certificate_is_rejected(tls_test_certificate, monkeypatch):
    certificate, context = tls_test_certificate
    async with local_smtp(context, False) as (port, messages, authentications):
        settings = configure(monkeypatch, certificate, port, False)
        monkeypatch.setattr(settings, "SMTP_TLS_CA_FILE", "")
        message = EmailMessage()
        message["From"], message["To"] = settings.SMTP_FROM, "recipient@university.edu"
        message.set_content("Synthetic certificate verification test")
        with pytest.raises(Exception, match="(?i)certificate.verify.failed"):
            await send_message(message)
        assert not messages and not authentications
