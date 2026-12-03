"""Proactive scan: problems and opportunities found in the code without anyone asking.

Every finding is deterministic (no model call), has a stable id (rule + project + file + symbol,
not the line, so moving code doesn't make it "new"), a severity, a confidence, the evidence
(file, line, a short snippet), an explanation, the possible impact and a suggested fix.

``merge`` compares a new scan with the previous one: a finding seen before keeps its first-seen
date; one that disappeared is marked fixed; one whose evidence moved is marked changed.
Findings are recommendations to check: nothing here changes or deletes code.
"""
from __future__ import annotations

import ast
import hashlib
import re
import time
from collections import Counter, defaultdict
from pathlib import Path

from . import facts, graph as G

SEV = ["critical", "high", "medium", "low", "info"]
TEST_FILE = facts.TEST_FILE


def _fid(rule: str, repo: str, path: str, key: str) -> str:
    return "F-" + hashlib.sha1(f"{rule}|{repo}|{path}|{key}".encode()).hexdigest()[:8]


def _snip(text: str, line: int) -> str:
    lines = text.split("\n")
    return lines[line - 1].strip()[:160] if 0 < line <= len(lines) else ""


class Scan:
    def __init__(self, repo: str, files: dict[str, str]):
        self.repo, self.files = repo, files
        self.items: list[dict] = []

    def add(self, rule: str, category: str, severity: str, path: str, line: int, key: str, title: str,
            why: str, impact: str, fix: str, conf: float) -> None:
        self.items.append({"id": _fid(rule, self.repo, path, key), "rule": rule, "repo": self.repo,
                           "category": category, "severity": severity, "title": title,
                           "evidence": {"path": path, "line": line, "snippet": _snip(self.files.get(path, ""), line)},
                           "why": why, "impact": impact, "fix": fix, "confidence": conf})


