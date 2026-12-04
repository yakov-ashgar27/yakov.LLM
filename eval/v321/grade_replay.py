"""Grade 3.2 vs 3.2.1 final answers on the same model output, against the code in the checkouts.

    python eval/v321/grade_replay.py replay.json CHECKOUTS_DIR

Independent of codeverify: blocks are re-checked here against the files on disk with a separate
normalisation (whitespace and quote style only).
  blocks_presented_as_quote_not_in_code  a block shown as the project's code (3.2: any block, it had no
                                          label; 3.2.1: verified/partial/corrected) with a line found in
                                          no file -> the critical number, must be 0 for 3.2.1
  unlabelled_blocks                       3.2.1 blocks without a label (must be 0)
  examples_that_are_real_code             3.2.1 "example" blocks whose lines are all real (lost credit, not harm)
  duplicated_verdict, internal_names, foreign_script, broken_links, unmarked_overclaims
"""
from __future__ import annotations

import json
import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "eval" / "v32"))
from grade_live import checkouts  # noqa: E402
from yakovllm import trust  # noqa: E402

LABELS = {"✓ ציטוט מאומת": "verified", "✓ Verified quote": "verified", "✓ ציטוט חלקי": "partial", "✓ Verified partial": "partial",
          "⚠ הקוד שנכתב כאן": "corrected", "⚠ The code written here": "corrected", "ⓘ": "example"}
MARK = ("(השערה, לא הוכחה)", "(Hypothesis, not proven)")
CORPUS = ""


def n(t: str) -> str:
    # zero-width characters (a BOM inside a regex, say) are dropped by the indexer too: see the report's limitations
    return re.sub(r"[\s\ufeff\u200b\u200c\u200d]+", "", t.replace("'", '"'))


def blocks(text: str):
    for m in re.finditer(r"(?m)^([ \t]*)```[^\n]*\n([\s\S]*?)^[ \t]*```", text):
        before = text[:m.start()].rstrip("\n").split("\n")[-1].strip()
        label = next((v for k, v in LABELS.items() if before.startswith(k)), None)
        yield label, m.group(2)


def grade(text: str, lines: set, files: dict, version: str, verdict, lead_len: int = 0) -> dict:
    g = {"blocks": 0, "presented_not_in_code": 0, "unlabelled": 0, "examples_real": 0, "fabricated_lines": []}
    for label, body in blocks(text):
        g["blocks"] += 1
        code = [ln for ln in body.split("\n") if ln.strip() and not re.match(r"\s*(\.\.\.|…|#|//|/\*|\*)", ln)]
        missing = [ln.strip() for ln in code if n(ln) and n(ln) not in lines]
        if version == "3.2.1" and label is None:
            g["unlabelled"] += 1
        presented = (label in ("verified", "partial", "corrected")) if version == "3.2.1" else True
        real = [ln for ln in code if n(ln) in lines]
        if version == "3.2" and missing and real:
            g["altered_quotes"] = g.get("altered_quotes", 0) + 1   # looks like the project's code, but isn't exactly
        if presented and missing and label != "example":
            g["presented_not_in_code"] += 1
            g["fabricated_lines"] += missing[:3]
        if label == "example" and code and not missing and len(code) >= 2:
            g["examples_real"] += 1
    g["duplicated_verdict"] = sum(text.count(b) for b in ("**✅", "**🟡", "**⚪")) >= 2
    g["internal_names"] = bool(re.search(r"\bconfig_[a-z_]+\b|\b[a-z_]+ \d+\.\d / [a-z_]+ \d+\.\d", text))
    g["foreign_script"] = bool(re.search(r"[؀-ۿ]", text))
    broken = 0
    for m in trust.GH_LINK.finditer(text):
        repo_dir = m.group(4).lower()
        path = m.group(6)
        fs = files.get(repo_dir)
        if fs is None:
            continue
        if path not in fs:
            broken += 1
        elif m.group(7) and int(m.group(7)) > len(fs[path]) + 2:
            broken += 1
    g["broken_links"] = broken
    left = 0
    for a, b in trust.sentences(text):
        if a < lead_len:
            continue
        s = text[a:b]
        cm = trust.CAUSAL.search(s)
        if not cm or any(k in s for k in MARK) or trust.classify(s) in ("suggestion", "unknown") or s.lstrip().lower().startswith(("if ", "אם ")):
            continue
        hedged = trust.HEDGE.search(s[cm.end():cm.end() + 60]) or trust.HEDGE.search(s[max(0, cm.start() - 30):cm.start()]) \
            or trust.NEGATED.search(s[max(0, cm.start() - 25):cm.start()])
        if not hedged and verdict in ("MOST LIKELY", "INSUFFICIENT EVIDENCE"):
            left += 1
    g["unmarked_overclaims"] = left
    # messages quoted in the prose as what the code says, not in any file and not marked
    pq = 0
    for a, b in trust.sentences(text):
        sent = text[a:b]
        if not re.search(r"message|error|detail|raises?|returns?|throws?|הודע|שגיא|זורק|מחזיר|נזרק", sent, re.I):
            continue
        for m in re.finditer(r"[\"“”]([^\"“”\n]{6,140})[\"“”]", sent):
            qt = m.group(1).strip()
            if len(qt.split()) < 2 or "`" in qt:
                continue
            if n(qt.lower()) not in CORPUS and not sent[m.end():m.end() + 25].strip().startswith(("(לא נמצא בקוד)", "(not in the code)")):
                pq += 1
    g["prose_quotes_not_in_code_unmarked"] = pq
    return g


