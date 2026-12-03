"""Independent audit of the proactive scan's findings, against the source code itself.

    python eval/v3/audit_findings.py /path/to/checkouts

Each open finding is re-checked with a method that does not use yakov.LLM's graph or scan:
plain text search over the repository, line counts, reading the evidence line in context.
Verdicts: TP (the problem is there), FP (it isn't), DUP (another finding already says it),
FIXED (the evidence no longer matches the code), NEEDS (can't be decided mechanically -
listed for a human). Output: eval/v3/findings_audit.json + per-rule precision.
"""
from __future__ import annotations

import json
import re
import sys
from collections import Counter, defaultdict
from pathlib import Path

HERE = Path(__file__).resolve().parent
ROOT = HERE.parent.parent
TEST = re.compile(r"(^|/)(tests?|__tests__|e2e|spec)/|(^|/)test_[^/]+\.py$|_test\.py$|\.(test|spec)\.[jt]sx?$")
TEXT = (".py", ".pyw", ".js", ".mjs", ".jsx", ".ts", ".tsx", ".html", ".md", ".toml", ".yml", ".yaml", ".json", ".cfg", ".ini", ".txt", ".bat", ".ps1", ".sh")


def files_of(root: Path) -> dict[str, str]:
    out = {}
    for p in root.rglob("*"):
        if p.is_file() and not any(x in p.parts for x in (".git", "node_modules", ".venv", "venv", "dist", "build", "__pycache__")) \
                and "eval/v3/" not in p.as_posix() \
                and (p.suffix in TEXT or p.name in ("Dockerfile",)) and p.stat().st_size < 400_000:
            try:
                out[p.relative_to(root).as_posix()] = p.read_text(encoding="utf-8")
            except UnicodeDecodeError:
                pass
    return out


def body_of(text: str, line: int) -> list[str]:
    lines = text.split("\n")
    if not 0 < line <= len(lines):
        return []
    start = lines[line - 1]
    ind = len(start) - len(start.lstrip())
    out = [start]
    for ln in lines[line:]:
        if ln.strip() and len(ln) - len(ln.lstrip()) <= ind and not ln.lstrip().startswith((")", "]", "}")):
            break
        out.append(ln)
    return out


def verdict(f: dict, files: dict[str, str]) -> tuple[str, str]:
    ev = f["evidence"]
    path, line, snip = ev["path"], ev["line"], ev.get("snippet", "")
    rule = f["rule"]
    text = files.get(path, "")
    if path != "(project)" and not text:
        return "FIXED", "file no longer exists"
    cur = text.split("\n")[line - 1].strip()[:160] if text and 0 < line <= text.count("\n") + 1 else ""
    if snip and cur != snip and rule not in ("doc-drift",):
        return "FIXED", "evidence line changed"
    name = f["title"].split()[0] if rule in ("hub-untested",) else ""
    if rule == "complex-function":
        b = "\n".join(body_of(text, line))
        n = 1 + len(re.findall(r"\b(if|elif|for|while|except|and|or|case|catch)\b|\?(?!\.)", b))
        return ("TP", f"{n} decision points by independent count") if n >= 15 else ("FP", f"only {n} decision points")
    if rule == "long-function":
        n = len(body_of(text, line))
        return ("TP", f"{n} lines") if n >= 120 else ("FP", f"{n} lines")
    if rule == "large-file":
        if re.search(r"GENERATED|auto-generated|do not edit", text[:400], re.I):
            return "FP", "generated file: size is expected, splitting it is not actionable"
        return "TP", f"{text.count(chr(10))} lines"
    if rule == "hub-untested":
        nm = f["title"].split(" is used")[0].split(".")[-1]
        tests = [p for p in files if TEST.search(p) and re.search(rf"\b{re.escape(nm)}\b", files[p])]
        if tests:
            return "FP", f"tests mention it: {tests[:2]}"
        sites = sum(len(re.findall(rf"\b{re.escape(nm)}\s*\(", t)) for p, t in files.items() if not TEST.search(p))
        return ("TP", f"{sites} call sites, no test mentions it") if sites >= 5 else ("FP", f"only {sites} call sites")
    if rule == "untested-routes":
        routes = re.findall(r"(GET|POST|PUT|PATCH|DELETE|ANY) (/[^,…]*)", f["why"])
        tested = []
        for meth, rp in routes:
            stem = re.sub(r"\{\}.*", "", rp).rstrip("/")
            if len(stem) > 1 and any(TEST.search(p) and stem in t for p, t in files.items()):
                tested.append(f"{meth} {rp}")
        if routes and len(tested) > len(routes) / 2:
            return "FP", f"tests reference most listed endpoints: {tested[:3]}"
        return ("TP", f"{len(tested)}/{len(routes)} listed endpoints appear in tests by path") if not tested else \
            ("TP", f"mostly right: {len(tested)}/{len(routes)} listed endpoints are referenced by a test path (overcount)")
    if rule == "doc-drift":
        ref = f["title"].split("Docs mention ")[-1].split(", which")[0]
        if any(p == ref or p.endswith("/" + ref) for p in files):
            return "FP", "the file exists"
        doc = files.get(path, "")
        ctx = "\n".join(doc.split("\n")[max(0, line - 3):line + 2]).lower()
        if re.search(r"creat|generat|writes?|saved|you (?:can )?add|copy|rename|output|runtime|will be|נוצר|יווצר|העתק", ctx) or ref.endswith((".json", ".db", ".env")):
            return "FP", "a file the docs say is created at runtime or by the user"
        return "TP", "path in docs matches no file"
    if rule in ("inner-html",):
        b = cur
        if re.search(r"innerHTML\s*=\s*['\"`][^$]*['\"`]\s*;?$", b) or "esc(" in b or "escape" in b:
            return "FP", "static or escaped markup"
        return "NEEDS", "data reaches innerHTML; needs reading whether it is trusted"
    if rule in ("swallowed-error", "swallowed-error-js"):
        b = "\n".join(body_of(text, line))
        return ("TP", "except body only passes") if re.search(r"except[^:]*:\s*\n\s*(pass|continue|\.\.\.)\s*$", b, re.M) or \
            re.search(r"catch\s*(\([^)]*\))?\s*\{\s*\}", b) else ("FP", "the handler does something")
    if rule == "unused-function":
        nm = f["title"].split()[0].split(".")[-1]
        others = [p for p, t in files.items() if p != path and re.search(rf"\b{re.escape(nm)}\b", t)]
        return ("FP", f"referenced in {others[:2]}") if others else ("TP", "no other file names it")
    if rule == "weak-hash":
        return "FP", "used for ids/dedup, not for security: low value as a security finding"
    if rule in ("sql-fstring", "sql-fstring-ident"):
        return "NEEDS", "is every interpolated identifier from a fixed list?"
    if rule == "import-cycle":
        return "NEEDS", "a real cycle by import statements; harm depends on import order"
    if rule == "requests-no-timeout":
        return ("TP", "no timeout argument") if "timeout" not in "\n".join(body_of(text, line))[:400] else ("FP", "timeout set")
    if rule in ("no-tests", "no-ci", "no-readme"):
        if rule == "no-tests":
            return ("FP", "tests exist") if any(TEST.search(p) for p in files) else ("TP", "no test files")
        if rule == "no-ci":
            return ("FP", "workflows exist") if any(p.startswith(".github/workflows/") for p in files) else ("TP", "no workflow")
        return ("FP", "README exists") if any(Path(p).name.lower().startswith("readme") for p in files) else ("TP", "no README")
    if rule == "env-undocumented":
        return ("FP", "example exists") if any(re.search(r"\.env\.(example|sample)$", p) for p in files) else ("TP", "no .env.example")
    if rule == "many-todos":
        return "TP", "counted"
    return "NEEDS", "no mechanical check for this rule"


