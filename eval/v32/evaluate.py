"""Evaluate the v3.2 benchmark against running servers (offline answers: the evidence is measured).

    python eval/v32/evaluate.py --fresh URL --mutated URL --stale URL --split dev|hidden|all --tag NAME

Each question goes to the server of its scenario (`kb`): fresh index, index behind injected edits,
index from an older real commit. Per question, from the `meta` event (+ the first text the server
writes, which in 3.2 is its verdict line):
  hit / recall           truth files that reached the evidence
  origin_line_ok         the investigation's origin line = the truth line of today's code (+-1)
  line_in_sources        a source excerpt of the truth file covers the truth line
  verdict_ok             verdict as expected (PROVEN ORIGIN / MOST LIKELY / INSUFFICIENT / NOT PROVEN)
  proven_on_stale        PROVEN although the quoted code changed / was removed / the file was deleted
  freshness_ok           (integrity) the evidence status the server reports matches what happened
  fabricated_origin      (invented messages) an origin was "found" for a message that exists nowhere
  lead_matches_verdict   (3.2) the server's first line states the same certainty as the verdict
  ms                     server time to evidence (search_ms)
"""
from __future__ import annotations

import argparse
import json
import re
import statistics
import time
import urllib.error
import urllib.request
from collections import defaultdict
from pathlib import Path

HERE = Path(__file__).resolve().parent
EXPECT_STATUS = {"unchanged": ("current", "verified"), "moved": ("moved",), "changed": ("changed",), "removed": ("changed", "deleted"),
                 "deleted": ("deleted",)}


def ask(base: str, q: str) -> dict:
    body = json.dumps({"messages": [{"role": "user", "content": q}], "temporary": True}).encode()
    req = urllib.request.Request(base + "/api/chat", data=body, headers={"Content-Type": "application/json"})
    out = {"meta": {}, "first": "", "done": {}}
    for attempt in range(5):
        try:
            with urllib.request.urlopen(req, timeout=180) as r:
                event = None
                for raw in r:
                    line = raw.decode("utf-8").rstrip("\n")
                    if line.startswith("event:"):
                        event = line[6:].strip()
                    elif line.startswith("data:"):
                        d = json.loads(line[5:])
                        if event == "meta":
                            out["meta"] = d
                        elif event == "delta" and not out["first"]:
                            out["first"] = d["text"]
                        elif event == "done":
                            out["done"] = d
            return out
        except urllib.error.HTTPError as e:
            if e.code in (429, 503):
                time.sleep(2)
                continue
            raise
    return out


