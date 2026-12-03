"""Accuracy of the root-cause engine itself (deterministic, no model).

    python eval/v31/hypotheses.py [dev|hidden]

* error-message questions: is the PROVEN ORIGIN the true file and line? how often does it claim
  "proven" (coverage), and is it ever proven-and-wrong (the worst failure)?
* endpoint questions (".. returns 409"): is the top hypothesis the category of that status code,
  and does the evidence include the handler file?
* every debugging question: the verdict distribution (proven / most likely / insufficient).
"""
import json
import sys
from collections import Counter
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent.parent
sys.path.insert(0, str(ROOT))
from yakovllm import faults, intel as intel_mod, reasoning, rootcause  # noqa: E402
from yakovllm.search import Index  # noqa: E402

ix = Index.load(ROOT / "data" / "kb.json")
it = intel_mod.Intel.load(ROOT / "data" / "intel.json")
split = sys.argv[1] if len(sys.argv) > 1 else "dev"
qs = [q for q in json.loads((ROOT / "eval" / "v31" / f"{split}.json").read_text()) if q["cat"] == "debugging"]
res = {"proven": 0, "proven_right": 0, "proven_wrong": 0, "origin_right_any": 0, "msg_questions": 0,
       "endpoint": 0, "endpoint_top_right": 0, "endpoint_file_in_evidence": 0, "verdicts": Counter(), "ms": []}
wrong = []
for q in qs:
    scope = ix.detect(q["q"])[:4]
    plan = reasoning.understand(q["q"], it, scope)
    r = rootcause.investigate(q["q"], ix, it, scope, plan.symbols)
    if r is None:
        res["verdicts"]["(none)"] += 1
        continue
    res["verdicts"][r.info["verdict"]] += 1
    res["ms"].append(r.info["ms"])
    truth = f'{q["repo"]}:{q["truth"][0]}'
    if q["sub"] == "error_message":
        res["msg_questions"] += 1
        origins = r.info["origin"]
        if any(o.rsplit(":", 1)[0] == truth and abs(int(o.rsplit(":", 1)[1]) - q["line"]) <= 2 for o in origins):
            res["origin_right_any"] += 1
        if r.info["verdict"].startswith("PROVEN"):
            res["proven"] += 1
            # a proven origin may list several places in one function: right if the true line is one of them
            if any(o.rsplit(":", 1)[0] == truth and abs(int(o.rsplit(":", 1)[1]) - q["line"]) <= 2 for o in origins):
                res["proven_right"] += 1
            else:
                res["proven_wrong"] += 1
                wrong.append((q["q"], origins, truth, q["line"]))
    if q["sub"] == "endpoint" and q.get("status"):
        res["endpoint"] += 1
        want = faults.STATUS_CAT.get(int(q["status"]))
        if r.info["top"] == want:
            res["endpoint_top_right"] += 1
        if any(h.chunk["path"] == q["truth"][0] for h in r.hits):
            res["endpoint_file_in_evidence"] += 1
res["ms_median"] = sorted(res.pop("ms"))[len(qs) // 2] if qs else None
res["verdicts"] = dict(res["verdicts"])
print(json.dumps(res, indent=1, ensure_ascii=False))
for w in wrong:
    print("PROVEN BUT WRONG:", w)
