"""Generated room-fit, determinism, and inventory uniqueness properties."""

from hypothesis import given, settings
from hypothesis import strategies as st

from app.allocator.core import AppIn, Choice, Policy, RoomIn, allocate


@settings(max_examples=100, deadline=None)
@given(
    capacities=st.lists(st.integers(1, 4), min_size=1, max_size=20),
    sizes=st.lists(st.integers(1, 4), min_size=1, max_size=40),
    seed=st.binary(min_size=1, max_size=32),
    fill=st.sampled_from(["EXACT", "AT_MOST"]),
)
def test_generated_allocations_are_reproducible_and_fit(capacities, sizes, seed, fill):
    rooms = {str(i): RoomIn("H", 1, str(i), c) for i, c in enumerate(capacities)}
    apps = [
        AppIn(
            str(i),
            1,
            size,
            [Choice("ROOM", room_id=rid) for rid in rooms],
            "ANY_ELIGIBLE",
            1 + i % 10,
            eligible_hostel_ids=["H"],
        )
        for i, size in enumerate(sizes)
    ]
    result = allocate(apps, rooms, set(rooms), seed, Policy(fill_rule=fill))
    assert result == allocate(apps, rooms, set(rooms), seed, Policy(fill_rule=fill))
    assert len({a.room_id for a in result.allotments}) == len(result.allotments)
    assert len(result.allotments) + len(result.waitlisted) == len(apps)
    for assignment in result.allotments:
        capacity, size = (
            rooms[assignment.room_id].capacity,
            sizes[int(assignment.app_id)],
        )
        assert capacity == size if fill == "EXACT" else capacity >= size
