"""JS/TS failure-point detection vs the TypeScript-AST ground truth (eval/v32/js_truth.js).

    python eval/v32/js_eval.py /path/to/checkouts truth.json [old|new]

Per kind: precision / recall (same file, line within +-1; throw also needs the message when the
truth has one), plus agreement on the "swallowed" flag for catch blocks.
"""
from __future__ import annotations

import json
import sys
from collections import defaultdict
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))
from yakovllm import faults  # noqa: E402

MAP_OLD = {"raise": "throw", "except": "catch", "error_response": "error_response", "env": "env"}
MAP_NEW = {"raise": "throw", "except": "catch", "error_response": "error_response", "env": "env", "promise_catch": "promise_catch",
           "reject": "reject", "await": "await", "db_write": "db", "db": "db", "http_check": "http_check", "route": "route"}
KINDS = ["throw", "catch", "promise_catch", "reject", "await", "error_response", "http_check", "db", "env", "route"]


def split_of(key: str) -> str:
    import hashlib
    return "dev" if int(hashlib.md5(key.encode()).hexdigest(), 16) % 10 < 4 else "test"


def run(root: Path, truth: dict, which: str, split: str = "all") -> dict:
    truth = {k: v for k, v in truth.items() if split == "all" or split_of(k) == split}
    found, hit_t = defaultdict(int), defaultdict(int)
    tp_p = defaultdict(int)
    swallow_ok = swallow_n = 0
    func_ok = func_n = 0
    extra = {}
    for key, tpts in truth.items():
        repo, rel = key.split(":", 1)
        d = next((p for p in root.iterdir() if p.name.lower() == repo), None)
        text = (d / rel).read_text(encoding="utf-8", errors="replace")
        pts = faults.js_points(rel, text) if which == "old" else faults.js_points_v2(rel, text)
        mp = MAP_OLD if which == "old" else MAP_NEW
        sys_pts = [(mp.get(p["kind"]), p) for p in pts if mp.get(p["kind"])]
        for k, p in sys_pts:
            found[k] += 1
        used = set()
        for t in tpts:
            for i, (k, p) in enumerate(sys_pts):
                if i in used or k != t["kind"] or abs(p["line"] - t["line"]) > 1:
                    continue
                if k == "throw" and t.get("msg") and (p.get("msg") or "")[:40] not in t["msg"] and t["msg"][:40] not in (p.get("msg") or ""):
                    continue
                if k == "env" and p.get("msg") != t.get("name"):
                    continue
                used.add(i)
                hit_t[k] += 1
                if k == "throw":
                    func_n += 1
                    func_ok += (p.get("func") or "").split(".")[-1] == t.get("func")
                if k == "catch":
                    swallow_n += 1
                    swallow_ok += bool(p.get("swallow")) == bool(t.get("swallow"))
                break
        for i, (k, p) in enumerate(sys_pts):
            if i in used:
                tp_p[k] += 1
    tot = defaultdict(int)
    for v in truth.values():
        for t in v:
            tot[t["kind"]] += 1
    out = {}
    for k in KINDS:
        out[k] = {"truth": tot[k], "found": found[k], "precision": round(tp_p[k] / found[k], 3) if found[k] else None,
                  "recall": round(hit_t[k] / tot[k], 3) if tot[k] else None}
    out["throw_function_agreement"] = round(func_ok / func_n, 3) if func_n else None
    out["catch_swallow_agreement"] = round(swallow_ok / swallow_n, 3) if swallow_n else None
    T = sum(tot[k] for k in KINDS)
    out["overall_recall"] = round(sum(hit_t[k] for k in KINDS) / T, 3)
    F = sum(found[k] for k in KINDS)
    out["overall_precision"] = round(sum(tp_p[k] for k in KINDS) / F, 3) if F else None
    return out


if __name__ == "__main__":
    root, truth = Path(sys.argv[1]), json.load(open(sys.argv[2]))
    print(json.dumps(run(root, truth, sys.argv[3] if len(sys.argv) > 3 else "old", sys.argv[4] if len(sys.argv) > 4 else "all")))
