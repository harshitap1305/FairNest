"""Application configuration via environment variables."""

from __future__ import annotations

import re
from functools import lru_cache
from ipaddress import ip_network
from pathlib import Path
from typing import Literal
from urllib.parse import parse_qs, unquote, urlsplit

from pydantic import EmailStr, Field, TypeAdapter, model_validator
from pydantic_settings import BaseSettings

_BACKEND_DIR = Path(__file__).resolve().parents[2]
_ROOT_ENV = _BACKEND_DIR.parent / ".env"


class Settings(BaseSettings):
    ENVIRONMENT: Literal["development", "test", "production"] = "development"
    # MongoDB
    MONGO_URI: str = Field("mongodb://localhost:27017/?replicaSet=rs0", repr=False)
    MONGO_URI_FILE: str = ""
    MONGO_TLS_CA_FILE: str = ""
    MONGO_DB: str = "fairnest"
    PERFORMANCE_DIAGNOSTICS: bool = False
    MONGO_MAX_POOL_SIZE: int = Field(100, ge=1, le=1000)
    MONGO_MIN_POOL_SIZE: int = Field(0, ge=0, le=1000)
    MONGO_MAX_CONNECTING: int = Field(2, ge=1, le=100)
    MONGO_WAIT_QUEUE_TIMEOUT_MS: int = Field(5000, ge=1, le=120000)

    # JWT
    JWT_SECRET: str = Field("CHANGE_ME_IN_PRODUCTION_USE_A_LONG_RANDOM_STRING", repr=False)
    JWT_SECRET_FILE: str = ""
    JWT_ACCESS_MINUTES: int = 15
    REFRESH_DAYS: int = 7

    # Cookies / CORS
    COOKIE_SECURE: bool = False
    CORS_ORIGINS: str = "http://localhost:5173"
    TRUSTED_PROXY_CIDRS: str = ""
    RATE_LIMIT_BACKEND: Literal["mongo", "memory"] = "mongo"

    # Freeze window
    FREEZE_HOURS_DEFAULT: int = 48

    # Logging
    LOG_LEVEL: str = "INFO"
    METRICS_HOST: str = "127.0.0.1"
    METRICS_PORT: int = Field(0, ge=0, le=65535)

    # Bootstrap
    BOOTSTRAP_SUPER_ADMIN_EMAIL: str = ""
    ALLOWED_EMAIL_DOMAINS: str = ""  # comma-separated; empty = allow all

    # Email links and outbox transport
    APP_HOST: str = ""
    APP_URL: str = "http://localhost:5173"
    SMTP_HOST: str = ""
    SMTP_PORT: int = Field(587, ge=1, le=65535)
    SMTP_USER: str = ""
    SMTP_PASSWORD: str = Field("", repr=False)
    SMTP_PASSWORD_FILE: str = ""
    SMTP_FROM: str = "fairnest@localhost"
    SMTP_STARTTLS: bool = True
    SMTP_USE_TLS: bool = False
    SMTP_TLS_CA_FILE: str = ""
    EMAIL_CONCURRENCY: int = Field(4, ge=1, le=32)
    EMAIL_BATCH_SIZE: int = Field(100, ge=1, le=1000)
    EMAIL_SEND_TIMEOUT_SECONDS: float = Field(30, ge=0.1, le=300)
    EMAIL_POLL_SECONDS: float = Field(5, ge=0.1, le=300)
    WORKER_JOB_TIMEOUT_SECONDS: float = Field(60, ge=0.1, le=600)

    # Credits
    C_INIT: int = 3
    C_MIN: int = 0
    C_MAX: int = 10

    # Scheduling
    MIN_WINDOW_MINUTES: int = 60

    # Reminders: notify members who have not accepted when a hold has this many hours left
    HOLD_REMINDER_HOURS: int = 6

    model_config = {
        "env_file": (str(_ROOT_ENV), ".env"),
        "env_file_encoding": "utf-8",
        "extra": "ignore",
        "hide_input_in_errors": True,
    }

    @model_validator(mode="before")
    @classmethod
    def load_secret_files(cls, values):
        values = dict(values)
        for name in ("JWT_SECRET", "MONGO_URI", "SMTP_PASSWORD"):
            filename = values.get(f"{name}_FILE")
            if filename:
                if values.get(name):
                    raise ValueError(f"Configure {name} or {name}_FILE, not both")
                try:
                    values[name] = Path(filename).read_text(encoding="utf-8").strip()
                except (OSError, ValueError):
                    raise ValueError(f"Cannot read {name}_FILE") from None
        return values

    @model_validator(mode="after")
    def validate_security(self):
        if self.MONGO_MIN_POOL_SIZE > self.MONGO_MAX_POOL_SIZE:
            raise ValueError("MONGO_MIN_POOL_SIZE must not exceed MONGO_MAX_POOL_SIZE")
        if self.SMTP_USE_TLS and self.SMTP_STARTTLS:
            raise ValueError("SMTP_USE_TLS and SMTP_STARTTLS cannot both be enabled")
        try:
            networks = self.trusted_proxy_networks
        except ValueError:
            raise ValueError("TRUSTED_PROXY_CIDRS must contain valid IP networks") from None
        if self.ENVIRONMENT != "production":
            return self
        if (
            len(self.JWT_SECRET) < 32
            or self.is_placeholder(self.JWT_SECRET)
            or len(set(self.JWT_SECRET)) < 10
        ):
            raise ValueError(
                "Production JWT_SECRET must be a generated random secret of at least 32 characters"
            )
        if not self.COOKIE_SECURE:
            raise ValueError("Production requires COOKIE_SECURE=true")
        origin = self.https_origin(self.APP_URL)
        if self.APP_HOST and (
            not re.fullmatch(r"[a-zA-Z0-9](?:[a-zA-Z0-9.-]*[a-zA-Z0-9])?", self.APP_HOST)
            or self.APP_HOST.lower() != origin[0]
        ):
            raise ValueError("APP_HOST must match the APP_URL hostname")
        origins = self.cors_origins_list
        if not origins or origin not in [self.https_origin(item) for item in origins]:
            raise ValueError("Production CORS_ORIGINS must explicitly include APP_URL")
        if self.RATE_LIMIT_BACKEND != "mongo":
            raise ValueError("Production requires shared MongoDB rate limiting")
        if not networks or any(network.prefixlen == 0 for network in networks):
            raise ValueError(
                "Production requires explicit trusted proxy networks, not all addresses"
            )
        try:
            uri = urlsplit(self.MONGO_URI)
            options = {key.lower(): value[-1].lower() for key, value in parse_qs(uri.query).items()}
            authenticated = bool(uri.username and uri.password)
            secure = (
                options.get(
                    "tls", options.get("ssl", "true" if uri.scheme == "mongodb+srv" else "false")
                )
                == "true"
            )
            unsafe = any(
                options.get(key) in ("true", "1")
                for key in (
                    "tlsinsecure",
                    "tlsallowinvalidcertificates",
                    "tlsallowinvalidhostnames",
                )
            )
            valid = (
                uri.scheme in ("mongodb", "mongodb+srv") and authenticated and secure and not unsafe
            )
            valid = valid and not self.is_placeholder(unquote(uri.password or ""))
            valid = valid and unquote(uri.username or "").lower() not in (
                "root",
                "admin",
                "bootstrap-root",
            )
        except ValueError:
            valid = False
        if not valid:
            raise ValueError(
                "Production MONGO_URI requires application credentials and verified TLS; root credentials are not allowed"
            )
        if not self.SMTP_HOST or self.is_placeholder(self.SMTP_HOST):
            raise ValueError("Production requires SMTP_HOST")
        if not (self.SMTP_STARTTLS or self.SMTP_USE_TLS):
            raise ValueError("Production requires SMTP_STARTTLS or SMTP_USE_TLS")
        if self.SMTP_PASSWORD and self.is_placeholder(self.SMTP_PASSWORD):
            raise ValueError("Production SMTP_PASSWORD must not be a placeholder")
        if bool(self.SMTP_USER) != bool(self.SMTP_PASSWORD):
            raise ValueError(
                "Configure both SMTP_USER and SMTP_PASSWORD, or neither for a trusted relay"
            )
        try:
            sender = TypeAdapter(EmailStr).validate_python(self.SMTP_FROM)
            if self.is_placeholder(sender) or sender.endswith("@localhost"):
                raise ValueError()
        except ValueError:
            raise ValueError(
                "Production SMTP_FROM must be a valid configured sender address"
            ) from None
        return self

    @staticmethod
    def is_placeholder(value: str) -> bool:
        value = value.lower().replace("_", "-")
        return any(
            part in value
            for part in (
                "change-me",
                "changeme",
                "replace",
                "example.",
                "${",
                "ci-only",
                "test-only",
            )
        )

    @staticmethod
    def https_origin(value: str) -> tuple:
        try:
            parsed = urlsplit(value)
            if (
                parsed.scheme != "https"
                or not parsed.hostname
                or parsed.username
                or parsed.password
                or parsed.path not in ("", "/")
                or parsed.query
                or parsed.fragment
            ):
                raise ValueError()
            if parsed.hostname.lower() in (
                "localhost",
                "127.0.0.1",
                "::1",
                "0.0.0.0",
            ) or Settings.is_placeholder(parsed.hostname):
                raise ValueError()
            return parsed.hostname.lower(), parsed.port or 443
        except ValueError:
            raise ValueError(
                "Production APP_URL and CORS_ORIGINS must be explicit HTTPS origins"
            ) from None

    @property
    def trusted_proxy_networks(self):
        return tuple(
            ip_network(item.strip(), strict=False)
            for item in self.TRUSTED_PROXY_CIDRS.split(",")
            if item.strip()
        )

    @property
    def cors_origins_list(self) -> list[str]:
        return [o.strip().rstrip("/") for o in self.CORS_ORIGINS.split(",") if o.strip()]

    @property
    def allowed_email_domains_list(self) -> list[str]:
        return [d.strip().lower() for d in self.ALLOWED_EMAIL_DOMAINS.split(",") if d.strip()]


@lru_cache(maxsize=1)
def get_settings() -> Settings:
    return Settings()
