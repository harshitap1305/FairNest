"""Uncovered policy boundaries: scope-safe fallback and settlement/metric edge cases."""

import pytest

from app.allocator.core import AppIn, Choice, Policy, RoomIn, allocate, settle_delta
from app.fairness.engine import (
    DEFAULT_POLICY,
    delta_for_outcome,
    get_policy,
    settle,
    settle_members,
    top_k_rate,
)


@pytest.mark.parametrize(
    "outcome,rank,choices,expected",
    [
        ("UNALLOTTED", None, 1, 2),
        ("FORFEITED", None, 1, -2),
        ("LATE_CANCEL", None, 1, -1),
        ("CONFIRMED", 1, 2, -3),
        ("CONFIRMED", 4, 2, 1),
        ("CONFIRMED", None, 2, 0),
        ("UNKNOWN", None, 0, 0),
    ],
)
def test_allocator_settlement_boundaries(outcome, rank, choices, expected):
    assert settle_delta(rank, choices, outcome, Policy()) == expected


def test_missing_room_and_foreign_hostel_preferences_cannot_escape_scope():
    rooms = {"local": RoomIn("A", 1, "101", 1), "foreign": RoomIn("B", 1, "201", 1)}
    application = AppIn(
        id="scope",
        tier=1,
        group_size=1,
        choices=[Choice("ROOM", room_id="missing"), Choice("ROOM", room_id="foreign")],
        fallback="ANY_ELIGIBLE",
        weight=1,
        eligible_hostel_ids=["A"],
    )
    result = allocate([application], rooms, set(rooms), b"scope", Policy())
    assert result.allotments[0].room_id == "local"
    assert result.allotments[0].rank_obtained == 3
    application.fallback = "NONE"
    assert [
        row.app_id
        for row in allocate([application], rooms, set(rooms), b"scope", Policy()).waitlisted
    ] == ["scope"]


def test_fallback_infers_one_hostel_from_multiple_legacy_choices():
    rooms = {"room": RoomIn("A", 2, "201", 1), "foreign": RoomIn("B", 1, "101", 1)}
    application = AppIn(
        id="legacy",
        tier=1,
        group_size=1,
        choices=[
            Choice("FLOOR", hostel_id="A", floor_no=1),
            Choice("ROOM", room_id="missing"),
            Choice("ROOM", room_id="room"),
        ],
        fallback="ANY_ELIGIBLE",
        weight=1,
    )
    result = allocate([application], rooms, {"foreign"}, b"scope", Policy())
    assert result.waitlisted[0].app_id == "legacy"


def test_fairness_defaults_are_not_mutated_and_unknown_outcomes_are_neutral():
    policy = get_policy({"c_init": 5})
    assert policy["rank_deltas"] == DEFAULT_POLICY["rank_deltas"]
    assert DEFAULT_POLICY["c_init"] == 3
    assert delta_for_outcome(policy, "UNKNOWN") == (0, "SETTLEMENT_REVOKED")
    rows = settle_members(
        [
            {"user_id": "forfeit", "outcome": "FORFEITED"},
            {"user_id": "late", "outcome": "LATE_CANCELLED"},
            {"user_id": "unknown", "outcome": "UNKNOWN"},
        ],
        policy,
    )
    assert [row["delta"] for row in rows] == [-2, -1, 0]
    assert "forfeited" in rows[0]["reason"] and "Late cancellation" in rows[1]["reason"]
    assert rows[2]["reason"] == ""


def test_rank_rates_and_credit_clamps_handle_missing_values_and_bounds():
    assert top_k_rate([{"rank_obtained": 1}, {"rank_obtained": 3}, {}], k=1) == 1 / 3
    assert settle(1, -5, 10) == 0
    assert settle(9, 4, 10) == 10
    assert settle(3, 2, 10) == 5
