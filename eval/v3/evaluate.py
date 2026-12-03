"""Evaluate the v3 benchmark against a running yakov.LLM server (the real evidence pipeline).

    python eval/v3/evaluate.py http://127.0.0.1:8790 [dev|validation|hidden|all] [--tag name]

For every question, POST /api/chat (temporary chat) and read the `meta` event: the exact sources
the model would receive, including analysis sources. Scores:
  files     : evidence recall (truth files that reached the model), hit, all-truth coverage
              (for multi-file questions), rank of the first true file, precision of the first 5 code sources
  projects  : project recall and precision of the evidence
  history   : the project's commit history reached the model
  refuse    : no analysis was fabricated for names that don't exist (the answer itself is judged live)
"""
from __future__ import annotations

import json
import re
import statistics
import sys
import time
import urllib.request
from collections import defaultdict
from pathlib import Path

HERE = Path(__file__).resolve().parent


def meta_for(base: str, q: str) -> dict:
    body = json.dumps({"messages": [{"role": "user", "content": q}], "temporary": True}).encode()
    req = urllib.request.Request(base + "/api/chat", data=body, headers={"Content-Type": "application/json"})
    for attempt in range(5):
        try:
            with urllib.request.urlopen(req, timeout=120) as r:
                event = None
                for raw in r:
                    line = raw.decode("utf-8").rstrip("\n")
                    if line.startswith("event:"):
                        event = line[6:].strip()
                    elif line.startswith("data:") and event == "meta":
                        return json.loads(line[5:])
        except urllib.error.HTTPError as e:
            if e.code in (429, 503):
                time.sleep(3)
                continue
            raise
    return {}


def evidence(meta: dict) -> tuple[set[str], set[str], list[str]]:
    files, projects, order = set(), set(), []
    for s in meta.get("sources", []):
        projects.add(s["repo"])
        if s.get("kind") == "analysis":
            for m in re.finditer(r"([\w./-]+\.(?:py|tsx?|jsx?|mjs|md|sql|ya?ml|json|html|css)):\d+", s["text"]):
                files.add(f'{s["repo"]}:{m.group(1)}')
            for m in re.finditer(r"\b([a-z0-9][\w.-]+[\w])\b", s["text"]):
                projects.add(m.group(1))
            continue
        key = f'{s["repo"]}:{s["path"]}'
        files.add(key)
        order.append(key)
    return files, projects, order


def score(q: dict, meta: dict, all_projects: set[str]) -> dict:
    files, projects, order = evidence(meta)
    r = {"cat": q["cat"], "lang": q["lang"], "typo": bool(q.get("typo")), "q": q["q"],
         "level": (meta.get("reasoning") or {}).get("level"), "analyses": (meta.get("reasoning") or {}).get("analyses", []),
         "n_sources": len(meta.get("sources", []))}
    if q["kind"] == "files" and q["truth"] == ["(history)"]:
        ok = f'{q["repo"]}:(history)' in files
        r.update(recall=float(ok), hit=ok)
    elif q["kind"] == "files":
        truth = {f'{q["repo"]}:{t}' for t in q["truth"]}
        got = truth & files
        rank = next((i for i, f in enumerate(order, 1) if f in truth), None)
        top5 = order[:5]
        if q.get("line"):  # the exact failing line (raise/throw) must be inside a source the model gets
            r["line_hit"] = any(s["repo"] == q["repo"] and s["path"] == q["truth"][0] and (s.get("start") or 0) <= q["line"] <= (s.get("end") or 0)
                                for s in meta.get("sources", []))
        r["sub"] = q.get("sub")
        r.update(recall=len(got) / len(truth), hit=bool(got), all=got == truth, rank=rank,
                 precision5=(sum(f in truth for f in top5) / len(top5)) if top5 else 0.0, missing=sorted(truth - got)[:4])
    elif q["kind"] == "projects":
        truth = set(q["truth"])
        ev = projects & all_projects
        r.update(recall=len(truth & ev) / len(truth), precision=(len(truth & ev) / len(ev)) if ev else 0.0, hit=bool(truth & ev),
                 missing=sorted(truth - ev))
    else:  # refuse: analysis about a thing that doesn't exist would be a fabrication at the evidence level
        fabricated = any(a.startswith(("impact map", "relations", "flow path")) for a in r["analyses"])
        r.update(fabricated_analysis=fabricated, hit=not fabricated, recall=float(not fabricated))
    return r