# ---------------------------------------------------------------- security (line rules)
SEC_RULES = [
    # rule, extensions, regex, severity, title, why, impact, fix, confidence
    ("eval-exec", (".py",), r"(?<![\w.])(eval|exec)\(", "high", "eval/exec on dynamic input",
     "eval/exec runs any code it receives.", "If the input can come from a user, this is remote code execution.",
     "Use ast.literal_eval or explicit parsing.", 0.6),
    ("js-eval", (".js", ".ts", ".tsx", ".jsx"), r"(?<![\w.])(eval\(|new Function\()", "high", "eval / new Function in JavaScript",
     "Builds and runs code from a string.", "Code injection if the string contains user data.", "Avoid dynamic code; parse data instead.", 0.6),
    ("shell-true", (".py",), r"subprocess\.\w+\([^)]*shell\s*=\s*True", "high", "subprocess with shell=True",
     "The command line is interpreted by a shell.", "Command injection if any part comes from input.",
     "Pass a list of arguments without shell=True.", 0.75),
    ("os-system", (".py",), r"\bos\.system\(", "medium", "os.system call", "Runs a shell command.",
     "Command injection if the string contains input; no error handling.", "Use subprocess.run([...], check=True).", 0.6),
    ("pickle", (".py",), r"\bpickle\.loads?\(", "medium", "pickle deserialisation",
     "Unpickling runs code embedded in the data.", "Remote code execution if the data isn't trusted.", "Use JSON for untrusted data.", 0.55),
    ("yaml-load", (".py",), r"\byaml\.load\((?![^)]*SafeLoader)", "medium", "yaml.load without SafeLoader",
     "Full YAML loading can build arbitrary objects.", "Code execution from a crafted file.", "Use yaml.safe_load.", 0.7),
    ("sql-fstring", (".py",), r"""(?:execute|text)\(\s*f["'][^"']*\b(SELECT|INSERT|UPDATE|DELETE)\b[^"']*\{""", "high",
     "SQL built with an f-string", "Values are pasted into the SQL text.", "SQL injection if a value comes from the user.",
     "Use bound parameters (:name / ?).", 0.7),
    ("sql-concat-js", (".js", ".ts"), r"""(query|execute|prepare)\(\s*`[^`]*\b(SELECT|INSERT|UPDATE|DELETE)\b[^`]*\$\{""", "high",
     "SQL built with a template string", "Values are pasted into the SQL text.", "SQL injection.", "Use placeholders.", 0.65),
    ("verify-false", (".py",), r"verify\s*=\s*False", "medium", "TLS verification disabled",
     "HTTPS certificates are not checked.", "Man-in-the-middle can read or change traffic.", "Remove verify=False.", 0.8),
    ("cors-any", (".py", ".js", ".ts"), r"""allow_origins\s*=\s*\[\s*["']\*["']|origin\s*:\s*["']\*["']|Access-Control-Allow-Origin["']?\s*[,:]\s*["']\*""",
     "medium", "CORS open to every origin", "Any website can call this API from a browser.",
     "With cookies or tokens in the browser, other sites can act for the user.", "List the allowed origins.", 0.7),
    ("debug-true", (".py",), r"^\s*(DEBUG|debug)\s*=\s*True\b|app\.run\([^)]*debug\s*=\s*True", "medium", "Debug mode on",
     "Debug mode shows stack traces and sometimes a code console.", "Information disclosure in production.", "Read it from an env var, off by default.", 0.6),
    ("inner-html", (".js", ".ts", ".tsx", ".jsx"), r"\.innerHTML\s*[+]?=\s*(?![`'\"]\s*[`'\"]?;?$)[^;]*\$\{|dangerouslySetInnerHTML",
     "medium", "HTML built from data (innerHTML)", "Data is inserted as HTML.", "Cross-site scripting if the data isn't escaped.",
     "Escape the values or use textContent / a sanitizer.", 0.45),
    ("weak-hash", (".py", ".js", ".ts"), r"\b(md5|sha1)\b\s*\(|hashlib\.(md5|sha1)\(|createHash\(\s*['\"](md5|sha1)", "low",
     "Weak hash function", "MD5/SHA-1 are broken for security uses.", "Weak if used for passwords or signatures.",
     "Use SHA-256, or bcrypt/argon2 for passwords.", 0.4),
    ("default-secret", (".py", ".js", ".ts"), r"""(SECRET|JWT|TOKEN|PASSWORD)[A-Z_]*\s*[=:]\s*(?:os\.(?:environ\.get|getenv)\([^,]+,\s*)?["'](change[-_ ]?me|secret|dev[-_]?secret|password|123456|supersecret)[^"']*["']""",
     "high", "Default secret in code", "A known default secret is used when the env var is missing.",
     "Anyone can forge tokens if the default reaches production.", "Fail at startup when the secret isn't set.", 0.65),
    ("requests-no-timeout", (".py",), r"\brequests\.(get|post|put|patch|delete)\(", "low",
     "HTTP request without a timeout", "requests waits forever by default.", "A slow server can hang this worker.", "Pass timeout=...", 0.7),
]


def _in_string(text: str, pos: int) -> bool:
    """True when pos sits inside a quoted string on its line (a rule definition, a message)."""
    line_start = text.rfind("\n", 0, pos) + 1
    before = text[line_start:pos]
    return before.count('"') % 2 == 1 or before.count("'") % 2 == 1 or before.count("`") % 2 == 1


def _statement(text: str, pos: int, max_lines: int = 14) -> str:
    """The statement that starts at pos: up to the closing parenthesis / semicolon, a few lines at most."""
    end = pos
    depth = 0
    for i in range(pos, min(len(text), pos + 2500)):
        ch = text[i]
        if ch in "([{":
            depth += 1
        elif ch in ")]}":
            depth -= 1
            if depth < 0:
                end = i
                break
        elif ch == ";" and depth <= 0:
            end = i
            break
        end = i
    chunk = text[pos:end + 1]
    return "\n".join(chunk.split("\n")[:max_lines])


def _around(text: str, pos: int, n: int = 3) -> str:
    lines = text.split("\n")
    i = text.count("\n", 0, pos)
    return "\n".join(lines[max(0, i - n):i + n + 1])


