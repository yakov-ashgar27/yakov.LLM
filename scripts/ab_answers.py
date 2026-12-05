"""Isolated A/B: the same questions to two local servers, interleaved, with hard stop rules.

    python scripts/ab_answers.py QUESTIONS.json OUT_DIR deployed=http://127.0.0.1:8101 branch=http://127.0.0.1:8102

* Interleaved: question i goes to both servers back to back, alternating which goes first, so time
  of day, provider load and quota affect both arms the same way.
* Every answer is written to OUT_DIR/answers.jsonl (and printed as RESULT_<arm> for the log) with the
  model that actually answered and how many fallbacks it took, so pairs answered by different models
  can be set apart when grading.
* Stops, and says why, on: a quota / budget error, 3 errors in a row in one arm, more than
  MAX_QUESTIONS questions, or MAX_MINUTES of wall time. A stopped run is reported as incomplete.
This process never holds a model key: only the servers do.
"""
from __future__ import annotations

import json
import os
import sys
import time
import urllib.request
from pathlib import Path

PACE = float(os.environ.get("AB_PACE_S", "20"))          # between questions (the free tier's per-minute limit)
MAX_QUESTIONS = int(os.environ.get("AB_MAX_QUESTIONS", "60"))
MAX_MINUTES = float(os.environ.get("AB_MAX_MINUTES", "90"))
QUOTA_WORDS = ("מכסה", "quota", "budget", "429", "לא הצלחתי להגיע למודל")


def health(base: str) -> dict:
    return json.loads(urllib.request.urlopen(base + "/api/health", timeout=60).read())


def ask(base: str, q: str) -> dict:
    body = json.dumps({"messages": [{"role": "user", "content": q}], "temporary": True, "visitor": "validation"}).encode()
    req = urllib.request.Request(base + "/api/chat", data=body, headers={"Content-Type": "application/json"})
    out = {"answer": "", "sources": [], "verify": None, "reasoning": None, "freshness": None, "done": None, "error": None}
    t0 = time.time()
    try:
        with urllib.request.urlopen(req, timeout=240) as r:
            ev = None
            for raw in r:
                line = raw.decode("utf-8").rstrip("\n")
                if line.startswith("event:"):
                    ev = line[6:].strip()
                elif line.startswith("data:"):
                    d = json.loads(line[5:])
                    if ev == "meta":
                        out["sources"] = [{"n": s.get("n"), "repo": s["repo"], "path": s["path"], "start": s.get("start"),
                                           "end": s.get("end"), "kind": s.get("kind"), "text": s.get("text", "")[:1500],
                                           "evidence": s.get("evidence")} for s in d["sources"]]
                        out["reasoning"], out["freshness"] = d.get("reasoning"), d.get("freshness")
                    elif ev == "delta":
                        out["answer"] += d["text"]
                    elif ev == "verify":
                        out["verify"] = d
                    elif ev == "done":
                        out["done"] = d
                    elif ev == "error":
                        out["error"] = d.get("message")
    except Exception as e:  # noqa: BLE001
        out["error"] = f"{type(e).__name__}: {e}"[:300]
    out["seconds"] = round(time.time() - t0, 1)
    out["model"] = (out["done"] or {}).get("model")
    out["fallbacks"] = (out["done"] or {}).get("fallbacks")
    return out


def main() -> int:
    qs = json.load(open(sys.argv[1], encoding="utf-8"))
    out_dir = Path(sys.argv[2])
    out_dir.mkdir(parents=True, exist_ok=True)
    arms = dict(a.split("=", 1) for a in sys.argv[3:])
    if len(qs) > MAX_QUESTIONS:
        print(f"STOP: {len(qs)} questions > AB_MAX_QUESTIONS={MAX_QUESTIONS}")
        return 2
    hs = {name: health(base) for name, base in arms.items()}
    setup = {name: {"provider": h.get("provider"), "model": h.get("model"), "repos": h.get("repos"), "chunks": h.get("chunks"),
                    "kb_built_at": h.get("built_at"), "kb_version": h.get("kb_version")} for name, h in hs.items()}
    print("SETUP " + json.dumps(setup, ensure_ascii=False))
    first = next(iter(setup.values()))
    same = ("provider", "model", "repos", "chunks", "kb_built_at")
    if any(tuple(s[k] for k in same) != tuple(first[k] for k in same) for s in setup.values()) or not (first["provider"] or os.environ.get("AB_ALLOW_OFFLINE")):
        print("STOP: the arms don't use the same provider, model and knowledge base (or run offline)")
        return 2
    started, streak, stop = time.time(), {n: 0 for n in arms}, None
    names = list(arms)
    with open(out_dir / "answers.jsonl", "w", encoding="utf-8") as f:
        for i, q in enumerate(qs):
            if (time.time() - started) / 60 > MAX_MINUTES:
                stop = f"time limit ({MAX_MINUTES} min) after {i} questions"
                break
            if i:
                time.sleep(PACE)
            order = names if i % 2 == 0 else names[::-1]
            for name in order:
                r = ask(arms[name], q["q"])
                row = {"arm": name, "i": i, "order": order.index(name), "q": q["q"], "cat": q.get("cat"), "repo": q.get("repo"),
                       "truth": q.get("truth"), **r}
                f.write(json.dumps(row, ensure_ascii=False) + "\n")
                f.flush()
                print(f"RESULT_{name} " + json.dumps(row, ensure_ascii=False), flush=True)
                streak[name] = streak[name] + 1 if r["error"] else 0
                if r["error"] and any(w in r["error"] for w in QUOTA_WORDS):
                    stop = f"quota/budget error in {name} at question {i}: {r['error'][:120]}"
                elif streak[name] >= 3:
                    stop = f"3 errors in a row in {name} at question {i}"
                if stop:
                    break
                time.sleep(2)
            if stop:
                break
    summary = {"questions": len(qs), "completed": stop is None, "stop_reason": stop, "minutes": round((time.time() - started) / 60, 1),
               "setup": setup}
    (out_dir / "run.json").write_text(json.dumps(summary, ensure_ascii=False, indent=1))
    print("SUMMARY " + json.dumps(summary, ensure_ascii=False))
    return 0 if stop is None else 1


if __name__ == "__main__":
    sys.exit(main())
