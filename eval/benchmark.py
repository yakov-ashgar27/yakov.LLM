"""Benchmark: retrieval quality, evidence gathering for engineering questions, and graph accuracy.

    python eval/benchmark.py              # writes eval/benchmark.json, prints a summary

1. Retrieval (4 fixed sets; heldout*.json were never used for tuning): Hit@5, Precision@5,
   Recall@5 and MRR at the file level, with the same search the chat uses.
2. Impact questions ("what breaks if I change X?"): the ground truth is independent of the graph -
   the files that call X, found with a plain-text search (`X(`) in the source. We measure which share
   of those files reach the model's evidence, BEFORE (search only, as the system worked until now)
   and AFTER (search + reasoning layer). Questions are generated from the code with fixed templates,
   so nothing was tuned on them.
3. Cross-project questions: share of the projects the evidence covers.
4. Graph accuracy: for sampled Python functions, the graph's caller files vs the text-search
   callers (precision and recall at the file level).
Answer-level metrics (faithfulness, hallucination) need the live model: see scripts/smoke.py.
"""
from __future__ import annotations

import json
import random
import re
import subprocess
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from yakovllm import intel as intel_mod, reasoning  # noqa: E402
from yakovllm.search import Index, is_test_path  # noqa: E402

SETS = [("dev", "questions.json", False), ("hidden 1", "heldout.json", True),
        ("hidden 2", "heldout2.json", True), ("hidden 3", "heldout3.json", True)]
HEB = re.compile(r"[א-ת]")


def retrieval(ix: Index, questions: list[dict]) -> dict:
    hit5 = rec = prec = mrr = 0.0
    he = [0, 0]
    for q in questions:
        hits = ix.search(q["q"], k=10)
        files = [f'{h.chunk["repo"]}:{h.chunk["path"]}' for h in hits]
        exp = set(q["expect"])
        top5 = files[:5]
        rank = next((i for i, f in enumerate(files, 1) if f in exp), None)
        hit5 += bool(rank and rank <= 5)
        mrr += 1 / rank if rank else 0
        rec += len(exp & set(top5)) / len(exp)
        prec += sum(1 for f in top5 if f in exp) / 5
        if HEB.search(q["q"]):
            he[0] += 1
            he[1] += bool(rank and rank <= 5)
    n = len(questions) or 1
    return {"n": len(questions), "hit5": hit5 / n, "precision5": prec / n, "recall5": rec / n, "mrr": mrr / n,
            "hebrew_hit5": he[1] / he[0] if he[0] else None}


def text_callers(files: dict[str, str], name: str, def_path: str) -> set[str]:
    rx = re.compile(rf"(?<![\w.]){re.escape(name)}\s*\(|\.{re.escape(name)}\s*\(")
    return {p for p, t in files.items() if p != def_path and not is_test_path(p) and p.endswith(".py")
            and rx.search(re.sub(rf"def\s+{re.escape(name)}\b", "", t))}


def repo_files(root: Path) -> dict[str, str]:
    out = {}
    for p in root.rglob("*.py"):
        if any(x in p.parts for x in (".git", "node_modules", ".venv", "venv")):
            continue
        try:
            out[p.relative_to(root).as_posix()] = p.read_text(encoding="utf-8")
        except (UnicodeDecodeError, OSError):
            pass
    return out


def impact_set(it, src_root: Path | None, seed: int = 7, n: int = 24) -> list[dict]:
    """Functions with >= 2 caller files by text search, turned into questions with fixed templates."""
    if not src_root or not src_root.exists():
        return []
    rnd = random.Random(seed)
    g = it.graph
    roots = {p.name.lower(): p for p in src_root.iterdir() if p.is_dir()}
    cands = []
    counts: dict[tuple[str, str], int] = {}
    for nd in g.nodes:
        if nd["t"] in ("function", "method"):
            k = (nd["repo"], nd["n"].split(".")[-1])
            counts[k] = counts.get(k, 0) + 1
    cache: dict[str, dict] = {}
    for nd in g.nodes:
        name = nd["n"].split(".")[-1]
        if nd["t"] not in ("function", "method") or len(name) < 7 or name.startswith("_") or counts[(nd["repo"], name)] != 1 \
                or not nd["p"].endswith(".py") or is_test_path(nd["p"]) or nd["repo"] not in roots:
            continue
        files = cache.setdefault(nd["repo"], repo_files(roots[nd["repo"]]))
        truth = text_callers(files, name, nd["p"])
        if len(truth) >= 2:
            cands.append({"repo": nd["repo"], "name": nd["n"], "path": nd["p"], "truth": sorted(truth)})
    rnd.shuffle(cands)
    templates = ["What breaks if I change {n}?", "מה יושפע אם אשנה את {n}?", "If we change {n}, which parts are affected?",
                 "מי קורא ל-{n} ומה יישבר אם נשנה אותה?"]
    return [{**c, "q": templates[i % len(templates)].format(n=c["name"])} for i, c in enumerate(cands[:n])]


