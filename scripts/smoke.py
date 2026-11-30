"""Ask the live yakov.LLM a set of real questions and report how it does.

Prints, for each question: time to first word, total time, answer length, how many sources and
which projects they came from, and the start of the answer. Exits non-zero if an answer is empty.
Run:  python scripts/smoke.py [https://yakov-llm.onrender.com]
"""
from __future__ import annotations

import json
import sys
import time
import urllib.request

BASE = (sys.argv[1] if len(sys.argv) > 1 else "https://yakov-llm.onrender.com").rstrip("/")
QUESTIONS = [
    [{"role": "user", "content": "ספר לי על GuardStream: מה הוא עושה ואיך הוא בנוי?"}],
    [{"role": "user", "content": "מבנה נתונים של כל הפרויקטים"}],
    [{"role": "user", "content": "What would you improve in FitVision, and why?"}],
    [{"role": "user", "content": "איך מריצים את DocMind מקומית?"}],
    [{"role": "user", "content": "למה כדאי לגייס את יעקב? תן דוגמאות מהקוד"}],
    [{"role": "user", "content": "השווה בין bomberman ל-the map lies"}],
]


def ask(messages: list[dict]) -> dict:
    req = urllib.request.Request(BASE + "/api/chat", data=json.dumps({"messages": messages, "visitor": "smoke-test",
                                                                     "temporary": True}).encode(),
                                 headers={"Content-Type": "application/json"})
    t0 = time.time()
    first = None
    text, sources, error = "", [], None
    with urllib.request.urlopen(req, timeout=180) as r:
        event = None
        for raw in r:
            line = raw.decode("utf-8").rstrip("\n")
            if line.startswith("event:"):
                event = line[6:].strip()
            elif line.startswith("data:"):
                data = json.loads(line[5:])
                if event == "meta":
                    sources = data.get("sources", [])
                elif event == "delta":
                    first = first or time.time() - t0
                    text += data.get("text", "")
                elif event == "error":
                    error = data.get("message")
    return {"first": first, "total": time.time() - t0, "text": text, "sources": sources, "error": error}


def main() -> None:
    health = json.load(urllib.request.urlopen(BASE + "/api/health", timeout=120))
    print(f"server: mode={health.get('mode')} provider={health.get('provider')} chunks={health.get('chunks')}")
    bad = 0
    for msgs in QUESTIONS:
        q = msgs[-1]["content"]
        try:
            r = ask(msgs)
        except Exception as e:  # noqa: BLE001
            print(f"\n### {q}\nFAILED: {e}")
            bad += 1
            continue
        repos = sorted({s["repo"] for s in r["sources"]})
        first = f"{r['first']:.1f}s" if r["first"] else "-"
        print(f"\n### {q}\nfirst word {first} · total {r['total']:.1f}s · {len(r['text'].split())} words · "
              f"{len(r['sources'])} sources from {len(repos)} projects: {', '.join(repos)}")
        if r["error"]:
            print("ERROR:", r["error"])
        print(r["text"].strip() + "\n")
        bad += not r["text"].strip()
    sys.exit(1 if bad else 0)


if __name__ == "__main__":
    main()