def security(sc: Scan) -> None:
    for rel, text in sc.files.items():
        ext = Path(rel).suffix.lower()
        if TEST_FILE.search(rel) or "/vendor/" in rel or rel.endswith(".min.js"):
            continue
        for rule, exts, rx, sev, title, why, impact, fix, conf in SEC_RULES:
            if ext not in exts:
                continue
            for m in re.finditer(rx, text, re.M | re.I if rule in ("cors-any",) else re.M):
                line = text.count("\n", 0, m.start()) + 1
                ln = _snip(text, line)
                if ln.startswith(("#", "//", "*")):
                    continue
                if _in_string(text, m.start()) or "re.compile(" in ln:
                    continue   # a pattern or a message that mentions the code, not the code itself
                stmt = _statement(text, m.start())
                if rule == "inner-html" and re.search(r"\besc(ape)?\w*\(|sanitiz|DOMPurify", stmt + _around(text, m.start(), 10)):
                    continue
                if rule == "requests-no-timeout" and "timeout" in stmt:
                    continue
                if rule == "weak-hash" and not re.search(r"\b(?:passw\w*|token|secret|signature|hmac|auth\w*|credential\w*|session)\b", _around(text, m.start()), re.I):
                    continue   # md5/sha1 for ids, cache keys or dedup is fine
                if rule in ("sql-fstring", "sql-concat-js") and (re.search(r"\$\d|\?|:\w+|%s", ln) or re.search(r"[\"']\s*,\s*[\w*(]", ln)):
                    # values are bound parameters; only identifiers (table/column) are interpolated
                    sc.add(rule + "-ident", "security", "low", rel, line, f"{rule}:{ln[:60]}",
                           "SQL identifiers built with an f-string (values are bound)",
                           "Table or column names are pasted into the SQL; the values themselves are bound parameters.",
                           "Safe only if the names come from a fixed list in the code, never from the request.",
                           "Check the names against an allow-list before building the query.", 0.5)
                    continue
                sc.add(rule, "security", sev, rel, line, f"{rule}:{ln[:60]}", title, why, impact, fix, conf)

# ---------------------------------------------------------------- reliability & quality (Python AST)
def _complexity(fn) -> int:
    n = 1
    for x in ast.walk(fn):
        if isinstance(x, (ast.If, ast.For, ast.While, ast.AsyncFor, ast.ExceptHandler, ast.With, ast.IfExp,
                          ast.comprehension, ast.Assert)):
            n += 1
        elif isinstance(x, ast.BoolOp):
            n += len(x.values) - 1
        elif isinstance(x, ast.Match):
            n += len(x.cases)
    return n


def python_quality(sc: Scan) -> dict:
    stats = {"functions": 0, "documented": 0, "complexity": []}
    for rel, text in sc.files.items():
        if not rel.endswith(".py") or TEST_FILE.search(rel):
            continue
        try:
            tree = ast.parse(text)
        except (SyntaxError, ValueError):
            continue
        for n in ast.walk(tree):
            if isinstance(n, ast.ExceptHandler):
                swallow = len(n.body) == 1 and isinstance(n.body[0], (ast.Pass, ast.Continue)) or \
                    (len(n.body) == 1 and isinstance(n.body[0], ast.Expr) and isinstance(n.body[0].value, ast.Constant))
                broad = n.type is None or (isinstance(n.type, ast.Name) and n.type.id in ("Exception", "BaseException"))
                line_txt = text.split("\n")[n.lineno - 1]
                documented = "#" in line_txt or (n.body and "#" in text.split("\n")[n.body[0].lineno - 1])
                if swallow and broad and not documented:
                    sc.add("swallowed-error", "reliability", "medium" if n.type is None else "low", rel, n.lineno,
                           f"{_snip(text, n.lineno)}:{n.lineno // 50}", "Error silently ignored",
                           "A broad except does nothing with the error.",
                           "Failures disappear without a log, which makes bugs hard to find.",
                           "Catch the specific exception, or log it before continuing.", 0.8)
            if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef)):
                stats["functions"] += 1
                if ast.get_docstring(n):
                    stats["documented"] += 1
                cx = _complexity(n)
                stats["complexity"].append(cx)
                length = getattr(n, "end_lineno", n.lineno) - n.lineno + 1
                if cx >= 20:
                    sc.add("complex-function", "quality", "medium" if cx >= 35 else "low", rel, n.lineno, n.name,
                           f"Very complex function {n.name} (complexity {cx})",
                           f"Cyclomatic complexity {cx}: many branches in one function.",
                           "Hard to test every path; changes here break things easily.",
                           "Split it into smaller functions with one job each, and test the branches.", 0.9)
                elif length >= 150:
                    sc.add("long-function", "quality", "low", rel, n.lineno, n.name, f"Long function {n.name} ({length} lines)",
                           "One function holds a lot of logic.", "Hard to read, review and test.",
                           "Extract the steps into named helpers.", 0.9)
    return stats


