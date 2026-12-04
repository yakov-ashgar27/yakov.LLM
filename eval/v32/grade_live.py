"""Grade live answers (production, real model) on content, against the code itself.

    python eval/v32/grade_live.py LOG QUESTIONS.json CHECKOUTS_DIR KB.json [--tag NAME]

Independent of the server's own checks (they are reported, not trusted):
  hallucinated_names  backticked code names / file paths that occur in no checkout
  bad_line_refs       `file:N` / "line N" references whose line (+-2) doesn't hold what the sentence names
  source_lines_ok     every quoted source excerpt matches the file at its stated lines (links are right)
  unmarked_overclaims causes stated as fact under an unproven verdict, still unmarked in the final text
  lead_ok             (3.2) the first line states the verdict's certainty
  truth_hit           expected files among the sources
  origin_ok           (error-message questions) the investigation's origin = the file that raises it
"""
from __future__ import annotations

import json
import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))
from yakovllm import trust  # noqa: E402
from yakovllm.search import Index  # noqa: E402

CODE_EXT = (".py", ".pyw", ".ts", ".tsx", ".js", ".jsx", ".mjs", ".sql", ".yml", ".yaml", ".toml", ".json", ".md", ".html", ".css", ".sh", ".cfg", ".ini", ".txt")
MARK = ("(השערה, לא הוכחה)", "(Hypothesis, not proven)")


def load_log(path: str) -> list[dict]:
    out = []
    for line in open(path, encoding="utf-8"):
        if "RESULT " not in line:
            continue
        s = line[line.index("RESULT ") + 7:].strip()
        for attempt in (s, s.replace('***"', '***\\"'), re.sub(r'(?<!\\)\*\*\*', "x", s)):
            try:
                out.append(json.loads(attempt))
                break
            except json.JSONDecodeError:
                continue
    return out


def checkouts(root: Path) -> dict[str, dict[str, list[str]]]:
    repos = {}
    for d in root.iterdir():
        if not d.is_dir():
            continue
        files = {}
        for p in d.rglob("*"):
            rel = p.relative_to(d).as_posix()
            if p.is_file() and not re.search(r"(^|/)(\.git|node_modules|dist|build|\.venv)/", rel) and (p.suffix in CODE_EXT or p.name in ("Dockerfile", ".env.example", ".env.sample", "nginx.conf")):
                try:
                    files[rel] = p.read_text(encoding="utf-8", errors="replace").split("\n")
                except OSError:
                    pass
        repos[d.name.lower()] = files
    return repos


def _norm(t: str) -> str:
    return re.sub(r"\s+", " ", t.replace("'", '"').strip()).rstrip(",;")


code_norm = ""


