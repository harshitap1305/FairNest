#!/usr/bin/env python3
"""Validate production settings; optionally check DB access or send an explicit SMTP probe."""

import argparse
import asyncio
import sys
from email.message import EmailMessage
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from pydantic import EmailStr, TypeAdapter
from pydantic import ValidationError as SettingsError
from pymongo import AsyncMongoClient

from app.core.config import Settings
from app.services.email_service import send_message


class PreflightError(ValueError):
    """An operator-facing error containing no transport details or secrets."""


async def verify(settings, check_db=False, smtp_to=None):
    if settings.ENVIRONMENT != "production":
        raise PreflightError("Preflight requires ENVIRONMENT=production")
    print("Production configuration is valid.")
    if check_db:
        options = {"tlsCAFile": settings.MONGO_TLS_CA_FILE} if settings.MONGO_TLS_CA_FILE else {}
        async with AsyncMongoClient(
            settings.MONGO_URI, serverSelectionTimeoutMS=5000, **options
        ) as client:
            await client[settings.MONGO_DB].command("ping")
            info = await client.admin.command("connectionStatus")
            roles = info.get("authInfo", {}).get("authenticatedUserRoles", [])
            if (
                not roles
                or {role["role"] for role in roles} != {"readWrite", "dbAdmin"}
                or any(
                    role["db"] != settings.MONGO_DB or role["role"] not in ("readWrite", "dbAdmin")
                    for role in roles
                )
            ):
                raise PreflightError(
                    "Use an application-scoped MongoDB account; custom roles need a separate privilege review"
                )
        print("Authenticated TLS MongoDB connection and application roles verified.")
    if smtp_to:
        try:
            recipient = TypeAdapter(EmailStr).validate_python(smtp_to)
        except ValueError:
            raise PreflightError("SMTP probe recipient must be a valid email address") from None
        message = EmailMessage()
        message["From"], message["To"] = settings.SMTP_FROM, recipient
        message["Subject"] = "FairNest SMTP delivery check"
        message.set_content(
            "FairNest's configured SMTP transport sent this delivery check. It contains no account tokens."
        )
        await send_message(message, settings)
        print("SMTP server accepted the probe. Verify its arrival in the recipient mailbox.")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--env-file", default=None)
    parser.add_argument("--check-db", action="store_true")
    parser.add_argument("--smtp-to", help="Explicitly send a token-free probe to this mailbox")
    args = parser.parse_args()
    try:
        settings = Settings(_env_file=args.env_file) if args.env_file else Settings()
        asyncio.run(verify(settings, args.check_db, args.smtp_to))
    except SettingsError as exc:
        for error in exc.errors(include_input=False, include_context=False):
            print(error["msg"], file=sys.stderr)
        return 1
    except PreflightError as exc:
        print(str(exc), file=sys.stderr)
        return 1
    except Exception as exc:
        # Transport exceptions can contain credentials or a connection URI.
        print(
            f"Preflight failed ({type(exc).__name__}); check configuration and service logs.",
            file=sys.stderr,
        )
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
