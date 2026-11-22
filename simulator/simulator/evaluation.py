"""Reproducible implementation-plan S1–S8 sweeps and seed-level uncertainty."""

import argparse
import csv
import json
import math
import statistics
import time
from collections import defaultdict
from pathlib import Path

from .engine import simulate_multi_cycle


def cases(cycles=20):
    policies = [
        "random",
        "credit_weighted",
        "min_credit",
        "max_credit",
        "static_priority",
        "fcfs",
    ]
    result = [("S1", p, p, {"cycles": cycles}) for p in policies]
    for share in (0.2, 0.5, 0.8):
        for policy in ("credit_weighted", "min_credit", "max_credit"):
            result.append(("S2", f"share={share}:{policy}", policy, {"group_share": share}))
    for skew in (0.5, 1, 1.5):
        result.append(("S3", f"zipf={skew}", "credit_weighted", {"zipf_s": skew}))
    for confirmation in (0.7, 0.85, 0.95):
        result.append(
            (
                "S4",
                f"confirm={confirmation}",
                "credit_weighted",
                {"p_confirm": confirmation},
            )
        )
    for policy in ("random", "credit_weighted", "static_priority", "fcfs"):
        result.append(("S5", f"50_cycles:{policy}", policy, {"cycles": 50}))
    for label, override in [
        ("cap=6", {"c_max": 6}),
        ("cap=20", {"c_max": 20}),
        ("unallotted=1", {"unallotted_delta": 1}),
        ("unallotted=3", {"unallotted_delta": 3}),
        ("decay=0", {"carry_over_factor": 0}),
        ("decay=1", {"carry_over_factor": 1}),
        ("rank1=-1", {"rank_deltas": {"1": -1}}),
        ("forfeit=0", {"forfeit_delta": 0}),
        ("forfeit=-4", {"forfeit_delta": -4}),
    ]:
        result.append(("S6", label, "credit_weighted", override))
    for fraction in (0, 0.1, 0.3):
        for penalty in (0, -2):
            result.append(
                (
                    "S7",
                    f"gaming={fraction}:penalty={penalty}",
                    "credit_weighted",
                    {"gaming_fraction": fraction, "forfeit_delta": penalty},
                )
            )
    for fill in ("EXACT", "AT_MOST"):
        for mix, weights in [
            ("balanced", [1, 1, 1, 1]),
            ("singles", [7, 1, 1, 1]),
            ("large", [1, 1, 3, 5]),
        ]:
            result.append(
                (
                    "S8",
                    f"{fill}:{mix}",
                    "credit_weighted",
                    {"fill_rule": fill, "room_mix": weights},
                )
            )
    return result


def mean_ci(values):
    """95% t interval across independent seeds, not across dependent cycles.

    Critical values are exact for the default n=30. For other n, the next
    smaller tabulated degrees of freedom gives a conservative interval.
    """
    mean = statistics.mean(values)
    if len(values) < 2:
        return {"n": len(values), "mean": mean, "low": None, "high": None}
    table = {
        1: 12.7062,
        2: 4.3027,
        3: 3.1825,
        4: 2.7764,
        5: 2.5706,
        10: 2.2281,
        20: 2.0860,
        29: 2.045229642,
        30: 2.0423,
        60: 2.0003,
        120: 1.9799,
    }
    df = len(values) - 1
    critical = table[max(k for k in table if k <= df)]
    margin = critical * statistics.stdev(values) / math.sqrt(len(values))
    return {"n": len(values), "mean": mean, "low": mean - margin, "high": mean + margin}


def summarize(rows):
    groups = defaultdict(list)
    for row in rows:
        groups[(row["scenario"], row["case"])].append(row)
    output = []
    for (scenario, case), records in groups.items():
        metrics = {
            key: mean_ci([r[key] for r in records])
            for key, value in records[0].items()
            if isinstance(value, (int, float)) and key not in ("seed", "cycles")
        }
        output.append(
            {
                "scenario": scenario,
                "case": case,
                "policy": records[0]["policy"],
                "metrics": metrics,
            }
        )
    return output


