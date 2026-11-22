"""Check experiment meaning and reproducibility rather than only code execution."""

import math
import statistics

from simulator.engine import allocate, run_simulation
from simulator.evaluation import cases, mean_ci, summarize
from simulator.generators import (
    SimCycleInput,
    SimGroup,
    SimRoom,
    SimStudent,
    generate_cycle_input,
    generate_groups,
    generate_rooms,
    generate_students,
)


def test_default_confidence_interval_uses_independent_seed_count():
    samples = list(range(30))
    interval = mean_ci(samples)
    margin = 2.045229642 * statistics.stdev(samples) / math.sqrt(30)
    assert interval["mean"] == 14.5
    assert math.isclose(interval["low"], 14.5 - margin)
    assert math.isclose(interval["high"], 14.5 + margin)
    assert mean_ci([1])["low"] is None


def test_sweep_covers_plan_scenarios_and_long_run():
    sweep = cases()
    assert {row[0] for row in sweep} == {f"S{i}" for i in range(1, 9)}
    assert any(row[2] == "static_priority" for row in sweep)
    assert all(row[3]["cycles"] == 50 for row in sweep if row[0] == "S5")
    assert {row[3]["zipf_s"] for row in sweep if row[0] == "S3"} == {0.5, 1, 1.5}


def test_summary_does_not_pool_different_scenarios_or_cycles_as_seeds():
    rows = [
        {
            "scenario": s,
            "case": "base",
            "policy": "random",
            "seed": seed,
            "cycles": 50,
            "jain_index": 0.8,
        }
        for s in ("S1", "S5")
        for seed in range(3)
    ]
    result = summarize(rows)
    assert len(result) == 2
    assert all(row["metrics"]["jain_index"]["n"] == 3 for row in result)


def test_requested_bed_count_is_exact_including_small_and_uneven_counts():
    for beds in (0, 1, 3, 20, 100, 101):
        assert sum(r.capacity for r in generate_rooms(beds, 5)) == beds


def test_group_share_is_student_share_and_groups_remain_hostel_scoped():
    students = generate_students(300, 8)
    student_map = {s.student_id: s for s in students}
    for share in (0.2, 0.5, 0.8):
        groups = generate_groups(students, 0.4, 4, 8, target_group_share=share)
        actual = sum(len(g.member_ids) for g in groups if len(g.member_ids) > 1) / 300
        assert abs(actual - share) < 0.04
        assert len({sid for g in groups for sid in g.member_ids}) == 300
        assert all(
            student_map[sid].hostel_id == g.hostel_id for g in groups for sid in g.member_ids
        )


def test_zipf_popularity_is_shared_rather_than_independently_shuffled():
    students = [SimStudent(f"s{i}", "M", 3, "H") for i in range(400)]
    groups = [SimGroup(f"g{i}", "H", [s.student_id]) for i, s in enumerate(students)]
    rooms = [SimRoom(f"r{i:02d}", "H", 1, str(i), "M", 1) for i in range(20)]
    counts = []
    for skew in (0, 1.5):
        ci = generate_cycle_input(
            students, rooms, groups, "c", 10, floor_choice_prob=0, zipf_s=skew
        )
        counts.append(sum(choices[0].room_id == "r00" for choices in ci.applications.values()))
    assert counts[1] > 4 * counts[0]


def test_empty_application_cannot_earn_unallotted_credits():
    student = SimStudent("s", "M", 9, "H")
    ci = SimCycleInput(
        "c",
        [student],
        [],
        [SimGroup("g", "H", ["s"])],
        {"g": []},
        {"g": "ANY_ELIGIBLE"},
    )
    result = run_simulation(ci, "credit_weighted", 1, 0.85)
    assert student.credit_balance == 9
    assert result["n_applications"] == 0


def test_static_priority_is_fixed_across_random_seeds():
    from app.allocator.core import Choice

    students = [SimStudent(f"s{i}", "M", 3, "H") for i in range(2)]
    groups = [SimGroup(f"g{i}", "H", [s.student_id]) for i, s in enumerate(students)]
    ci = SimCycleInput(
        "c",
        students,
        [SimRoom("r", "H", 1, "101", "M", 1)],
        groups,
        {g.group_id: [Choice("ROOM", room_id="r", hostel_id="H")] for g in groups},
        {g.group_id: "NONE" for g in groups},
    )
    for seed in range(10):
        assert allocate(ci, "static_priority", seed)["g0"] == "r"


def test_evaluation_csv_is_byte_reproducible(tmp_path):
    from simulator.evaluation import evaluate

    evaluate(tmp_path / "first", seeds=2, cycles=1, plot=False)
    evaluate(tmp_path / "second", seeds=2, cycles=1, plot=False)
    assert (tmp_path / "first" / "runs.csv").read_bytes() == (
        tmp_path / "second" / "runs.csv"
    ).read_bytes()
