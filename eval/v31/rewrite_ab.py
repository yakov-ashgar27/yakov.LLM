"""What does the model's query rewrite add, on the questions the anchored rule would skip?

    python eval/v31/rewrite_ab.py keywords.log

keywords.log: KW lines from scripts/fetch_rewrites.py (the live server's real rewrite output).
For each question the evidence is assembled in-process exactly like the chat (answer_context,
investigation, reasoning layer) twice - with the live keywords and without - and scored against the
question's independent ground truth (eval/v3/evaluate.py's scorer).
"""
import json
import statistics
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent.parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "eval" / "v3"))
from evaluate import score  # noqa: E402
from yakovllm import intel as intel_mod, investigate, reasoning  # noqa: E402
from yakovllm.search import Index  # noqa: E402
from yakovllm.server import source_payload  # noqa: E402

ix = Index.load(ROOT / "data" / "kb.json")
it = intel_mod.Intel.load(ROOT / "data" / "intel.json")
KIND = {"impact": "impact", "security": "security", "flow": "flow", "findings": "review", "improve": "review", "readiness": "review"}


def meta(q: str, kw: list[str]) -> dict:
    scope = ix.detect(q)[:4]
    hits = ix.answer_context(q, k=8, extra_terms=kw)
    kind = investigate.classify(q)
    plan = reasoning.understand(q, it, scope)
    if plan.level == "investigate" and not kind:
        kind = KIND.get(next((i for i in plan.intents if i in KIND), ""), None)
    if kind:
        hits, _ = investigate.run(ix, q, hits, scope[:3], kw, kind=kind)
    analysis, info = [], None
    if plan.level != "simple":
        analysis, more, info = reasoning.gather(plan, q, ix, it, scope, ix.kb.get("owner", "").lower())
        seen = {h.chunk["id"] for h in hits}
        hits = hits + [h for h in more if h.chunk["id"] not in seen and not seen.add(h.chunk["id"])][:6]
    cap = 11 if len(hits) <= 11 else 30
    return {"sources": (analysis + source_payload(ix, hits))[:cap + len(analysis)], "reasoning": info}


kws = {}
for line in open(sys.argv[1], encoding="utf-8"):
    if line.startswith("KW "):
        d = json.loads(line[3:])
        if d.get("keywords") is not None:
            kws[d["q"]] = d["keywords"]
qs = json.load(open(ROOT / "eval" / "v31" / "rewrite_sample.json", encoding="utf-8"))
projects = {r["key"] for r in ix.kb["repos"]}
rows = []
for q in qs:
    if q["q"] not in kws:
        continue
    a = score(q, meta(q["q"], kws[q["q"]]), projects)
    b = score(q, meta(q["q"], []), projects)
    rows.append({"q": q["q"], "cat": q["cat"], "with": a["recall"], "without": b["recall"], "kw": kws[q["q"]],
                 "with_line": a.get("line_hit"), "without_line": b.get("line_hit")})
n = len(rows)
out = {"n": n, "with_rewrite_recall": round(statistics.mean(r["with"] for r in rows), 3),
       "without_rewrite_recall": round(statistics.mean(r["without"] for r in rows), 3),
       "better_with": sum(r["with"] > r["without"] for r in rows), "better_without": sum(r["without"] > r["with"] for r in rows),
       "same": sum(r["with"] == r["without"] for r in rows), "empty_keywords": sum(1 for r in rows if not r["kw"])}
print(json.dumps(out, indent=1))
for r in sorted(rows, key=lambda r: r["without"] - r["with"])[:8]:
    if r["with"] != r["without"]:
        print(f'{r["with"]:.2f} -> {r["without"]:.2f} | {r["cat"]} | {r["q"][:80]} | kw {r["kw"][:5]}')
json.dump({"summary": out, "rows": rows}, open(ROOT / "eval" / "v31" / "rewrite_ab.json", "w"), ensure_ascii=False, indent=1)
