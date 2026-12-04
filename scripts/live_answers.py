"""Ask the live server a fixed question set and print every answer with its evidence (for grading).

    python scripts/live_answers.py eval/v3/live_sample.json [https://yakov-llm.onrender.com]

Temporary chats only (nothing is written to memory), paced well below the free model tier's limit.
Each result is printed as one line: RESULT {json} - question, answer, sources (path, lines, text),
verification report, reasoning summary, timings.
"""
import json
import sys
import time
import urllib.request

qs = json.load(open(sys.argv[1], encoding="utf-8"))
BASE = (sys.argv[2] if len(sys.argv) > 2 else "https://yakov-llm.onrender.com").rstrip("/")
PACE = 20

urllib.request.urlopen(BASE + "/api/health", timeout=120).read()
for i, q in enumerate(qs):
    if i:
        time.sleep(PACE)
    body = json.dumps({"messages": [{"role": "user", "content": q["q"]}], "temporary": True, "visitor": "validation"}).encode()
    req = urllib.request.Request(BASE + "/api/chat", data=body, headers={"Content-Type": "application/json"})
    out = {"i": i, "q": q["q"], "cat": q["cat"], "repo": q.get("repo"), "truth": q.get("truth"), "answer": "", "sources": [],
           "verify": None, "reasoning": None, "done": None, "error": None}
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
                        out["reasoning"] = d.get("reasoning")
                        out["freshness"] = d.get("freshness")
                    elif ev == "delta":
                        out["answer"] += d["text"]
                    elif ev == "verify":
                        out["verify"] = d
                    elif ev == "done":
                        out["done"] = d
                    elif ev == "error":
                        out["error"] = d.get("message")
    except Exception as e:  # noqa: BLE001
        out["error"] = f"{type(e).__name__}: {e}"
    out["seconds"] = round(time.time() - t0, 1)
    print("RESULT " + json.dumps(out, ensure_ascii=False), flush=True)