def grade(r: dict, q: dict | None, repos: dict, blob: str, in_corpus, lines_norm: set) -> dict:
    g = {"i": r.get("i"), "q": r["q"], "cat": r.get("cat"), "error": r.get("error"), "seconds": r.get("seconds")}
    rc = ((r.get("reasoning") or {}).get("rootcause")) or {}
    v = rc.get("verdict")
    g["verdict"] = v
    answer = r.get("answer") or ""
    final = ((r.get("verify") or {}).get("revised")) or answer
    g["revised"] = final != answer
    g["chars"] = len(final)
    lead = ""
    if v and answer.startswith("**") and any(b in answer[:12] for b in ("✅", "🟡", "⚪")):
        lead = answer[:answer.find("\n\n", answer.find("\n\n") + 1) + 2] if "\n\n" in answer else answer
        badge = answer[:12]
        g["lead_ok"] = ("✅" in badge) == (v == "PROVEN ORIGIN") and ("🟡" in badge) == (v == "MOST LIKELY") and ("⚪" in badge) == (v not in ("PROVEN ORIGIN", "MOST LIKELY"))
    elif v:
        g["lead_ok"] = False
    # names that exist nowhere
    names = set()
    for t in re.findall(r"`([^`\n]{3,100})`", final):
        t = t.strip()
        if re.fullmatch(r"[\w./-]+\.(?:py|tsx?|jsx?|mjs|sql|ya?ml|toml|json|md)(?::\d+(?:-\d+)?)?", t):
            names.add(("file", t.split(":")[0]))
        elif re.fullmatch(r"[A-Za-z_][\w.]*\(?\)?", t) and (re.search(r"_", t) or re.search(r"[a-z][A-Z]", t)) and len(t) >= 4:
            names.add(("name", t.rstrip("()").split(".")[-1]))
    halluc = []
    for kind, n in names:
        if kind == "file":   # a path that is neither a file nor written anywhere in the code (config defaults are strings)
            if not any(f == n or f.endswith("/" + n) for files in repos.values() for f in files) and n not in blob:
                halluc.append(n)
        elif n not in blob:
            halluc.append(n)
    g["hallucinated_names"] = halluc
    # code shown in the answer: every substantive line must exist in some file (else it was made up)
    fab, shown = [], 0
    for block in re.findall(r"```[\w+-]*\n([\s\S]*?)```", final):
        for ln in block.split("\n"):
            t = re.sub(r"\s+", " ", ln.strip())
            if len(t) < 12 or t.startswith(("#", "//", "...", "…", "$", ">")) or t in ("```",) or re.fullmatch(r"[\w-]+:.*", t) and " " not in t[:20] and False:
                continue
            if t.startswith(("curl ", "export ", "python ", "npm ", "docker ", "git ", "pip ", "VITE_", "DATABASE_URL=")) or re.fullmatch(r"[A-Z_]+=.*", t):
                continue   # commands / env examples the answer suggests, not quoted code
            if re.search(r"-->|\*\*\*|^[*-] |^for: ", t):
                continue   # diagrams, log-masked text (GitHub masks secrets as ***), quoted analysis lines
            shown += 1
            n = _norm(t)
            if n not in lines_norm and n.rstrip(",;:") not in code_norm:
                fab.append(t[:100])
    g["code_lines_shown"], g["code_lines_not_in_repo"] = shown, fab
    # line references
    bad = []
    for m in re.finditer(r"`?([\w./-]+\.(?:py|tsx?|jsx?|mjs|ya?ml|toml))`?\s*(?::|,?\s*(?:line|lines|שורה|שורות|בשורה|בשורות)\s*)(\d{1,5})", final):
        name, n = m.group(1), int(m.group(2))
        cand = [(rk, f) for rk, files in repos.items() for f in files if f == name or f.endswith("/" + name)]
        if not cand:
            continue
        sent = final[max(0, m.start() - 250): m.end() + 250]
        words = {w for w in re.findall(r"[A-Za-z_][\w]{3,}", sent)} - {"line", "lines", "file", "that", "this", "with", "from", "when", "raise", "error", "self"}
        quoted = re.findall(r'"([^"\n]{8,80})"', sent)
        ok = False
        for rk, f in cand:
            rows = repos[rk][f]
            win = "\n".join(rows[max(0, n - 3): n + 2])
            if any(w in win for w in words) or any(x[:25] in win for x in quoted) or not words:
                ok = True
        if not ok:
            bad.append(f"{name}:{n}")
    g["bad_line_refs"] = bad
    # quoted sources match the files at their lines
    src_bad = 0
    src_n = 0
    for s in r.get("sources") or []:
        if s.get("kind") in ("analysis", "history", "doc", "page", "upload", "symbol", "repo", "readme", "file") or not s.get("start") or not s.get("text"):
            continue
        files = repos.get(s["repo"]) or {}
        rows = files.get(s["path"])
        if rows is None:
            continue
        src_n += 1
        first = [x for x in s["text"].split("\n")[:3]]
        have = rows[s["start"] - 1: s["start"] + 2]
        if [x.rstrip() for x in first] != [x.rstrip() for x in have][:len(first)]:
            src_bad += 1
    g["sources_checked"], g["sources_misaligned"] = src_n, src_bad
    # overclaims left unmarked
    left = 0
    for a, b in trust.sentences(final):
        if a < len(lead):
            continue
        s = final[a:b]
        cm = trust.CAUSAL.search(s)
        if not cm or any(m in s for m in MARK) or trust.classify(s) in ("suggestion", "unknown") or s.lstrip().lower().startswith(("if ", "אם ")):
            continue
        hedged = trust.HEDGE.search(s[cm.end():cm.end() + 60]) or trust.HEDGE.search(s[max(0, cm.start() - 30):cm.start()])
        if not hedged and v in ("MOST LIKELY", "INSUFFICIENT EVIDENCE", "INSUFFICIENT EVIDENCE to name one cause"):
            left += 1
    g["unmarked_overclaims"] = left
    tr = trust.review(final, rc or None, r.get("sources") or [], start=len(lead), in_corpus=in_corpus)
    g["review"] = {k: tr["stats"][k] for k in ("sentences", "fact", "hypothesis", "suggestion", "unknown", "unsupported", "claimed_run", "unknown_names")}
    g["server_warnings"] = (r.get("verify") or {}).get("warnings")
    if q:
        truth = [t for t in q.get("truth") or [] if t != "(none)"]
        got = {s["path"] for s in r.get("sources") or [] if s.get("repo") == q.get("repo")}
        for s in r.get("sources") or []:
            if s.get("kind") == "analysis":
                got |= set(re.findall(r"([\w./-]+\.(?:py|tsx?|jsx?|mjs|ya?ml|toml|json)):\d+", s.get("text", "")))
        if truth:
            g["truth_hit"] = any(t in got for t in truth)
        if q.get("message") and truth:
            od = rc.get("origin_detail") or {}
            org = [od.get("path")] + [o.rsplit(":", 2)[1] for o in rc.get("origin") or [] if o.count(":") >= 2]
            g["origin_ok"] = any(p in truth for p in org if p)
    return g


