"""Ledger-backed credit decay, once per previously settled outcome."""

from app.allocator.core import apply_carry_over, clamp_credits
from app.core import clock
from app.fairness.engine import get_policy
from app.repositories import core_repos as repo


async def carry_over_for_cycle(db, cycle):
    policy = get_policy(cycle.get("policy", {}))
    cycle_id = str(cycle["_id"])
    async for user in db["users"].find({"role": "STUDENT", "hostel_ids": cycle["hostel_id"]}):
        uid = str(user["_id"])
        account = await repo.get_credit_account(db, uid)
        source = account.get("last_settled_cycle") if account else None
        # First participation has no prior history to fade. Overlapping releases
        # cannot fade the same settled history a second time.
        if not source or account.get("last_decay_source") == source:
            continue
        before = account["credits"]
        after = clamp_credits(
            apply_carry_over(before, policy["c_init"], policy["carry_over_factor"]),
            policy["c_min"],
            policy["c_max"],
        )
        await db["credit_accounts"].update_one(
            {"user_id": uid},
            {
                "$set": {
                    "credits": after,
                    "last_decay_source": source,
                    "updated_at": clock.now(),
                }
            },
        )
        await repo.insert_ledger_entry(
            db,
            {
                "user_id": uid,
                "cycle_id": cycle_id,
                "event_type": "CARRY_OVER",
                "delta": after - before,
                "credits_before": before,
                "credits_after": after,
                "ref_id": source,
                "reason": "Fade previously settled credits at release opening",
            },
        )