def _strip_js(code: str) -> str:
    """Remove comments, strings, template text and regex literals: their ? and | are not branches."""
    code = re.sub(r"/\*[\s\S]*?\*/|//[^\n]*", " ", code)
    code = re.sub(r"`(?:\\.|[^`\\])*`|'(?:\\.|[^'\\\n])*'|\"(?:\\.|[^\"\\\n])*\"", '""', code)
    code = re.sub(r"([=(,:!&|?;{}\[>]|\breturn)\s*/(?![/*])(?:\\.|\[[^\]\n]*\]|[^/\n])+/[gimsuy]*", r"\1 RX", code)
    return code


def js_quality(sc: Scan) -> dict:
    stats = {"functions": 0, "complexity": []}
    for rel, text in sc.files.items():
        if not rel.endswith(tuple(facts.JS_EXT)) or TEST_FILE.search(rel) or rel.endswith((".min.js", ".d.ts")):
            continue
        for m in re.finditer(r"catch\s*(\([^)]*\))?\s*\{\s*\}", text):
            line = text.count("\n", 0, m.start()) + 1
            sc.add("swallowed-error-js", "reliability", "low", rel, line, f"{_snip(text, line)}:{line // 50}",
                   "Empty catch block", "The error is caught and dropped.", "Failures pass silently.",
                   "Log it or show the user something went wrong.", 0.85)
        try:
            syms, _ = facts.js_symbols(rel, text)
        except Exception:  # noqa: BLE001
            continue
        lines = text.split("\n")
        for s in syms:
            if s["kind"] not in ("function", "component", "hook", "method"):
                continue
            stats["functions"] += 1
            first = lines[s["start"] - 1].rstrip()
            end = s["start"] if first.endswith(";") and first.count("{") <= first.count("}") else s["end"]  # one-liner
            body = _strip_js("\n".join(lines[s["start"] - 1:end]))
            cx = 1 + len(re.findall(r"\b(if|for|while|case|catch)\b|\?\?|&&|\|\||\?(?![.:])", body))
            stats["complexity"].append(cx)
            length = end - s["start"] + 1
            if cx >= 30 and length >= 40:
                sc.add("complex-function", "quality", "medium", rel, s["start"], s["name"],
                       f"Very complex {s['kind']} {s['name']} (~{cx} branches)",
                       f"About {cx} decision points in {length} lines.", "Hard to test and to change safely.",
                       "Split into smaller functions/components.", 0.6)
            elif length >= 250:
                sc.add("long-function", "quality", "low", rel, s["start"], s["name"], f"Long {s['kind']} {s['name']} ({length} lines)",
                       "One function holds a lot of logic.", "Hard to read and test.", "Extract parts into helpers/components.", 0.7)
    return stats