def evidence_files(ix: Index, it, q: str, with_reasoning: bool) -> tuple[set[str], set[str]]:
    """Files and projects that reach the model, as the chat assembles them."""
    hits = ix.answer_context(q, k=8)
    files = {f'{h.chunk["repo"]}:{h.chunk["path"]}' for h in hits}
    projects = {h.chunk["repo"] for h in hits}
    if with_reasoning:
        scope = ix.detect(q)[:4]
        plan = reasoning.understand(q, it, scope)
        if plan.level != "simple":
            analysis, more, _ = reasoning.gather(plan, q, ix, it, scope, ix.kb.get("owner", "").lower())
            files |= {f'{h.chunk["repo"]}:{h.chunk["path"]}' for h in more[:6]}
            projects |= {h.chunk["repo"] for h in more[:6]}
            for a in analysis:  # file paths the analysis names with evidence (path:line)
                for m in re.finditer(r"([\w./-]+\.(?:py|tsx?|jsx?)):\d+", a["text"]):
                    files.add(f'{a["repo"]}:{m.group(1)}')
                for k in it.data.get("metrics", {}):
                    if re.search(rf"\b{re.escape(k)}\b", a["text"]):
                        projects.add(k)
    return files, projects


CROSS = ["Which of my projects is closest to production?", "אילו בעיות חוזרות אצלי בכמה פרויקטים?",
         "Which components could be reused across my projects?", "באיזה פרויקט יש את הארכיטקטורה הטובה ביותר?",
         "Find the three most important engineering problems across all my projects.", "מה החוזקות ההנדסיות המשותפות לכל הפרויקטים?"]


def graph_accuracy(it, src_root: Path | None, seed: int = 11, n: int = 120) -> dict | None:
    if not src_root or not src_root.exists():
        return None
    g = it.graph
    roots = {p.name.lower(): p for p in src_root.iterdir() if p.is_dir()}
    rnd = random.Random(seed)
    pool = [i for i, nd in enumerate(g.nodes) if nd["t"] in ("function",) and nd["p"].endswith(".py")
            and not is_test_path(nd["p"]) and len(nd["n"]) >= 6 and nd["repo"] in roots]
    rnd.shuffle(pool)
    tp = fp = fn = 0
    used = 0
    cache: dict[str, dict] = {}
    for i in pool:
        nd = g.nodes[i]
        name = nd["n"]
        files = cache.setdefault(nd["repo"], repo_files(roots[nd["repo"]]))
        if sum(1 for t in files.values() if re.search(rf"def\s+{re.escape(name)}\b", t)) != 1:
            continue  # same name defined twice: text search can't tell them apart either
        truth = text_callers(files, name, nd["p"])
        found = {e[3] for e in g.inc[i] if e[2] == "calls" and e[3] != nd["p"] and not is_test_path(e[3])}
        tp += len(truth & found)
        fp += len(found - truth)
        fn += len(truth - found)
        used += 1
        if used >= n:
            break
    return {"sampled": used, "precision": tp / (tp + fp) if tp + fp else 1.0, "recall": tp / (tp + fn) if tp + fn else 1.0}


def main() -> None:
    src = Path(sys.argv[1]) if len(sys.argv) > 1 else None   # local checkouts of the projects (for ground truth)
    t0 = time.time()
    ix = Index.load(ROOT / "data" / "kb.json")
    it = intel_mod.Intel.load(ROOT / "data" / "intel.json")
    out = {"measured_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()), "sets": []}
    try:
        out["commit"] = subprocess.run(["git", "rev-parse", "--short", "HEAD"], cwd=ROOT, capture_output=True, text=True).stdout.strip()
    except OSError:
        pass
    for name, f, hidden in SETS:
        qs = json.loads((ROOT / "eval" / f).read_text(encoding="utf-8"))
        out["sets"].append({"name": name, "hidden": hidden, **retrieval(ix, qs)})

    imp = impact_set(it, src)
    if imp:
        res = {"before": [], "after": []}
        for q in imp:
            for mode in ("before", "after"):
                files, _ = evidence_files(ix, it, q["q"], mode == "after")
                truth = {f'{q["repo"]}:{p}' for p in q["truth"]}
                res[mode].append(len(truth & files) / len(truth))
        out["impact"] = {"questions": len(imp), "caller_recall_before": sum(res["before"]) / len(imp),
                         "caller_recall_after": sum(res["after"]) / len(imp),
                         "examples": [{k: q[k] for k in ("q", "repo", "truth")} for q in imp[:5]]}
    total = len(it.data.get("metrics", {})) or len(ix.repos)
    cov = {"before": [], "after": []}
    for q in CROSS:
        for mode in ("before", "after"):
            _, projects = evidence_files(ix, it, q, mode == "after")
            cov[mode].append(len(projects & set(ix.repos)) / total)
    out["cross_project"] = {"questions": len(CROSS), "project_coverage_before": sum(cov["before"]) / len(CROSS),
                            "project_coverage_after": sum(cov["after"]) / len(CROSS)}
    ga = graph_accuracy(it, src)
    if ga:
        out["graph"] = ga
    out["seconds"] = round(time.time() - t0, 1)
    (ROOT / "eval" / "benchmark.json").write_text(json.dumps(out, ensure_ascii=False, indent=1), encoding="utf-8")
    for s in out["sets"]:
        print(f"{s['name']:9} Hit@5 {s['hit5']:.0%}  P@5 {s['precision5']:.2f}  R@5 {s['recall5']:.0%}  MRR {s['mrr']:.2f}")
    if "impact" in out:
        i = out["impact"]
        print(f"impact    caller-file recall {i['caller_recall_before']:.0%} -> {i['caller_recall_after']:.0%} ({i['questions']} questions)")
    c = out["cross_project"]
    print(f"cross     project coverage {c['project_coverage_before']:.0%} -> {c['project_coverage_after']:.0%}")
    if ga:
        print(f"graph     calls precision {ga['precision']:.0%} recall {ga['recall']:.0%} ({ga['sampled']} functions)")


if __name__ == "__main__":
    main()