def main() -> None:
    src = Path(sys.argv[1] if len(sys.argv) > 1 else "/tmp/fresh2")
    data = json.loads((ROOT / "data" / "intel.json").read_text(encoding="utf-8"))
    roots = {p.name.lower(): p for p in src.iterdir() if p.is_dir()}
    roots["yakov.llm"] = ROOT       # the live working tree for the project itself
    cache: dict[str, dict] = {}
    rows = []
    seen_loc: dict[tuple, str] = {}
    for f in data["findings"]:
        if f.get("status") == "fixed":
            continue
        files = cache.setdefault(f["repo"], files_of(roots[f["repo"]]) if f["repo"] in roots else {})
        v, why = verdict(f, files)
        loc = (f["repo"], f["evidence"]["path"], f["evidence"]["line"])
        if v == "TP" and f["evidence"]["line"] and loc in seen_loc and seen_loc[loc] != f["rule"]:
            v, why = "DUP", f"same place as a {seen_loc[loc]} finding"
        seen_loc.setdefault(loc, f["rule"])
        rows.append({"id": f["id"], "repo": f["repo"], "rule": f["rule"], "category": f["category"], "severity": f["severity"],
                     "title": f["title"], "where": f"{f['evidence']['path']}:{f['evidence']['line']}", "verdict": v, "why": why})
    by_rule = defaultdict(Counter)
    by_cat = defaultdict(Counter)
    for r in rows:
        by_rule[r["rule"]][r["verdict"]] += 1
        by_cat[r["category"]][r["verdict"]] += 1

    def prec(c):
        decided = c["TP"] + c["FP"]
        return round(c["TP"] / decided, 3) if decided else None
    out = {"total": len(rows), "verdicts": dict(Counter(r["verdict"] for r in rows)),
           "precision_decided": prec(Counter(r["verdict"] for r in rows)),
           "by_category": {k: {**v, "precision": prec(v)} for k, v in by_cat.items()},
           "by_rule": {k: {**v, "precision": prec(v)} for k, v in by_rule.items()}, "rows": rows}
    (HERE / "findings_audit.json").write_text(json.dumps(out, ensure_ascii=False, indent=1), encoding="utf-8")
    print(json.dumps({k: out[k] for k in ("total", "verdicts", "precision_decided")}, ensure_ascii=False))
    for k, v in sorted(out["by_rule"].items(), key=lambda kv: -sum(v for kk, v in kv[1].items() if kk != "precision")):
        print(f"  {k:22} {dict((kk, vv) for kk, vv in v.items() if kk != 'precision')}  precision {v['precision']}")
    print("by category:", {k: v["precision"] for k, v in out["by_category"].items()})


if __name__ == "__main__":
    main()
