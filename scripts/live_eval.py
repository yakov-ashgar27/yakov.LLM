"""Measure retrieval on the LIVE server, with and without the model's keyword rewrite.

The offline evaluation (eval/run_eval.py) can't use the model, so it can't see what the rewrite adds.
This asks the live server's /api/search the same questions twice: plain, and with rewrite=1 (what a
chat does). Run from GitHub Actions (the "Evaluate the live AI" workflow) or:
    python scripts/live_eval.py https://yakov-llm.onrender.com
"""
from __future__ import annotations

import json
import sys
import time
import urllib.parse
import urllib.request
from pathlib import Path

BASE = (sys.argv[1] if len(sys.argv) > 1 else "https://yakov-llm.onrender.com").rstrip("/")
SETS = ["questions.json", "heldout.json", "heldout2.json", "heldout3.json"]
PAUSE = 4.5  # stay under the free model's requests-per-minute limit


def search(q: str, rewrite: bool) -> dict:
    url = f"{BASE}/api/search?k=5&q={urllib.parse.quote(q)}&rewrite={'1' if rewrite else '0'}"
    with urllib.request.urlopen(url, timeout=60) as r:
        return json.load(r)


def main() -> None:
    root = Path(__file__).resolve().parent.parent / "eval"
    urllib.request.urlopen(BASE + "/api/health", timeout=120).read()
    print("| Set | Questions | Hit@5 plain | Hit@5 with model rewrite | Hebrew plain | Hebrew rewrite |")
    print("| --- | --- | --- | --- | --- | --- |")
    for name in SETS:
        qs = json.loads((root / name).read_text(encoding="utf-8"))
        res = {False: [], True: []}
        for q in qs:
            for rw in (False, True):
                r = search(q["q"], rw)
                ok = any(f'{x["repo"]}:{x["path"]}' in q["expect"] for x in r["results"])
                res[rw].append((ok, any("א" <= ch <= "ת" for ch in q["q"]), r.get("keywords")))
                if rw:
                    time.sleep(PAUSE)
        def pct(rows, he=None):
            sel = [ok for ok, h, _ in rows if he is None or h == he]
            return f"{sum(sel)}/{len(sel)} ({sum(sel) / max(1, len(sel)):.0%})"
        print(f"| {name} | {len(qs)} | {pct(res[False])} | {pct(res[True])} | {pct(res[False], True)} | {pct(res[True], True)} |")
        rewritten = sum(1 for _, _, k in res[True] if k)
        print(f"|  | rewrite used on {rewritten}/{len(qs)} |  |  |  |  |")


if __name__ == "__main__":
    main()