def main():
    log, qfile, root, kbp = sys.argv[1:5]
    tag = sys.argv[sys.argv.index("--tag") + 1] if "--tag" in sys.argv else Path(log).stem
    rows = load_log(log)
    qs = {q["q"]: q for q in json.loads(Path(qfile).read_text())}
    repos = checkouts(Path(root))
    blob = "\n".join("\n".join(rows_) for files in repos.values() for rows_ in files.values())
    ix = Index(json.loads(Path(kbp).read_text()))
    in_corpus = lambda n: n.lower() in ix.postings   # noqa: E731
    global code_norm
    lines_norm = {_norm(x) for files in repos.values() for rows_ in files.values() for x in rows_}
    code_norm = "\n".join(lines_norm)
    graded = [grade(r, qs.get(r["q"]), repos, blob, in_corpus, lines_norm) for r in rows]
    n = len(graded)
    ok = [g for g in graded if not g["error"] and g["chars"] > 0]

    def rate(k):
        xs = [g[k] for g in ok if k in g]
        return f"{sum(bool(x) for x in xs)}/{len(xs)}" if xs else None
    summary = {"answers": n, "errors": n - len(ok),
               "with_hallucinated_names": f'{sum(bool(g["hallucinated_names"]) for g in ok)}/{len(ok)}',
               "hallucinated_names": sorted({x for g in ok for x in g["hallucinated_names"]}),
               "with_bad_line_refs": f'{sum(bool(g["bad_line_refs"]) for g in ok)}/{len(ok)}',
               "bad_line_refs": [x for g in ok for x in g["bad_line_refs"]],
               "sources_misaligned": f'{sum(g["sources_misaligned"] for g in ok)}/{sum(g["sources_checked"] for g in ok)}',
               "with_unmarked_overclaims": f'{sum(g["unmarked_overclaims"] > 0 for g in ok)}/{sum(1 for g in ok if g["verdict"])}',
               "answers_with_made_up_code_lines": f'{sum(bool(g["code_lines_not_in_repo"]) for g in ok)}/{sum(1 for g in ok if g["code_lines_shown"])}',
               "code_lines_not_in_repo": f'{sum(len(g["code_lines_not_in_repo"]) for g in ok)}/{sum(g["code_lines_shown"] for g in ok)}',
               "revised_by_guard": f'{sum(g["revised"] for g in ok)}/{len(ok)}',
               "lead_ok": rate("lead_ok"), "truth_hit": rate("truth_hit"), "origin_ok": rate("origin_ok"),
               "median_seconds": sorted(g["seconds"] for g in ok)[len(ok) // 2] if ok else None}
    out = {"tag": tag, "summary": summary, "rows": graded}
    (ROOT / "eval" / "v32" / f"live_graded_{tag}.json").write_text(json.dumps(out, ensure_ascii=False, indent=1))
    print(json.dumps(summary, ensure_ascii=False, indent=1))


if __name__ == "__main__":
    main()
