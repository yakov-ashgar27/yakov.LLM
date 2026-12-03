"""Regression guard: fail CI when a change makes the system measurably worse.

    python eval/regression_guard.py      # compares eval/benchmark.json with eval/baseline.json

The baseline is a committed copy of a benchmark that passed review. A metric may move a little
(tolerance) because the knowledge base follows the live repositories; a real drop fails the build.
To accept a new baseline on purpose: copy benchmark.json over baseline.json in the same commit.
"""
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent
TOL = 0.08          # absolute: retrieval moves a bit as the projects themselves change


def main() -> int:
    new = json.loads((ROOT / "benchmark.json").read_text(encoding="utf-8"))
    base = json.loads((ROOT / "baseline.json").read_text(encoding="utf-8"))
    bad = []
    old_sets = {s["name"]: s for s in base.get("sets", [])}
    for s in new.get("sets", []):
        o = old_sets.get(s["name"])
        if not o:
            continue
        for k in ("hit5", "recall5", "mrr"):
            if s[k] < o[k] - TOL:
                bad.append(f"{s['name']} {k}: {o[k]:.2f} -> {s[k]:.2f}")
    for section, k in (("cross_project", "project_coverage_after"), ("impact", "caller_recall_after"), ("graph", "precision"), ("graph", "recall")):
        if section in new and section in base and new[section][k] < base[section][k] - TOL:
            bad.append(f"{section} {k}: {base[section][k]:.2f} -> {new[section][k]:.2f}")
    if bad:
        print("REGRESSION:\n  " + "\n  ".join(bad))
        return 1
    print("No regression against the baseline.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
