#!/usr/bin/env python3
"""Enforce planned statement coverage and report branch coverage separately."""

import argparse
import json
from pathlib import Path

TARGETS = {"services": 80, "allocator": 95, "fairness": 95}


def summarize(report):
    result = {}
    for group, minimum in TARGETS.items():
        rows = [
            value["summary"]
            for name, value in report["files"].items()
            if f"/app/{group}/" in "/" + name.replace("\\", "/")
        ]
        statements = sum(row["num_statements"] for row in rows)
        covered = sum(row["covered_lines"] for row in rows)
        branches = sum(row.get("num_branches", 0) for row in rows)
        covered_branches = sum(row.get("covered_branches", 0) for row in rows)
        result[group] = {
            "statement_percent": 100 * covered / statements if statements else 0,
            "branch_percent": 100 * covered_branches / branches if branches else None,
            "statements": statements,
            "covered_statements": covered,
            "branches": branches,
            "covered_branches": covered_branches,
            "minimum_statement_percent": minimum,
            "passed": bool(statements) and covered * 100 >= minimum * statements,
        }
    return result


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("report", type=Path)
    parser.add_argument("--summary-out", type=Path)
    args = parser.parse_args()
    result = summarize(json.loads(args.report.read_text()))
    if args.summary_out:
        args.summary_out.write_text(json.dumps(result, indent=2, sort_keys=True) + "\n")
    print(json.dumps(result, indent=2, sort_keys=True))
    raise SystemExit(0 if all(row["passed"] for row in result.values()) else 1)
