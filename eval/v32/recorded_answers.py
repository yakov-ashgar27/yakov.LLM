"""Answer-level checks on real model answers recorded from production (3.1), before and after the 3.2 trust layer.

    python eval/v32/recorded_answers.py [kb.json]

No new model calls: the same answers Gemini gave in production (eval/v31/live_*.log) are passed
through what 3.2 adds after the model - the server's verdict line in front, and the sentence review.
This is the worst case for 3.2 (the model never saw the 3.2 instruction), so it measures the safety
net, not the model's behaviour under the new prompt.

Per answer: sentences by type (fact / conclusion / hypothesis / suggestion / unknown), factual
sentences without evidence, causes stated as fact against an unproven verdict, claimed test runs,
line numbers outside the quoted code, names found nowhere.
"""
from __future__ import annotations

import json
import sys
from collections import Counter
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))
from yakovllm import trust  # noqa: E402

LOGS = ["eval/v31/live_before.log", "eval/v31/live_after.log", "eval/v31/live_broad_after.log"]
NORM = {"INSUFFICIENT EVIDENCE to name one cause": "INSUFFICIENT EVIDENCE"}


def rows():
    for f in LOGS:
        for line in open(ROOT / f, encoding="utf-8"):
            if line.startswith("RESULT "):
                try:
                    r = json.loads(line[7:])
                except json.JSONDecodeError:
                    r = json.loads(line[7:].replace('***"', '***\\"'))
                if r.get("answer"):
                    yield f.rsplit("/", 1)[-1], r


def main():
    from yakovllm.search import Index
    kb = sys.argv[1] if len(sys.argv) > 1 else "/tmp/e32/kb32_fresh.json"
    ix = Index(json.loads(Path(kb).read_text()))   # the same code the answers were about
    in_corpus = lambda n: n.lower() in ix.postings   # noqa: E731
    out = {"answers": 0, "with_verdict": 0, "stats": Counter(), "answers_with": Counter(), "examples": []}
    for src, r in rows():
        rc = ((r.get("reasoning") or {}).get("rootcause")) or None
        if rc:
            rc = {**rc, "verdict": NORM.get(rc.get("verdict"), rc.get("verdict"))}
        res = trust.review(r["answer"], rc, r.get("sources") or [], in_corpus=in_corpus)
        out["answers"] += 1
        out["with_verdict"] += bool(rc)
        for k, v in res["stats"].items():
            out["stats"][k] += v
        for k in ("overclaimed_cause", "claimed_run", "bad_lines", "unknown_names", "unsupported"):
            out["answers_with"][k] += bool(res["stats"][k])
        for f in res["flags"]:
            if f["type"] in ("overclaimed_cause", "claimed_run", "bad_line", "unknown_name") and len(out["examples"]) < 12:
                out["examples"].append({"log": src, "q": r["q"][:90], "verdict": (rc or {}).get("verdict"), **f})
    s = out["stats"]
    facts = s["fact"] + s["conclusion"]
    out["rates"] = {"factual_sentences": facts,
                    "factual_with_evidence": round(s["factual_with_evidence"] / facts, 3) if facts else None,
                    "unsupported_factual": round(s["unsupported"] / facts, 3) if facts else None,
                    "answers_with_overclaimed_cause": f'{out["answers_with"]["overclaimed_cause"]}/{out["with_verdict"]}',
                    "answers_with_names_found_nowhere": f'{out["answers_with"]["unknown_names"]}/{out["answers"]}',
                    "answers_with_bad_lines": f'{out["answers_with"]["bad_lines"]}/{out["answers"]}',
                    "answers_claiming_a_run": f'{out["answers_with"]["claimed_run"]}/{out["answers"]}'}
    out["stats"], out["answers_with"] = dict(out["stats"]), dict(out["answers_with"])
    (ROOT / "eval" / "v32" / "recorded_answers.json").write_text(json.dumps(out, ensure_ascii=False, indent=1))
    print(json.dumps({k: out[k] for k in ("answers", "with_verdict", "stats", "rates")}, ensure_ascii=False, indent=1))


if __name__ == "__main__":
    main()
