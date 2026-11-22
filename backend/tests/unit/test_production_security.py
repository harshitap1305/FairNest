"""Production guardrails, secret hygiene, and forwarding trust boundaries."""

import ipaddress
from pathlib import Path

import pytest
from httpx import ASGITransport, AsyncClient
from pydantic import ValidationError
from starlette.requests import Request
from starlette.responses import JSONResponse, Response

from app.api.routes.auth import _check_origin_csrf, _set_refresh_cookie
from app.core.config import Settings, get_settings
from app.core.errors import ForbiddenError
from app.core.proxy import HTTPSRequiredMiddleware, TrustedProxyMiddleware


def production_values():
    return {
        "ENVIRONMENT": "production",
        "JWT_SECRET": "e70a1254c9908df3b6215074ac12ee36fd2910ab42c980170febac3852ae9110",
        "MONGO_URI": "mongodb://fairnest_app:PrivateMongoPassword123@db.university.edu:27017/hostel_allotment?tls=true&authSource=hostel_allotment&replicaSet=rs0",
        "APP_URL": "https://fairnest.university.edu",
        "CORS_ORIGINS": "https://fairnest.university.edu",
        "COOKIE_SECURE": True,
        "TRUSTED_PROXY_CIDRS": "172.30.0.4/32",
        "SMTP_HOST": "smtp.university.edu",
        "SMTP_FROM": "fairnest@university.edu",
        "SMTP_USER": "sender",
        "SMTP_PASSWORD": "PrivateSMTPPassword123",
    }


def test_valid_starttls_and_implicit_tls_production_settings():
    values = production_values()
    assert Settings(_env_file=None, **values).SMTP_STARTTLS
    values.update(SMTP_STARTTLS=False, SMTP_USE_TLS=True, SMTP_PORT=465)
    assert Settings(_env_file=None, **values).SMTP_USE_TLS


@pytest.mark.parametrize(
    "overrides",
    [
        {"JWT_SECRET": "change-me-to-a-long-random-string-at-least-32-chars"},
        {"JWT_SECRET": "short"},
        {"JWT_SECRET": "a" * 64},
        {"COOKIE_SECURE": False},
        {"APP_HOST": "different.university.edu"},
        {"APP_HOST": "bad;host"},
        {"APP_URL": "http://fairnest.university.edu"},
        {"APP_URL": "https://localhost"},
        {"CORS_ORIGINS": "*"},
        {"CORS_ORIGINS": "https://other.university.edu"},
        {"CORS_ORIGINS": "https://fairnest.university.edu/path"},
        {"TRUSTED_PROXY_CIDRS": "0.0.0.0/0"},
        {"TRUSTED_PROXY_CIDRS": ""},
        {"RATE_LIMIT_BACKEND": "memory"},
        {"MONGO_URI": "mongodb://db.university.edu/?tls=true"},
        {
            "MONGO_URI": "mongodb://fairnest_app:PrivateMongoPassword123@db.university.edu/?tls=false"
        },
        {
            "MONGO_URI": "mongodb://fairnest_app:PrivateMongoPassword123@db.university.edu/?tls=true&tlsAllowInvalidCertificates=true"
        },
        {"MONGO_URI": "mongodb://root:PrivateMongoPassword123@db.university.edu/?tls=true"},
        {"SMTP_HOST": "smtp.example.edu"},
        {"SMTP_PASSWORD": "REPLACE_ME"},
        {"SMTP_USER": "sender", "SMTP_PASSWORD": ""},
        {"SMTP_STARTTLS": False},
        {"SMTP_USE_TLS": True},
        {"SMTP_FROM": "fairnest@localhost"},
    ],
)
def test_production_rejects_incomplete_or_unsafe_settings(overrides):
    with pytest.raises(ValidationError):
        Settings(_env_file=None, **{**production_values(), **overrides})


def test_secret_files_are_loaded_and_configuration_errors_hide_values(tmp_path):
    values = production_values()
    for field in ("JWT_SECRET", "MONGO_URI", "SMTP_PASSWORD"):
        secret = values.pop(field)
        path = tmp_path / field.lower()
        path.write_text(secret + "\n")
        values[field + "_FILE"] = str(path)
        values[field] = ""
    settings = Settings(_env_file=None, **values)
    assert settings.JWT_SECRET == production_values()["JWT_SECRET"]
    assert "PrivateMongoPassword123" not in repr(settings)
    assert "PrivateSMTPPassword123" not in repr(settings)
    with pytest.raises(ValidationError) as raised:
        Settings(_env_file=None, **{**values, "COOKIE_SECURE": False})
    assert settings.JWT_SECRET not in str(raised.value)
    assert "PrivateSMTPPassword123" not in str(raised.value)
    with pytest.raises(ValidationError, match="not both"):
        Settings(_env_file=None, **{**values, "JWT_SECRET": "cannot-use-both"})


