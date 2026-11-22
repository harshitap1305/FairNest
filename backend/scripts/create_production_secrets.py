#!/usr/bin/env python3
"""Create private secret templates without printing secrets or replacing files."""

import argparse
import os
import secrets
from pathlib import Path


def create_templates(directory):
    directory = Path(directory)
    directory.mkdir(mode=0o700, parents=True, exist_ok=True)
    if directory.stat().st_mode & 0o077:
        raise ValueError("Secret directory must be private (mode 0700)")
    templates = {
        "jwt_secret": secrets.token_urlsafe(48),
        "mongo_uri": "mongodb://fairnest_app:REPLACE_ME@db.example.edu:27017/hostel_allotment?replicaSet=rs0&authSource=hostel_allotment&tls=true",
        "smtp_password": "",
    }
    if any((directory / name).exists() for name in templates):
        raise FileExistsError("Secret templates already exist; no files were changed")
    for name, value in templates.items():
        descriptor = os.open(directory / name, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        # The private parent protects host access. Compose file secrets preserve
        # file ownership/mode, so the non-root API must be able to read the bind.
        os.fchmod(descriptor, 0o644)
        with os.fdopen(descriptor, "w", encoding="utf-8") as stream:
            stream.write(value + "\n")
    return list(templates)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--directory", default=".secrets")
    args = parser.parse_args()
    try:
        names = create_templates(args.directory)
    except (OSError, ValueError) as exc:
        parser.exit(
            1,
            f"Secret generation stopped: {type(exc).__name__}. Use a private, empty secret directory.\n",
        )
    print("Created private templates: " + ", ".join(names))
    print(
        "Configure mongo_uri and smtp_password, and supply the TLS certificate/key before deployment."
    )