def summarize(rows: list[dict]) -> dict:
    def agg(sel):
        if not sel:
            return None
        out = {"n": len(sel), "hit": round(statistics.mean(x["hit"] for x in sel), 3),
               "recall": round(statistics.mean(x["recall"] for x in sel), 3)}
        ranks = [x for x in sel if "rank" in x]
        if ranks:
            out["mrr"] = round(statistics.mean((1 / x["rank"]) if x["rank"] else 0 for x in ranks), 3)
            out["precision5"] = round(statistics.mean(x["precision5"] for x in ranks), 3)
        alls = [x for x in sel if "all" in x and x["cat"] in ("complex", "flow")]
        if alls:
            out["all_files"] = round(statistics.mean(x["all"] for x in alls), 3)
        lh = [x for x in sel if "line_hit" in x]
        if lh:
            out["line_hit"] = round(statistics.mean(x["line_hit"] for x in lh), 3)
        pr = [x for x in sel if "precision" in x]
        if pr:
            out["project_precision"] = round(statistics.mean(x["precision"] for x in pr), 3)
        return out
    cats = sorted({x["cat"] for x in rows})
    return {"overall": agg([x for x in rows if x["cat"] != "unanswerable"]),
            "by_category": {c: agg([x for x in rows if x["cat"] == c]) for c in cats},
            "hebrew": agg([x for x in rows if x["lang"] == "he" and x["cat"] != "unanswerable"]),
            "english": agg([x for x in rows if x["lang"] == "en" and x["cat"] != "unanswerable"]),
            "with_typos": agg([x for x in rows if x["typo"]]),
            "by_sub": {sb: agg([x for x in rows if x.get("sub") == sb]) for sb in sorted({x.get("sub") for x in rows if x.get("sub")})}}


def main() -> None:
    base = sys.argv[1].rstrip("/")
    which = sys.argv[2] if len(sys.argv) > 2 else "all"
    tag = sys.argv[sys.argv.index("--tag") + 1] if "--tag" in sys.argv else "run"
    qdir = Path(sys.argv[sys.argv.index("--dir") + 1]) if "--dir" in sys.argv else HERE
    names = [n for n in ("dev", "validation", "hidden") if (qdir / f"{n}.json").exists()] if which == "all" else [which]
    repos = json.load(urllib.request.urlopen(base + "/api/repos"))["repos"]
    all_projects = {r["key"] for r in repos}
    report = {"tag": tag, "measured_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()), "splits": {}}
    for name in names:
        qs = json.loads((qdir / f"{name}.json").read_text(encoding="utf-8"))
        rows = [score(q, meta_for(base, q["q"]), all_projects) for q in qs]
        report["splits"][name] = {"summary": summarize(rows), "rows": rows}
        s = report["splits"][name]["summary"]
        print(f"\n== {name} ({len(rows)} questions)  overall hit {s['overall']['hit']:.0%} recall {s['overall']['recall']:.0%}"
              + (f" mrr {s['overall'].get('mrr', 0):.2f}" if s['overall'].get('mrr') is not None else ""))
        for c, a in s["by_category"].items():
            extra = " ".join(f"{k} {v:.2f}" for k, v in a.items() if k not in ("n", "hit", "recall"))
            print(f"  {c:13} n={a['n']:3} hit {a['hit']:.0%} recall {a['recall']:.0%} {extra}")
        print(f"  hebrew hit {s['hebrew']['hit']:.0%} · english hit {s['english']['hit']:.0%}"
              + (f" · with typos hit {s['with_typos']['hit']:.0%}" if s["with_typos"] else ""))
    out = qdir / f"results_{tag}.json"
    out.write_text(json.dumps(report, ensure_ascii=False, indent=1), encoding="utf-8")


if __name__ == "__main__":
    main()