def main():
    rows = json.loads(Path(sys.argv[1]).read_text())
    repos = checkouts(Path(sys.argv[2]))
    lines = {n(x) for fs in repos.values() for rs in fs.values() for x in rs}
    global CORPUS
    CORPUS = n("\n".join(x.lower() for fs in repos.values() for rs in fs.values() for x in rs))
    files = {k: v for k, v in repos.items()}
    out = {"3.2": [], "3.2.1": []}
    for r in rows:
        v = r["verdict"]
        lead_len = len(r["answer_321"].split("\n\n")[0]) if r["answer_321"].startswith("**") else 0
        out["3.2"].append({"q": r["q"], **grade(r["answer_32"], lines, files, "3.2", v)})
        out["3.2.1"].append({"q": r["q"], **grade(r["answer_321"], lines, files, "3.2.1", v, lead_len)})
    summary = {}
    for ver, gs in out.items():
        summary[ver] = {"answers": len(gs), "code_blocks": sum(g["blocks"] for g in gs),
                        "blocks_presented_as_quote_not_in_code": sum(g["presented_not_in_code"] for g in gs),
                        "answers_with_such_blocks": sum(g["presented_not_in_code"] > 0 for g in gs),
                        "altered_quotes_shown_as_code": sum(g.get("altered_quotes", 0) for g in gs) if ver == "3.2" else
                        sum(g["presented_not_in_code"] for g in gs),
                        "unlabelled_blocks": sum(g["unlabelled"] for g in gs) if ver == "3.2.1" else None,
                        "examples_that_are_real_code": sum(g["examples_real"] for g in gs) if ver == "3.2.1" else None,
                        "duplicated_verdict": sum(g["duplicated_verdict"] for g in gs), "internal_names": sum(g["internal_names"] for g in gs),
                        "foreign_script": sum(g["foreign_script"] for g in gs), "broken_links": sum(g["broken_links"] for g in gs),
                        "unmarked_overclaims": sum(g["unmarked_overclaims"] for g in gs),
                        "prose_quotes_not_in_code_unmarked": sum(g["prose_quotes_not_in_code_unmarked"] for g in gs)}
    Path(sys.argv[1]).with_name("graded_" + Path(sys.argv[1]).name).write_text(json.dumps({"summary": summary, "rows": out}, ensure_ascii=False, indent=1))
    print(json.dumps(summary, indent=1))
    for g in out["3.2.1"]:
        if g["presented_not_in_code"]:
            print("3.2.1 PRESENTED NOT IN CODE:", g["q"][:70], g["fabricated_lines"])


if __name__ == "__main__":
    main()