def write_tables(out, rows, summary):
    out = Path(out)
    for scenario in sorted({r["scenario"] for r in rows}):
        with (out / f"{scenario}.csv").open("w", newline="") as stream:
            writer = csv.DictWriter(stream, fieldnames=rows[0])
            writer.writeheader()
            writer.writerows(r for r in rows if r["scenario"] == scenario)
    with (out / "summary.csv").open("w", newline="") as stream:
        writer = csv.DictWriter(
            stream,
            fieldnames=[
                "scenario",
                "case",
                "policy",
                "metric",
                "n",
                "mean",
                "low",
                "high",
            ],
        )
        writer.writeheader()
        for row in summary:
            for metric, interval in row["metrics"].items():
                writer.writerow(
                    {
                        "scenario": row["scenario"],
                        "case": row["case"],
                        "policy": row["policy"],
                        "metric": metric,
                        **interval,
                    }
                )


def evaluate(out, seeds=30, cycles=20, plot=True):
    if seeds < 2 or cycles < 1:
        raise ValueError("Use at least two independent seeds and one cycle")
    out = Path(out)
    out.mkdir(parents=True, exist_ok=True)
    baseline = {
        "n_students": 300,
        "n_beds": 100,
        "cycles": cycles,
        "p_confirm": 0.85,
        "p_group": 0.4,
        "group_share": 0.5,
        "max_group_size": 4,
        "zipf_s": 1,
        "fill_rule": "EXACT",
        "p_tier0": 0,
        "c_init": 3,
        "c_min": 0,
        "c_max": 10,
        "carry_over_factor": 0.5,
        "max_cascade_rounds": 10,
    }
    rows = []
    started = time.perf_counter()
    for scenario, label, policy, override in cases(cycles):
        for seed in range(seeds):
            config = {**baseline, **override}
            row = simulate_multi_cycle(config, policy, seed)
            rows.append({"scenario": scenario, "case": label, **row})
        print(f"Completed {scenario} {label}: {seeds} seeds", flush=True)
    with (out / "runs.csv").open("w", newline="") as stream:
        writer = csv.DictWriter(stream, fieldnames=rows[0])
        writer.writeheader()
        writer.writerows(rows)
    summary = summarize(rows)
    write_tables(out, rows, summary)
    baseline_by_seed = {
        r["seed"]: r for r in rows if r["scenario"] == "S1" and r["policy"] == "random"
    }
    paired = {}
    for policy in (
        "credit_weighted",
        "min_credit",
        "max_credit",
        "static_priority",
        "fcfs",
    ):
        paired[policy] = mean_ci(
            [
                r["jain_index"] - baseline_by_seed[r["seed"]]["jain_index"]
                for r in rows
                if r["scenario"] == "S1" and r["policy"] == policy
            ]
        )
    metadata = {
        "seeds": seeds,
        "baseline": baseline,
        "cases": len(cases(cycles)),
        "runs": len(rows),
        "elapsed_seconds": time.perf_counter() - started,
        "method": "seed-level t intervals; fixed synthetic cohort; no payments; tiers off to isolate lottery policies",
        "cases_config": [
            {"scenario": s, "case": c, "policy": p, "overrides": o} for s, c, p, o in cases(cycles)
        ],
    }
    (out / "summary.json").write_text(
        json.dumps(
            {"metadata": metadata, "summary": summary, "paired_jain_vs_random": paired},
            indent=2,
        )
        + "\n"
    )
    if plot:
        import matplotlib

        matplotlib.use("Agg")
        import matplotlib.pyplot as plt

        for scenario in sorted({r["scenario"] for r in summary}):
            records = [r for r in summary if r["scenario"] == scenario]
            fig, axes = plt.subplots(2, 1, figsize=(max(8, len(records) * 0.8), 8), sharex=True)
            for ax, metric in zip(axes, ("jain_index", "bed_utilization")):
                means = [r["metrics"][metric]["mean"] for r in records]
                errors = [r["metrics"][metric]["high"] - m for r, m in zip(records, means)]
                ax.bar(range(len(records)), means, yerr=errors, capsize=3, color="#176b87")
                ax.set_ylabel(metric.replace("_", " "))
                ax.set_ylim(0, 1.05)
            axes[-1].set_xticks(
                range(len(records)),
                [r["case"] for r in records],
                rotation=45,
                ha="right",
            )
            fig.suptitle(f"{scenario}: mean and 95% interval across {seeds} seeds")
            fig.tight_layout()
            fig.savefig(out / f"{scenario}.svg")
            plt.close(fig)
    return metadata


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--out", default="../evaluation/simulation")
    parser.add_argument("--seeds", type=int, default=30)
    parser.add_argument("--cycles", type=int, default=20)
    parser.add_argument("--no-plots", action="store_true")
    args = parser.parse_args()
    print(json.dumps(evaluate(args.out, args.seeds, args.cycles, not args.no_plots), indent=2))