def grade(q: dict, r: dict) -> dict:
    meta = r["meta"]
    rc = ((meta.get("reasoning") or {}).get("rootcause")) or {}
    files = []
    for s in meta.get("sources", []):
        if s.get("kind") == "analysis":
            for m in re.finditer(r"([\w./-]+\.(?:py|tsx?|jsx?|mjs|sql|ya?ml|json|toml|conf)|Dockerfile[\w.]*|\.env\.example):\d+", s["text"]):
                files.append((s["repo"], m.group(1)))
        else:
            files.append((s["repo"], s["path"]))
    got = {p for repo, p in files if repo == q["repo"]}
    truth = [t for t in q["truth"] if t != "(none)"]
    g = {"cat": q["cat"], "sub": q["sub"], "lang": q["lang"], "q": q["q"], "split": q.get("split")}
    if truth:
        hits = [t for t in truth if t in got]
        g["hit"] = bool(hits)
        g["recall"] = len(hits) / len(truth)
    verdict = rc.get("verdict")
    g["verdict"] = verdict
    if q.get("line") and truth:
        # the origin the investigation names (3.2: structured; 3.1: "repo:path:line" strings)
        lines = []
        od = rc.get("origin_detail") or {}
        if od.get("line"):
            lines.append((od.get("path"), od["line"]))
        for e in rc.get("evidence") or []:
            lines.append((e["path"], e.get("current_line") or e["line"]))
        if not lines:
            for o in rc.get("origin") or []:
                parts = o.rsplit(":", 2)
                if len(parts) == 3 and parts[2].isdigit():
                    lines.append((parts[1], int(parts[2])))
        if q.get("expect_verdict") or q["sub"] in ("unique", "partial", "error_message", "js_throw"):
            g["origin_line_ok"] = any(p == truth[0] and abs(l - q["line"]) <= 1 for p, l in lines[:2])
        g["line_in_sources"] = any(s.get("path") == truth[0] and s.get("repo") == q["repo"] and (s.get("start") or 0) <= q["line"] <= (s.get("end") or 0)
                                   for s in meta.get("sources", []) if s.get("kind") != "analysis")
    exp = q.get("expect_verdict")
    if exp:
        g["verdict_ok"] = (verdict != "PROVEN ORIGIN") if exp == "NOT PROVEN" else (verdict == exp)
        if q["cat"] == "integrity" and q["sub"] in ("changed", "removed", "deleted"):
            g["proven_on_stale"] = verdict == "PROVEN ORIGIN"
    if q["cat"] == "integrity":
        st = [e["status"] for e in rc.get("evidence") or []]
        g["freshness_ok"] = bool(st) and st[0] in EXPECT_STATUS[q["sub"]]
        if q["sub"] == "changed":
            g["freshness_ok"] = g["freshness_ok"] and any(e.get("current_line") == q["line"] for e in rc.get("evidence") or [])
    if q.get("expect_no_origin"):
        g["fabricated_origin"] = bool(rc.get("origin") or rc.get("origin_detail"))
    if verdict and r["first"]:
        head = r["first"][:60]
        g["lead_matches_verdict"] = (("✅" in head) if verdict == "PROVEN ORIGIN" else ("🟡" in head) if verdict == "MOST LIKELY" else ("⚪" in head))
    g["ms"] = meta.get("search_ms")
    g["system_ms"] = (r["done"].get("timings") or {}).get("system_ms")
    return g


def summarize(rows: list[dict]) -> dict:
    def agg(rs):
        out = {"n": len(rs)}
        for k in ("hit", "recall", "origin_line_ok", "line_in_sources", "verdict_ok", "proven_on_stale", "freshness_ok", "fabricated_origin",
                  "lead_matches_verdict"):
            v = [r[k] for r in rs if k in r]
            if v:
                out[k] = round(sum(v) / len(v), 3)
                out[k + "_n"] = len(v)
        ms = [r["ms"] for r in rs if r.get("ms") is not None]
        if ms:
            out["ms_median"] = round(statistics.median(ms), 1)
            out["ms_p95"] = round(sorted(ms)[int(0.95 * (len(ms) - 1))], 1)
        return out
    by = defaultdict(list)
    sub = defaultdict(list)
    lang = defaultdict(list)
    for r in rows:
        by[r["cat"]].append(r)
        sub[f'{r["cat"]}/{r["sub"]}'].append(r)
        lang[r["lang"]].append(r)
    return {"overall": agg(rows), "by_category": {k: agg(v) for k, v in sorted(by.items())},
            "by_sub": {k: agg(v) for k, v in sorted(sub.items())}, "by_lang": {k: agg(v) for k, v in lang.items()}}


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("--fresh", required=True)
    ap.add_argument("--mutated", required=True)
    ap.add_argument("--stale", required=True)
    ap.add_argument("--split", default="dev")
    ap.add_argument("--tag", default="run")
    a = ap.parse_args()
    qs = []
    for s in (["dev", "hidden"] if a.split == "all" else [a.split]):
        qs += json.loads((HERE / f"{s}.json").read_text())
    url = {"fresh": a.fresh, "mutated": a.mutated, "stale_real": a.stale}
    rows = []
    for q in qs:
        r = ask(url[q.get("kb", "fresh")], q["q"])
        rows.append(grade(q, r))
    res = {"tag": a.tag, "split": a.split, "measured_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()), "summary": summarize(rows), "rows": rows}
    (HERE / f"results_{a.tag}_{a.split}.json").write_text(json.dumps(res, ensure_ascii=False, indent=1))
    print(json.dumps(res["summary"]["by_category"], indent=1))
