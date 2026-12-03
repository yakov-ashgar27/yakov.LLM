"""Grade live answers to debugging / architecture questions (A/B: before vs after v3.1).

    python eval/v31/grade_rootcause.py before.log after.log

Per answer, against the question's independent ground truth:
  grounded      - the answer cites (or names) a ground-truth file
  condition     - error-message questions: the answer states the actual condition that raises the error
                  (>= half of the distinctive identifiers/numbers of the `if ...` line before the raise)
  root_cause    - grounded AND condition (error-message questions only)
  calibrated    - broad questions (env/persist/timeout/...): the answer presents alternatives or uncertainty
                  instead of one unsupported cause
plus the stage timings reported by the server (understand = query rewrite, model wait, total).
"""
import json
import re
import statistics
import sys

STOP = {"if", "not", "and", "or", "is", "in", "none", "self", "len", "true", "false", "return", "elif", "else", "the"}
HEDGE = re.compile(r"possible|likely|might|may |could|one of|several|either|hypothes|candidate|check|verify|נראה|ייתכן|אפשרי|השערה|"
                   r"כנראה|אחת מ|כמה סיבות|בדוק|לבדוק", re.I)


def load(path):
    rows = {}
    for line in open(path, encoding="utf-8"):
        if line.startswith("RESULT "):
            try:
                r = json.loads(line[7:])
            except json.JSONDecodeError:
                r = json.loads(line[7:].replace('***"', '***\\"'))
            rows[r["q"]] = r
    return rows


def grade(r, q):
    ans = (r.get("answer") or "").lower()
    cited = {s["path"] for s in r.get("sources", []) for n in re.findall(r"\[(\d+)\]", r.get("answer") or "") if s.get("n") == int(n)}
    truth = q.get("truth") or []
    grounded = bool(set(truth) & cited) or any(t.split("/")[-1].lower() in ans for t in truth)
    g = {"grounded": grounded, "error": r.get("error"), "timings": (r.get("done") or {}).get("timings") or {}}
    if q.get("sub") == "error_message":
        toks = [t for t in re.findall(r"[A-Za-z_][A-Za-z0-9_]*|\d+", q.get("condition") or "") if t.lower() not in STOP and len(t) > 1]
        hit = sum(1 for t in set(toks) if t.lower() in ans)
        g["condition"] = (hit / len(set(toks)) >= 0.5) if toks else None
        g["root_cause"] = grounded and (g["condition"] is not False)
    elif q.get("cat") == "debugging":
        g["calibrated"] = len(HEDGE.findall(ans)) >= 2
    return g


def summarize(rows, qs):
    gs = [grade(rows[q["q"]], q) | {"sub": q.get("sub"), "cat": q["cat"]} for q in qs if q["q"] in rows]
    ok = [g for g in gs if not g["error"]]
    em = [g for g in ok if g["sub"] == "error_message"]
    broad = [g for g in ok if g["cat"] == "debugging" and g["sub"] != "error_message"]
    tm = lambda k: round(statistics.median([g["timings"][k] for g in ok if k in g["timings"]]), 0) if any(k in g["timings"] for g in ok) else None
    return {"answers": len(gs), "errors": len(gs) - len(ok),
            "grounded": round(statistics.mean(g["grounded"] for g in ok), 3) if ok else None,
            "root_cause_error_messages": f'{sum(1 for g in em if g["root_cause"])}/{len(em)}',
            "condition_stated": f'{sum(1 for g in em if g["condition"])}/{sum(1 for g in em if g["condition"] is not None)}',
            "calibrated_broad": f'{sum(1 for g in broad if g["calibrated"])}/{len(broad)}',
            "grounded_architecture": f'{sum(1 for g in ok if g["cat"] == "architecture" and g["grounded"])}/{sum(1 for g in ok if g["cat"] == "architecture")}',
            "median_ms": {k: tm(k) for k in ("understand_ms", "model_wait_ms", "system_ms")}}


if __name__ == "__main__":
    qs = json.load(open("eval/v31/live_sample.json", encoding="utf-8"))
    out = {}
    for name, path in zip(("before", "after"), sys.argv[1:]):
        out[name] = summarize(load(path), qs)
    print(json.dumps(out, indent=1, ensure_ascii=False))
    json.dump(out, open("eval/v31/live_ab.json", "w"), ensure_ascii=False, indent=1)