def test_production_placeholder_example_is_not_silently_accepted():
    root = Path(__file__).resolve().parents[3]
    with pytest.raises(ValidationError):
        Settings(_env_file=root / ".env.production.example")


async def identity(scope, receive, send):
    response = JSONResponse(
        {
            "ip": scope["client"][0],
            "scheme": scope["scheme"],
            "forwarded": [
                key.decode() for key, _ in scope["headers"] if key.startswith(b"x-forwarded-")
            ],
        }
    )
    await response(scope, receive, send)


@pytest.mark.parametrize(
    "peer,forwarded,expected",
    [
        ("198.51.100.10", "203.0.113.2", "198.51.100.10"),
        ("172.30.0.4", "203.0.113.2", "203.0.113.2"),
        ("172.30.0.4", "198.51.100.44, 203.0.113.2", "203.0.113.2"),
        ("172.30.0.4", "203.0.113.2, 172.30.0.3", "203.0.113.2"),
        ("172.30.0.4", "not-an-ip", "172.30.0.4"),
    ],
)
async def test_forwarded_ip_uses_only_trusted_peer_and_rightmost_untrusted_hop(
    peer, forwarded, expected
):
    app = TrustedProxyMiddleware(identity, (ipaddress.ip_network("172.30.0.0/24"),))
    async with AsyncClient(
        transport=ASGITransport(app=app, client=(peer, 123)), base_url="http://test"
    ) as client:
        response = await client.get(
            "/", headers={"X-Forwarded-For": forwarded, "X-Forwarded-Proto": "https"}
        )
    assert response.json()["ip"] == expected and response.json()["forwarded"] == []
    expected_scheme = "https" if peer == "172.30.0.4" and forwarded != "not-an-ip" else "http"
    assert response.json()["scheme"] == expected_scheme


async def test_duplicate_forwarding_headers_are_not_trusted():
    app = TrustedProxyMiddleware(identity, (ipaddress.ip_network("172.30.0.4/32"),))
    async with AsyncClient(
        transport=ASGITransport(app=app, client=("172.30.0.4", 123)), base_url="http://test"
    ) as client:
        response = await client.get(
            "/",
            headers=[
                ("X-Forwarded-For", "203.0.113.1"),
                ("X-Forwarded-For", "203.0.113.2"),
                ("X-Forwarded-Proto", "https"),
            ],
        )
    assert response.json()["ip"] == "172.30.0.4" and response.json()["scheme"] == "http"


async def test_https_guard_runs_after_proxy_validation_and_allows_local_health_only():
    app = TrustedProxyMiddleware(
        HTTPSRequiredMiddleware(identity, production=True), (ipaddress.ip_network("172.30.0.4/32"),)
    )
    async with AsyncClient(
        transport=ASGITransport(app=app, client=("198.51.100.10", 123)), base_url="http://test"
    ) as client:
        assert (
            await client.get(
                "/", headers={"X-Forwarded-For": "203.0.113.1", "X-Forwarded-Proto": "https"}
            )
        ).status_code == 400
        assert (await client.get("/api/v1/health/live")).status_code == 400
    async with AsyncClient(
        transport=ASGITransport(app=app, client=("172.30.0.4", 123)), base_url="http://test"
    ) as client:
        assert (
            await client.get(
                "/", headers={"X-Forwarded-For": "203.0.113.1", "X-Forwarded-Proto": "https"}
            )
        ).status_code == 200
    async with AsyncClient(
        transport=ASGITransport(app=app, client=("127.0.0.1", 123)), base_url="http://test"
    ) as client:
        assert (await client.get("/api/v1/health/ready")).status_code == 200


def test_secure_cookie_and_production_origin_requirement(monkeypatch):
    settings = get_settings()
    monkeypatch.setattr(settings, "COOKIE_SECURE", True)
    monkeypatch.setattr(settings, "ENVIRONMENT", "production")
    response = Response()
    _set_refresh_cookie(response, "synthetic-refresh-token")
    cookie = response.headers["set-cookie"]
    assert "Secure" in cookie and "HttpOnly" in cookie and "SameSite=strict" in cookie
    with pytest.raises(ForbiddenError, match="Origin required"):
        _check_origin_csrf(Request({"type": "http", "headers": []}))


def test_secret_templates_are_private_readable_by_container_and_never_overwritten(tmp_path):
    from scripts.create_production_secrets import create_templates

    directory = tmp_path / "secrets"
    names = create_templates(directory)
    assert directory.stat().st_mode & 0o777 == 0o700
    before = {name: (directory / name).read_bytes() for name in names}
    assert len(before["jwt_secret"].strip()) >= 48
    assert all((directory / name).stat().st_mode & 0o777 == 0o644 for name in names)
    with pytest.raises(FileExistsError):
        create_templates(directory)
    assert before == {name: (directory / name).read_bytes() for name in names}
    directory.chmod(0o755)
    with pytest.raises(ValueError, match="private"):
        create_templates(directory)
