"""Replay real production answers (3.2, Gemini) through the 3.2.1 server pipeline.

    python eval/v321/replay.py SERVER_URL KB.json LOG... --out results.json

For each recorded answer: the 3.2.1 server (running on the same knowledge base as production)
investigates the question again and writes its own verdict lines; the model's text from the
recording (after the 3.2 verdict lines) is streamed through the 3.2.1 FenceGate in small pieces,
exactly as the server streams a model, and then through the 3.2.1 review. The result is what a
3.2.1 user would have seen for the same model output. What it can't show: how the model itself
writes under the 3.2.1 instructions (that needs the live model, i.e. a deployment).
"""
from __future__ import annotations

import json
import re
import sys
import time
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "eval" / "v32"))
from grade_live import load_log  # noqa: E402
from yakovllm import codeverify, intel as intel_mod, trust  # noqa: E402
from yakovllm.search import Index  # noqa: E402


def ask(base, q):
    body = json.dumps({"messages": [{"role": "user", "content": q}], "temporary": True}).encode()
    req = urllib.request.Request(base + "/api/chat", data=body, headers={"Content-Type": "application/json"})
    meta, first = {}, ""
    with urllib.request.urlopen(req, timeout=120) as r:
        ev = None
        for raw in r:
            line = raw.decode("utf-8").rstrip("\n")
            if line.startswith("event:"):
                ev = line[6:].strip()
            elif line.startswith("data:"):
                d = json.loads(line[5:])
                if ev == "meta":
                    meta = d
                elif ev == "delta" and not first:
                    first = d["text"]
    return meta, first


def model_body(answer: str) -> str:
    """The model's own text in a recorded 3.2 answer: what follows the server's verdict lines."""
    if answer.startswith("**") and any(b in answer[:12] for b in ("✅", "🟡", "⚪")):
        parts = answer.split("\n\n")
        k = 0
        while k < len(parts) and codeverify.BADGE_LINE.match(parts[k].strip() or "-") and k < 3:
            k += 1
        return "\n\n".join(parts[k:])
    return answer


INTEL = None


def main():
    url, kbp = sys.argv[1], sys.argv[2]
    logs = [a for a in sys.argv[3:] if not a.startswith("--") and a != sys.argv[sys.argv.index("--out") + 1]]
    out_path = Path(sys.argv[sys.argv.index("--out") + 1])
    ix = Index(json.loads(Path(kbp).read_text()))
    global INTEL
    INTEL = intel_mod.Intel.load(Path(kbp).with_name("intel.json"))   # as the server does: env map and faults for claim checks
    rows = []
    for log in logs:
        for r in load_log(log):
            meta, first = ask(url, r["q"])
            rc = (meta.get("reasoning") or {}).get("rootcause")
            he = trust.he_text(None, r["q"])
            lead = first if rc and first.startswith("**") else ""
            body = model_body(r["answer"])
            in_play = list(dict.fromkeys(s["repo"] for s in meta.get("sources", []) if s.get("repo") and s["repo"] != "upload"))
            t0 = time.perf_counter()
            gate = codeverify.FenceGate(codeverify.Verifier(ix, in_play), he, lead)
            text = lead
            for i in range(0, len(body), 37):          # stream in small pieces, like the model does
                text += gate.feed(body[i:i + 37])
            text += gate.flush()
            gate_ms = (time.perf_counter() - t0) * 1000
            tr = trust.review(text, rc, meta.get("sources", []), start=len(lead), in_corpus=lambda n: n.lower() in ix.postings, ix=ix,
                              intel=INTEL)
            rows.append({"log": Path(log).name, "i": r["i"], "q": r["q"], "cat": r.get("cat"), "verdict": (rc or {}).get("verdict"),
                         "answer_32": (r.get("verify") or {}).get("revised") or r["answer"], "answer_321": tr["text"],
                         "blocks": gate.blocks, "removed_lead_lines": gate.removed_lead_lines, "removed_foreign": gate.removed_foreign,
                         "review": tr["stats"], "warnings": tr["warnings"], "gate_ms": round(gate_ms, 1),
                         "sources": meta.get("sources", []), "reasoning": meta.get("reasoning"), "truth": r.get("truth"),
                         "error": None, "seconds": r.get("seconds"), "verify": None})
    out_path.write_text(json.dumps(rows, ensure_ascii=False, indent=1))
    print(len(rows), "answers replayed")


if __name__ == "__main__":
    main()
