#!/usr/bin/env python3
"""Scheduled encrypted snapshots and explicit, non-overwriting isolated restore."""

import argparse
import asyncio
import json
import os
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app.ops.backup import client_from_environment, create_backup, restore_backup


async def main(args):
    if args.action == "restore":
        async with client_from_environment("RESTORE") as client:
            result = await restore_backup(
                client,
                args.database,
                args.archive,
                args.certificate,
                args.key,
                os.environ.get("MONGO_DB", "fairnest"),
                args.timeout,
            )
        print(json.dumps(result, sort_keys=True))
        return
    async with client_from_environment() as client:
        db = client[os.environ.get("MONGO_DB", "fairnest")]
        while True:
            try:
                result = await create_backup(
                    db, args.storage, args.certificate, args.retention, args.timeout
                )
                print(json.dumps({"status": "SUCCEEDED", **result}), flush=True)
            except Exception as exc:
                # Includes DB/transport exceptions: never print raw credentials.
                print(
                    json.dumps({"status": "FAILED", "error_type": type(exc).__name__}),
                    file=sys.stderr,
                    flush=True,
                )
                if args.action == "once":
                    raise SystemExit(1)
            if args.action == "once":
                return
            await asyncio.sleep(args.interval)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action", choices=["once", "schedule", "restore"])
    parser.add_argument("--storage", default=os.environ.get("BACKUP_STORAGE", "/backups"))
    parser.add_argument(
        "--certificate",
        default=os.environ.get("BACKUP_CERTIFICATE", "/run/secrets/backup_certificate"),
    )
    parser.add_argument("--key", help="Offline decryption private key (restore only)")
    parser.add_argument("--archive")
    parser.add_argument("--database")
    parser.add_argument("--interval", type=int, default=900)
    parser.add_argument("--retention", type=int, default=96)
    parser.add_argument("--timeout", type=int, default=300)
    args = parser.parse_args()
    if args.interval < 1 or args.retention < 1 or args.timeout < 1:
        parser.error("interval, retention, and timeout must be positive")
    if args.action == "restore" and not all((args.key, args.archive, args.database)):
        parser.error("restore requires --key, --archive, and --database")
    try:
        asyncio.run(main(args))
    except Exception as exc:
        print(f"Backup operation failed ({type(exc).__name__})", file=sys.stderr)
        raise SystemExit(1)