# ---------------------------------------------------------------- graph-based checks
def graph_checks(sc: Scan, g: dict) -> dict:
    nodes, edges, paths = g["nodes"], g["edges"], g["paths"]
    inc = defaultdict(list)
    out = defaultdict(list)
    for e in edges:
        out[e[0]].append(e)
        inc[e[1]].append(e)
    T = G.EDGE_TYPES
    stats = {"routes": 0, "routes_tested": 0, "symbols": 0, "symbols_tested": 0, "unused": 0}
    untested_routes: list[dict] = []
    hubs: list[tuple[int, dict]] = []
    # files and their size
    for i, n in enumerate(nodes):
        t = n["t"]
        if t == "file" and n["e"] >= 900 and not n["p"].endswith((".json", ".md", ".sql")) \
                and not re.search(r"GENERATED|auto-generated|do not edit", sc.files.get(n["p"], "")[:400], re.I):
            sc.add("large-file", "architecture", "low", n["p"], 1, n["p"], f"Large file {n['p']} ({n['e']} lines)",
                   "Many responsibilities usually end up in one big file.", "Merge conflicts, slow reviews, tangled changes.",
                   "Split it by responsibility into modules.", 0.8)
        if t == "route":
            stats["routes"] += 1
            if any(T[e[2]] == "tested_by" for e in out[i]):
                stats["routes_tested"] += 1
            else:
                h = next((nodes[e[1]] for e in out[i] if T[e[2]] == "handled_by"), None)
                tested_h = h is not None and any(T[e[2]] == "tested_by" and e[5] >= 0.8 for e in out[nodes.index(h)]) if h else False
                if tested_h:
                    stats["routes_tested"] += 1
                else:
                    untested_routes.append(n)
        if t in ("function", "method", "class", "component", "hook") and not TEST_FILE.search(n["p"]):
            stats["symbols"] += 1
            if any(T[e[2]] == "tested_by" for e in out[i]):
                stats["symbols_tested"] += 1
            callers = [e for e in inc[i] if T[e[2]] in ("calls", "renders", "handled_by", "extends")]
            name = n["n"].split(".")[-1]
            fan_in = len({e[0] for e in callers})
            if fan_in >= 6 and t in ("function", "method", "hook") and not any(T[e[2]] == "tested_by" for e in out[i]):
                hubs.append((fan_in, n))
            if not callers and t in ("function",) and not name.startswith(("_", "test", "main")) \
                    and n["p"].endswith(".py") and "__init__" not in n["p"] and "/migrations/" not in n["p"] \
                    and "/scripts/" not in "/" + n["p"] and name not in ("handler", "lifespan", "app"):
                # module-level Python function nobody calls, imports or routes to: maybe dead code
                text = sc.files.get(n["p"], "")
                line = text.split("\n")[max(n["l"] - 2, 0)] if text else ""
                used_anywhere = sum(1 for txt in sc.files.values() if re.search(rf"\b{re.escape(name)}\b", txt)) > 1 \
                    or len(re.findall(rf"\b{re.escape(name)}\b", text)) > 1
                if not line.strip().startswith("@") and not used_anywhere:
                    stats["unused"] += 1
                    sc.add("unused-function", "quality", "info", n["p"], n["l"], n["n"], f"{n['n']} seems unused",
                           "No call, import, route or test mentions it anywhere in the project.",
                           "Dead code costs reading time and can hide outdated logic.",
                           "Check if it's used dynamically (CLI, framework hook); if not, remove it.", 0.5)
    if untested_routes:
        n0 = untested_routes[0]
        total = stats["routes"]
        sev = "medium" if len(untested_routes) >= max(3, total // 2) else "low"
        sc.add("untested-routes", "testing", sev, n0["p"], n0["l"], "routes",
               f"{len(untested_routes)} of {total} endpoints have no test",
               "No test calls these endpoints or their handlers (AST/static analysis): "
               + ", ".join(r["n"] for r in untested_routes[:12]) + ("…" if len(untested_routes) > 12 else "") + ".",
               "A change can break the API contract without any test noticing.",
               "Add API tests for the most used endpoints: one valid and one invalid request each.", 0.7)
    for fan_in, n in sorted(hubs, key=lambda x: -x[0])[:6]:
        sc.add("hub-untested", "testing", "medium" if fan_in >= 10 else "low", n["p"], n["l"], n["n"],
               f"{n['n']} is used in {fan_in} places but has no test",
               f"{fan_in} callers depend on it (graph), and no test reaches it.",
               "A bug here spreads to every caller.", "Write unit tests for it first: it's a high-leverage target.", 0.75)
    # circular imports between files (Python only: JS cycles are common and usually harmless)
    adj = defaultdict(set)
    for e in edges:
        if T[e[2]] == "imports" and nodes[e[0]]["p"].endswith(".py"):
            adj[e[0]].add(e[1])
    seen_cycles = set()
    for start in list(adj):
        stack = [(start, [start])]
        while stack:
            cur, path = stack.pop()
            if len(path) > 5:
                continue
            for nb in adj.get(cur, ()):
                if nb == start and len(path) > 1:
                    cyc = tuple(sorted(path))
                    if cyc not in seen_cycles:
                        seen_cycles.add(cyc)
                        names = " → ".join(nodes[x]["p"] for x in path + [start])
                        sc.add("import-cycle", "architecture", "low", nodes[start]["p"], 1, "|".join(cyc_p for cyc_p in sorted(nodes[x]["p"] for x in path)),
                               "Circular import", f"Files import each other: {names}.",
                               "Import-order bugs and modules that can't be understood alone.",
                               "Move the shared part to a third module, or import inside the function.", 0.85)
                elif nb not in path:
                    stack.append((nb, path + [nb]))
    # documentation that names files that don't exist
    all_paths = set(sc.files) | set(getattr(sc, "all_paths", []))
    for rel, line, ref in g.get("missing_doc_refs", [])[:15]:
        r = ref.lstrip("/")
        if any(p == r or p.endswith("/" + r) for p in all_paths):
            continue
        doc = sc.files.get(rel, "")
        ctx = "\n".join(doc.split("\n")[max(0, line - 3):line + 2]).lower()
        if re.search(r"creat|generat|writes?|saved?|you (?:can )?add|copy|rename|output|runtime|will be|local|download|credential|"
                     r"service.account|key file|נוצר|יווצר|העתק|שמור|הורד", ctx) \
                or r.endswith((".db", ".env", ".log", ".sqlite")) or r.startswith("data/"):
            continue   # a file made at runtime or by the user, not a broken reference
        sc.add("doc-drift", "docs", "low", rel, line, ref, f"Docs mention {ref}, which isn't in the code",
               "A path in the documentation doesn't match any file in the repository.",
               "The docs may describe an older or planned structure.", "Update the docs or restore the file.", 0.6)
    return stats


def project_checks(sc: Scan, meta: dict, stats: dict) -> None:
    files = {p: "" for p in meta.get("_all_paths", [])} | sc.files
    f = meta.get("facts") or {}
    for rel, n in (meta.get("_redacted") or {}).items():
        text = sc.files.get(rel, "")
        pos = text.find("[REDACTED SECRET]")
        sc.add("secret-in-repo", "security", "critical", rel, text.count("\n", 0, max(pos, 0)) + 1 if pos >= 0 else 0, "redacted",
               f"{n} secret-looking value(s) committed in {rel}",
               "The indexer found values shaped like API keys, tokens or passwords and blanked them before indexing.",
               "Anyone who can read the repository (or its git history) can use them.",
               "Revoke and rotate the secret, read it from an environment variable, and purge it from the git history.", 0.7)
    has_tests = any(TEST_FILE.search(p) for p in files)
    has_code = any(Path(p).suffix in G.CODE_EXT for p in files)
    if not has_tests and has_code:
        sc.add("no-tests", "testing", "high", "(project)", 0, "tests", "No automated tests",
               "No test files were found in the repository.", "Every change is verified by hand, if at all.",
               "Start with tests for the core logic and the API.", 0.9)
    if has_code and not any(p.startswith(".github/workflows/") for p in files) and not (f.get("ci")):
        sc.add("no-ci", "reliability", "medium", "(project)", 0, "ci", "No CI pipeline",
               "No GitHub Actions workflow runs tests on each push.", "Broken code can be merged unnoticed.",
               "Add a workflow that installs and runs the tests.", 0.8)
    if not any(p.lower().startswith("readme") for p in files):
        sc.add("no-readme", "docs", "medium", "(project)", 0, "readme", "No README",
               "The repository has no README.", "Nobody knows what it is or how to run it.", "Add a README with purpose and setup.", 0.95)
    env_used = set(re.findall(r"os\.(?:environ\.get|getenv)\(\s*[\"']([A-Z][A-Z0-9_]+)", "\n".join(files.values())))
    if len(env_used) >= 3 and not any(re.search(r"(^|/)\.env\.(example|sample)$|env\.example", p) for p in files) \
            and not any("render.yaml" in p or "docker-compose" in p for p in files):
        sc.add("env-undocumented", "docs", "low", "(project)", 0, "env", f"{len(env_used)} environment variables, no .env.example",
               "The code reads settings from the environment but there is no example file.",
               "Setting up a new environment means reading the code.", "Add .env.example listing every variable.", 0.7)
    todo = sum(len(re.findall(r"\b(TODO|FIXME|XXX|HACK)\b", t)) for p, t in files.items() if not p.endswith(".md"))
    if todo >= 8:
        sc.add("many-todos", "quality", "info", "(project)", 0, "todo", f"{todo} TODO/FIXME notes",
               "Unfinished work is marked in the code.", "Known gaps that may be forgotten.", "Turn them into issues and prioritise.", 0.9)


def scan_repo(repo: str, files: dict[str, str], g: dict, meta: dict) -> tuple[list[dict], dict]:
    sc = Scan(repo, files)
    sc.all_paths = list(meta.get("_all_paths", []))
    security(sc)
    py = python_quality(sc)
    js = js_quality(sc)
    gs = graph_checks(sc, g)
    project_checks(sc, meta, gs)
    # one finding per id
    uniq: dict[str, dict] = {}
    for it in sc.items:
        uniq.setdefault(it["id"], it)
    items = sorted(uniq.values(), key=lambda x: (SEV.index(x["severity"]), x["evidence"]["path"]))
    cx = py["complexity"] + js["complexity"]
    allp = set(meta.get("_all_paths", [])) | set(files)
    src_files = [p for p in files if Path(p).suffix in G.CODE_EXT and not TEST_FILE.search(p)]
    test_files = [p for p in files if TEST_FILE.search(p)]
    metrics = {
        "source_files": len(src_files), "test_files": len(test_files),
        "functions": py["functions"] + js["functions"],
        "docstring_pct": round(100 * py["documented"] / py["functions"]) if py["functions"] else None,
        "avg_complexity": round(sum(cx) / len(cx), 1) if cx else None,
        "complex_functions": sum(1 for c in cx if c >= 20),
        "routes": gs["routes"], "routes_tested_pct": round(100 * gs["routes_tested"] / gs["routes"]) if gs["routes"] else None,
        "symbols_tested_pct": round(100 * gs["symbols_tested"] / gs["symbols"]) if gs["symbols"] else None,
        "has_ci": any(p.startswith(".github/workflows/") for p in allp),
        "has_docker": any(Path(p).name.lower().startswith(("dockerfile", "docker-compose")) for p in allp),
        "has_readme": any(p.lower().startswith("readme") for p in allp),
        "has_env_example": any(re.search(r"\.env\.(example|sample)$|env\.example", p) for p in allp),
        "has_license": any(Path(p).name.lower().startswith("license") for p in allp),
        "findings": dict(Counter(i["severity"] for i in items)),
    }
    return items, metrics


# ---------------------------------------------------------------- readiness: explicit criteria, no magic score
READINESS = [  # (criterion, points, test)
    ("Automated tests exist", 15, lambda m: m["test_files"] > 0),
    ("≥ 50% of endpoints have a test", 10, lambda m: m["routes"] == 0 or (m["routes_tested_pct"] or 0) >= 50),
    ("≥ 30% of functions reached by a test", 10, lambda m: (m["symbols_tested_pct"] or 0) >= 30),
    ("CI runs on every push", 15, lambda m: m["has_ci"]),
    ("Container / reproducible deploy (Docker)", 10, lambda m: m["has_docker"]),
    ("README", 10, lambda m: m["has_readme"]),
    ("Config documented (.env.example or deploy file)", 5, lambda m: m["has_env_example"]),
    ("No critical or high findings", 15, lambda m: not (m["findings"].get("critical") or m["findings"].get("high"))),
    ("Average complexity ≤ 6", 5, lambda m: m["avg_complexity"] is None or m["avg_complexity"] <= 6),
    ("License", 5, lambda m: m["has_license"]),
]


def readiness(m: dict) -> dict:
    rows = [{"criterion": c, "points": p, "met": bool(t(m))} for c, p, t in READINESS]
    return {"score": sum(r["points"] for r in rows if r["met"]), "max": sum(r["points"] for r in rows), "criteria": rows}


def cross_project(graphs: dict[str, dict], metrics: dict[str, dict], deps: dict[str, list[str]]) -> dict:
    """Shared stack, copy-pasted code between projects, recurring problems."""
    fp_where: dict[str, list] = defaultdict(list)
    for repo, g in graphs.items():
        for fp, (path, line, name) in (g.get("fp") or {}).items():
            fp_where[fp].append({"repo": repo, "path": path, "line": line, "name": name})
    dup = [v for v in fp_where.values() if len({x["repo"] for x in v}) > 1][:30]
    dep_count = Counter(d.lower() for ds in deps.values() for d in set(ds))
    shared = [{"dependency": d, "projects": n} for d, n in dep_count.most_common(25) if n >= 2]
    return {"duplicates_across_projects": dup, "shared_dependencies": shared}


def recurring(findings: list[dict]) -> list[dict]:
    """Problems (by rule) that show up in several projects."""
    by_rule: dict[str, set] = defaultdict(set)
    title: dict[str, str] = {}
    for f in findings:
        if f.get("status", "open") != "fixed":
            by_rule[f["rule"]].add(f["repo"])
            title[f["rule"]] = f["title"] if f["rule"] in ("no-tests", "no-ci", "no-readme") else f["rule"]
    return sorted(({"rule": r, "projects": sorted(p), "count": len(p)} for r, p in by_rule.items() if len(p) >= 2),
                  key=lambda x: -x["count"])


def merge(old: list[dict], new: list[dict], scanned_repos: set[str], now: str | None = None) -> list[dict]:
    """New scan + previous state: keep first-seen, mark fixed / changed. Repos not rescanned keep theirs."""
    now = now or time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
    prev = {f["id"]: f for f in old}
    out = []
    new_ids = set()
    for f in new:
        new_ids.add(f["id"])
        p = prev.get(f["id"])
        if p is None:
            out.append({**f, "status": "open", "first_seen": now, "last_seen": now})
        else:
            changed = p.get("evidence", {}).get("snippet") != f["evidence"]["snippet"]
            status = "open" if p.get("status") in ("fixed", None, "open") else p["status"]
            if changed and status == "open":
                status = "changed"
            elif not changed and p.get("status") == "changed":
                status = "changed"
            out.append({**f, "status": status, "first_seen": p.get("first_seen", now), "last_seen": now,
                        **({"note": p["note"]} if p.get("note") else {})})
    for fid, p in prev.items():
        if fid in new_ids:
            continue
        if p["repo"] in scanned_repos:
            if p.get("status") != "fixed":
                p = {**p, "status": "fixed", "fixed_at": now}
            out.append(p)
        else:
            out.append(p)
    # keep the fixed history bounded
    fixed = [f for f in out if f.get("status") == "fixed"]
    if len(fixed) > 300:
        drop = {f["id"] for f in sorted(fixed, key=lambda x: x.get("fixed_at", ""))[:-300]}
        out = [f for f in out if f["id"] not in drop]
    return out


def findings_text(findings: list[dict], repos: list[str] | None = None, limit: int = 25) -> str:
    """Open findings as a source the model can cite."""
    sel = [f for f in findings if f.get("status") != "fixed" and (not repos or f["repo"] in repos)]
    sel.sort(key=lambda f: (SEV.index(f["severity"]), -f["confidence"]))
    lines = [f"# Automatic scan findings ({len(sel)} open" + (f" in {', '.join(repos)}" if repos else " across all projects") + ")",
             "Deterministic checks of the code (no model). Each is a lead to verify, with its confidence."]
    for f in sel[:limit]:
        ev = f["evidence"]
        where = f"{ev['path']}:{ev['line']}" if ev["line"] else ev["path"]
        lines.append(f"- [{f['severity']}] {f['id']} {f['repo']}: {f['title']} — {where}"
                     + (f" `{ev['snippet'][:90]}`" if ev.get("snippet") else "")
                     + f". Why: {f['why']} Impact: {f['impact']} Fix: {f['fix']} (confidence {f['confidence']}, {f.get('status', 'open')})")
    return "\n".join(lines)
