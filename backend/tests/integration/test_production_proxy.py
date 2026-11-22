"""Optional native TLS edge and internal load balancer smoke test."""

import asyncio
import json
import os
import shutil
import socket
import ssl
import subprocess
from pathlib import Path

import httpx
import pytest


def available_port():
    with socket.socket() as listener:
        listener.bind(("127.0.0.1", 0))
        return listener.getsockname()[1]


async def test_https_edge_headers_redirect_and_forwarding_chain(tmp_path, tls_test_certificate):
    binary = os.environ.get("FAIRNEST_NGINX_BINARY") or shutil.which("nginx")
    if not binary:
        pytest.skip("Optional native HTTPS check requires nginx or FAIRNEST_NGINX_BINARY")
    certificate, _ = tls_test_certificate
    root = Path(__file__).resolve().parents[3]
    assets = tmp_path / "html"
    assets.mkdir()
    (assets / "index.html").write_text("<!doctype html><title>FairNest</title>")
    (assets / "app.js").write_text("console.log('synthetic');")
    http_port, https_port, lb_port = available_port(), available_port(), available_port()

    async def api(reader, writer):
        request = await reader.readuntil(b"\r\n\r\n")
        headers = dict(
            line.decode().split(": ", 1) for line in request.split(b"\r\n")[1:] if b":" in line
        )
        body = json.dumps({key.lower(): value for key, value in headers.items()}).encode()
        writer.write(
            b"HTTP/1.1 200 OK\r\nContent-Type: application/json\r\nContent-Length: "
            + str(len(body)).encode()
            + b"\r\nConnection: close\r\n\r\n"
            + body
        )
        await writer.drain()
        writer.close()
        await writer.wait_closed()

    server = await asyncio.start_server(api, "127.0.0.1", 0)
    api_port = server.sockets[0].getsockname()[1]
    edge = (root / "frontend/nginx.production.conf.template").read_text()
    edge = (
        edge.replace("${APP_HOST}", "fairnest.university.edu")
        .replace("listen 80;", f"listen 127.0.0.1:{http_port};")
        .replace("listen 443 ssl;", f"listen 127.0.0.1:{https_port} ssl;")
    )
    edge = edge.replace("/run/secrets/tls_certificate", str(certificate)).replace(
        "/run/secrets/tls_private_key", str(tmp_path / "smtp.key")
    )
    edge = edge.replace(
        "/etc/nginx/snippets/fairnest-security-headers.conf",
        str(root / "frontend/nginx-security-headers.conf"),
    )
    edge = (
        edge.replace("/usr/share/nginx/html", str(assets))
        .replace("backend:8000", f"127.0.0.1:{lb_port}")
        .replace("/dev/stdout", str(tmp_path / "edge.log"))
    )
    lb = (
        (root / "ops/production-nginx.conf")
        .read_text()
        .replace("api1:8000", f"127.0.0.1:{api_port}")
        .replace("api2:8000", f"127.0.0.1:{api_port}")
        .replace("listen 8000;", f"listen 127.0.0.1:{lb_port};")
        .replace("allow 172.30.0.3;", "allow 127.0.0.1;")
        .replace("/dev/stdout", str(tmp_path / "lb.log"))
    )
    config = tmp_path / "nginx.conf"
    config.write_text(
        f"daemon off; master_process off; pid {tmp_path}/nginx.pid; error_log stderr; events {{}} http {{ client_body_temp_path {tmp_path}/body; proxy_temp_path {tmp_path}/proxy; fastcgi_temp_path {tmp_path}/fastcgi; uwsgi_temp_path {tmp_path}/uwsgi; scgi_temp_path {tmp_path}/scgi; {edge} {lb} }}"
    )
    process = subprocess.Popen(
        [binary, "-p", str(tmp_path), "-c", str(config)],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.PIPE,
    )
    try:
        context = ssl.create_default_context(cafile=str(certificate))
        async with httpx.AsyncClient(verify=context, trust_env=False) as client:
            for _ in range(100):
                try:
                    response = await client.get(
                        f"http://127.0.0.1:{http_port}/activate?token=synthetic-sensitive-token"
                    )
                    break
                except httpx.ConnectError:
                    assert process.poll() is None, (
                        process.stderr.read().decode() if process.poll() is not None else ""
                    )
                    await asyncio.sleep(0.03)
            else:
                pytest.fail("Native Nginx did not become ready")
            assert response.status_code == 308
            assert (
                response.headers["location"]
                == "https://fairnest.university.edu/activate?token=synthetic-sensitive-token"
            )
            for path in (
                "/",
                "/app.js",
                "/activate?token=synthetic-sensitive-token",
                "/api/v1/health/live?token=synthetic-sensitive-token",
            ):
                response = await client.get(
                    f"https://127.0.0.1:{https_port}{path}",
                    headers={
                        "Host": "fairnest.university.edu",
                        "X-Forwarded-For": "203.0.113.99",
                        "X-Forwarded-Proto": "http",
                        "Forwarded": "for=203.0.113.99",
                    },
                )
                assert response.status_code == 200, response.text
                assert response.headers["x-frame-options"] == "DENY"
                assert response.headers["x-content-type-options"] == "nosniff"
                assert response.headers["strict-transport-security"] == "max-age=31536000"
                assert "frame-ancestors 'none'" in response.headers["content-security-policy"]
            headers = response.json()
            assert (
                headers["x-forwarded-for"] == "127.0.0.1"
                and headers["x-forwarded-proto"] == "https"
            )
            assert "forwarded" not in headers and "x-forwarded-host" not in headers
            assert (
                await client.get(
                    f"https://127.0.0.1:{https_port}/", headers={"Host": "attacker.invalid"}
                )
            ).status_code == 421
    finally:
        process.terminate()
        await asyncio.to_thread(process.wait, timeout=10)
        process.stderr.close()
        server.close()
        await server.wait_closed()
    assert "synthetic-sensitive-token" not in (tmp_path / "edge.log").read_text()
    assert "synthetic-sensitive-token" not in (tmp_path / "lb.log").read_text()
