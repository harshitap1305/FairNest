#!/usr/bin/env python3
"""Check database invariants once; exits 0 (ok) or 1 (violations found)."""

import asyncio
import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from app.core.config import get_settings
from app.db.client import close_db, connect_db, get_db


async def main() -> None:
    settings = get_settings()
    await connect_db(settings.MONGO_URI)
    violations: list[str] = []
    try:
        db = get_db(settings.MONGO_DB)

        from app.ops.invariants import check_invariants

        violations = await check_invariants(db, settings.C_MIN, settings.C_MAX)
    finally:
        await close_db()

    if violations:
        print(f"INVARIANT VIOLATIONS FOUND ({len(violations)}):")
        for v in violations:
            print(f"  ✗ {v}")
        sys.exit(1)
    else:
        print("All invariants OK ✓")
        sys.exit(0)


if __name__ == "__main__":
    asyncio.run(main())
