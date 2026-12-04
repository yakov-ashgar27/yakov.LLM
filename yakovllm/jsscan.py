"""JavaScript / TypeScript failure points from a real lexer + block structure (no dependencies).

The old scanner ran regexes over raw text: it was fooled by comments and strings, missed
multi-line statements, and couldn't tell what a catch block does or which function a line is in.
This one:

1. lexes the file: comments blanked, string / template / regex literals blanked (their text kept
   aside, so a thrown message is still known), `${...}` inside templates kept as code;
2. matches braces and parentheses on the cleaned code, so blocks, function bodies, try blocks and
   handler arguments have exact spans;
3. reads the failure points off that structure: throw (+ message, exception, guarding `if`),
   try/catch (swallowed? rethrown?), `.catch()` handlers, Promise rejections, await (inside a try or
   not), HTTP error responses and status checks, database calls, environment reads (build-time or
   runtime, with or without a default), routes.

It is not a full parser (no type checking, no scope analysis), but it is measured against the
TypeScript compiler's AST: see eval/v32/js_eval.py.
"""
from __future__ import annotations

import re
from bisect import bisect_right

KEYWORDS_BEFORE_REGEX = {"return", "typeof", "instanceof", "in", "of", "new", "delete", "void", "throw", "case", "do", "else",
                         "yield", "await"}
LOG_CALL = re.compile(r"^\s*(?:console\.\w+|logger\.\w+|log\.\w+|log|warn|debug|logError|reportError|Sentry\.captureException)\s*\(")
DB_CALL = re.compile(
    r"\bprisma\.\w+\.(?:create|createMany|update|updateMany|upsert|delete|deleteMany|find\w*|count|aggregate)\s*\(|"
    r"\b(?:db|pool|client|conn|connection|knex|sql|tx|trx)\.(?:query|execute|insert|update|delete|run|exec|transaction)\s*\(|"
    r"\.from\([^()]*\)\.(?:insert|update|upsert|delete|select)\s*\(|"
    r"\b(?:store|objectStore\([^()]*\))\.(?:put|add|delete|clear)\s*\(|"
    r"\b(?:db|idb)\.(?:put|add|get|getAll|delete|transaction)\s*\(")
FUNC_HEAD = [
    re.compile(r"\bfunction\s*\*?\s*([A-Za-z_$][\w$]*)\s*(?:<[^>]*>)?\s*\("),                       # function name(
    re.compile(r"\b(?:const|let|var)\s+([A-Za-z_$][\w$]*)\s*(?::[^=]{1,80})?=\s*(?:async\s+)?(?:function\b|\(|[A-Za-z_$][\w$]*\s*=>)"),
    re.compile(r"(?:^|[{};,]\s*|\n\s*)(?:(?:public|private|protected|static|async|get|set|override)\s+)*([A-Za-z_$][\w$]*)\s*(?:<[^>]*>)?\s*\([^()]*(?:\([^()]*\)[^()]*)*\)\s*(?::\s*[^{;=]{1,80})?\{"),
    re.compile(r"\b([A-Za-z_$][\w$]*)\s*:\s*(?:async\s+)?(?:function\b|\([^()]*\)\s*=>|[A-Za-z_$][\w$]*\s*=>)"),
]
NOT_FUNC = {"if", "for", "while", "switch", "catch", "with", "return", "function", "else", "do", "try", "constructor_"}


def lex(text: str) -> tuple[str, list[tuple[int, int, str]]]:
    """(code with comments and literal contents blanked, [(start, end, literal text)])."""
    out = list(text)
    lits: list[tuple[int, int, str]] = []
    i, n = 0, len(text)
    last_sig = ""        # last significant token (for the regex-or-divide decision)
    brace_stack: list[str] = []   # "{" or "${" to know when a "}" closes a template expression

    def blank(a: int, b: int) -> None:
        for k in range(a, b):
            if out[k] != "\n":
                out[k] = " "

    def template(start: int) -> int:
        """Scan a template literal from its opening backtick; return the index after it.
        Its text is blanked, `${...}` expressions are left as code (scanned by the main loop later)."""
        k = start + 1
        seg_start = k
        parts = []
        while k < n:
            c = text[k]
            if c == "\\":
                k += 2
                continue
            if c == "`":
                parts.append(text[seg_start:k])
                blank(seg_start, k)
                lits.append((start, k + 1, "".join(parts)))
                return k + 1
            if c == "$" and k + 1 < n and text[k + 1] == "{":
                parts.append(text[seg_start:k])
                blank(seg_start, k)
                # skip the expression with a nested scan of braces / strings
                depth, k = 1, k + 2
                while k < n and depth:
                    c2 = text[k]
                    if c2 in "'\"":
                        k = string(k)
                        continue
                    if c2 == "`":
                        k = template(k)
                        continue
                    depth += c2 == "{"
                    depth -= c2 == "}"
                    k += 1
                parts.append("${}")
                seg_start = k
                continue
            k += 1
        blank(seg_start, n)
        return n

    def string(start: int) -> int:
        q, k = text[start], start + 1
        while k < n and text[k] != q and text[k] != "\n":
            k += 2 if text[k] == "\\" else 1
        lits.append((start, min(k + 1, n), text[start + 1:k]))
        blank(start + 1, k)
        return k + 1

    while i < n:
        c = text[i]
        if c == "/" and i + 1 < n and text[i + 1] == "/":
            j = text.find("\n", i)
            j = n if j < 0 else j
            blank(i, j)
            i = j
            continue
        if c == "/" and i + 1 < n and text[i + 1] == "*":
            j = text.find("*/", i + 2)
            j = n if j < 0 else j + 2
            blank(i, j)
            i = j
            continue
        if c in "'\"":
            i = string(i)
            last_sig = "lit"
            continue
        if c == "`":
            i = template(i)
            last_sig = "lit"
            continue
        if c == "/":
            regex_ok = last_sig in ("", "(", ",", "=", ":", "[", "!", "&", "|", "?", "{", "}", ";", "+", "-", "*", "%", "<", ">", "~", "^") \
                or last_sig in KEYWORDS_BEFORE_REGEX
            if regex_ok:
                k, in_class = i + 1, False
                while k < n and text[k] != "\n":
                    ch = text[k]
                    if ch == "\\":
                        k += 2
                        continue
                    if ch == "[":
                        in_class = True
                    elif ch == "]":
                        in_class = False
                    elif ch == "/" and not in_class:
                        break
                    k += 1
                if k < n and text[k] == "/":
                    blank(i + 1, k)
                    i = k + 1
                    while i < n and text[i].isalpha():
                        i += 1
                    last_sig = "lit"
                    continue
        if c.isalnum() or c in "_$":
            j = i
            while j < n and (text[j].isalnum() or text[j] in "_$"):
                j += 1
            last_sig = text[i:j]
            i = j
            continue
        if not c.isspace():
            last_sig = c
        i += 1
    return "".join(out), lits


class Structure:
    """Matched brackets and the lines of a cleaned file."""

    def __init__(self, code: str):
        self.code = code
        self.nl = [m.start() for m in re.finditer("\n", code)]
        self.match: dict[int, int] = {}
        stack: list[int] = []
        for i, c in enumerate(code):
            if c in "{([":
                stack.append(i)
            elif c in "})]" and stack:
                self.match[stack.pop()] = i

    def line(self, pos: int) -> int:
        return bisect_right(self.nl, pos - 1) + 1

    def close(self, open_pos: int) -> int:
        return self.match.get(open_pos, len(self.code) - 1)

    def next_char(self, pos: int) -> int:
        while pos < len(self.code) and self.code[pos].isspace():
            pos += 1
        return pos


def _statements_only_log(body: str) -> bool:
    stmts = [s.strip() for s in re.split(r";|\n", body) if s.strip()]
    return all(LOG_CALL.match(s) or s in ("}", ")", "})", "});") or s.startswith(("//", ")")) for s in stmts)


def points(rel: str, text: str) -> list[dict]:
    code, lits = lex(text)
    st = Structure(code)
    lit_at = {a: t for a, b, t in lits}
    lines = text.split("\n")
    out: list[dict] = []

    # ---- function spans: name -> (body open brace, close brace)
    funcs: list[tuple[int, int, str]] = []
    for rx in FUNC_HEAD:
        for m in rx.finditer(code):
            name = m.group(1)
            if name in NOT_FUNC:
                continue
            k = m.end() - 1 if code[m.end() - 1] in "({" else m.end()
            # find the body: the first "{" after the parameter list (or the arrow expression's span)
            if code[k] == "(":
                k = st.close(k) + 1
            j = st.next_char(k)
            if code.startswith("=>", j):
                j = st.next_char(j + 2)
            elif code[j:j + 1] == ":":   # return type annotation
                j = code.find("{", j)
                if j < 0:
                    continue
            while j < len(code) and code[j] not in "{;\n" and not code.startswith("=>", j):
                j += 1
            if code.startswith("=>", j):
                j = st.next_char(j + 2)
            if j < len(code) and code[j] == "{":
                funcs.append((j, st.close(j), name))
            else:   # arrow with an expression body: up to the end of the line / statement
                e = code.find("\n", j)
                funcs.append((m.start(), e if e > 0 else len(code), name))
    funcs = sorted(set(funcs))

    def func_at(pos: int) -> str:
        best = None
        for a, b, name in funcs:
            if a <= pos <= b and (best is None or b - a < best[1] - best[0]):
                best = (a, b, name)
        return best[2] if best else "(module)"

    def enclosing_fn_span(pos: int):
        best = None
        for a, b, name in funcs:
            if a <= pos <= b and (best is None or b - a < best[1] - best[0]):
                best = (a, b)
        return best

    tries: list[tuple[int, int]] = []
    for m in re.finditer(r"\btry\s*\{", code):
        a = m.end() - 1
        tries.append((a, st.close(a)))

    def in_try(pos: int) -> bool:
        fs = enclosing_fn_span(pos)
        return any(a < pos < b and (fs is None or a > fs[0]) for a, b in tries)

    def literal_after(pos: int) -> str:
        j = st.next_char(pos)
        return lit_at.get(j, "") if j < len(code) and text[j:j + 1] in "'\"`" else ""

    def guard_cond(pos: int) -> str:
        """The `if (...)` that leads to pos: same statement, or the block that contains it."""
        # if (cond) throw ...  /  if (cond) { ... throw ... }
        depth_open = None
        for a, b in sorted(((a, b) for a, b in st.match.items() if code[a] == "{" and a < pos < b), key=lambda x: -x[0])[:1]:
            depth_open = a
        cands = []
        for m in re.finditer(r"\b(?:else\s+)?if\s*\(", code[max(0, pos - 4000):pos]):
            ps = max(0, pos - 4000) + m.end() - 1
            pe = st.close(ps)
            after = st.next_char(pe + 1)
            if after == pos or (depth_open is not None and after == depth_open):
                cands.append((ps, pe))
        if not cands:
            return ""
        ps, pe = cands[-1]
        return re.sub(r"\s+", " ", text[ps + 1:pe])[:140]

    def add(kind: str, pos: int, **kw) -> None:
        d = {"path": rel, "line": st.line(pos), "func": func_at(pos), "kind": kind, "cond": "", "exc": "", "msg": "", "code": None, "cat": "error"}
        d.update(kw)
        out.append(d)

    from .faults import categorize, class_code, status_code_of   # late import: faults imports this module

    # ---- throw
    for m in re.finditer(r"\bthrow\b", code):
        j = st.next_char(m.end())
        exc, msg = "", ""
        mm = re.match(r"new\s+([A-Za-z_$][\w$.]*)\s*\(", code[j:])
        if mm:
            exc = mm.group(1)
            a = j + mm.end() - 1           # the message: the first string among the arguments
            b = st.close(a)
            msg = next((t for x, y, t in lits if a < x < b and t.strip()), "")
        else:
            msg = literal_after(j)
            if not msg:
                exc = re.match(r"[\w$.]*", code[j:]).group(0)
        cond = guard_cond(m.start())
        scode = None
        if mm:   # new HttpException("x", HttpStatus.CONFLICT) / new ConflictException() / new ApiError(409, ...)
            a0 = j + mm.end() - 1
            args_code = code[a0 + 1:st.close(a0)]          # literals blanked: only code tokens
            for tok in re.findall(r"[A-Za-z_$][\w$.]*|\b[1-5]\d\d\b", args_code):
                c = status_code_of(tok)
                if c and 400 <= c < 600:
                    scode = c
                    break
            scode = scode or class_code(exc)
        add("raise", m.start(), cond=cond, exc=exc, msg=msg[:160], code=scode, cat=categorize(scode, exc, f"{msg} {cond}"))
    # ---- try / catch
    for m in re.finditer(r"\bcatch\s*(?:\(\s*([A-Za-z_$][\w$]*)?[^)]*\))?\s*\{", code):
        if code[max(0, m.start() - 1)] == ".":
            continue
        a = m.end() - 1
        b = st.close(a)
        body = code[a + 1:b]
        rethrow = bool(re.search(r"\bthrow\b", body))
        swallow = not rethrow and (not body.strip() or _statements_only_log(body))
        add("except", m.start(), exc=m.group(1) or "", swallow=swallow, rethrow=rethrow)
    # ---- .catch(handler)
    for m in re.finditer(r"\.\s*catch\s*\(", code):
        a = m.end() - 1
        b = st.close(a)
        arg = code[a + 1:b].strip()
        swallow = False
        am = re.match(r"(?:async\s*)?(?:\([^()]*\)|[A-Za-z_$][\w$]*)\s*=>\s*", arg) or re.match(r"(?:async\s+)?function\s*\w*\s*\([^()]*\)\s*", arg)
        if am:
            rest = arg[am.end():].strip()
            if rest.startswith("{"):
                swallow = not re.search(r"\bthrow\b|reject\(", rest) and _statements_only_log(rest.strip("{} \n"))
            else:
                swallow = bool(re.fullmatch(r"(?:null|undefined|\[\s*\]|\{\s*\}|false|void 0|''|\"\"|)\s*", rest)) or rest.startswith("console.")
        add("promise_catch", m.start() + 1, swallow=swallow, cat="error")
    # ---- rejections
    for m in re.finditer(r"\bPromise\s*\.\s*reject\s*\(|(?<![\w$.])reject\s*\(\s*(?=[^)\s])", code):
        add("reject", m.start(), msg=literal_after(m.end())[:120], cat="error")
    # ---- await
    for m in re.finditer(r"(?<![\w$.])await\b", code):
        call = re.match(r"\s*([\w$.]+)", code[m.end():])
        add("await", m.start(), msg=(call.group(1) if call else "")[:60], in_try=in_try(m.start()), cat="network")
    # ---- HTTP: error responses (server) and status checks (client)
    for m in re.finditer(r"\b(?:res|reply|response|ctx|c)\s*\.\s*(?:status|code|sendStatus)\s*\(\s*([\w.]+)\s*\)|\bstatus\s*:\s*([\w.]+)", code):
        c = status_code_of(m.group(1) or m.group(2))   # 409, StatusCodes.CONFLICT, HttpStatus.CONFLICT
        if c and c >= 400:
            add("error_response", m.start(), code=c, cat=categorize(c, "", ""))
    for m in re.finditer(r"(?:!\s*([\w$.]*(?:res|resp|response|r)\w*)\s*\.\s*ok\b)|\b([\w$]*(?:res|resp|response|r))\s*\.\s*(?:ok|status)\s*(?:[!=]==?|[<>]=?)", code, re.I):
        add("http_check", m.start(), cat="network")
    # ---- database calls
    for m in DB_CALL.finditer(code):
        add("db_write", m.start(), msg=re.sub(r"\s+", "", m.group(0))[:60], cat="database")
    # ---- environment
    for m in re.finditer(r"\b(process\.env|import\.meta\.env)\s*(?:\.\s*([A-Z][A-Z0-9_]*)\b|\[\s*(?=['\"]))", code):
        name = m.group(2) or literal_after(m.end())
        if not name or not re.fullmatch(r"[A-Z][A-Z0-9_]*", name):
            continue
        end = m.end() if m.group(2) else st.close(m.end() - 1) + 1
        nxt = code[st.next_char(end):st.next_char(end) + 2]
        build = m.group(1) == "import.meta.env" or name.startswith(("VITE_", "NEXT_PUBLIC_", "REACT_APP_"))
        add("env", m.start(), msg=name, default=nxt in ("??", "||"), build_time=build, cat="config")
    for m in re.finditer(r"\b(?:const|let|var)\s*\{", code):
        a = m.end() - 1
        b = st.close(a)
        rhs = code[st.next_char(b + 1):st.next_char(b + 1) + 40]
        rm = re.match(r"=\s*(process\.env|import\.meta\.env)\b", rhs)
        if not rm:
            continue
        for e in re.finditer(r"([A-Z][A-Z0-9_]*)\s*(?::\s*[\w$]+)?\s*(=)?", code[a + 1:b]):
            add("env", a + 1 + e.start(), msg=e.group(1), default=bool(e.group(2)),
                build_time=rm.group(1) == "import.meta.env" or e.group(1).startswith(("VITE_", "NEXT_PUBLIC_", "REACT_APP_")), cat="config")
    # ---- routes
    for m in re.finditer(r"\b(app|router|api|server|fastify|r)\s*\.\s*(get|post|put|patch|delete|all|use)\s*\(\s*(?=['\"`])", code):
        p = literal_after(m.end())
        if p.startswith("/"):
            add("route", m.start(), msg=f"{m.group(2).upper()} {p}"[:80], cat="error")
    if re.search(r"(^|/)route\.[jt]s$", rel):
        for m in re.finditer(r"\bexport\s+(?:async\s+)?function\s+(GET|POST|PUT|PATCH|DELETE)\b", code):
            add("route", m.start(), msg=f"{m.group(1)} (next route)", cat="error")
    # ---- timeouts (as before)
    for m in re.finditer(r"\bAbortController\b|\bAbortSignal\s*\.\s*timeout\b|\bsetTimeout\s*\([^,]+,\s*\d{4,}\s*\)|\btimeout\s*:", code):
        add("timeout", m.start(), cat="timeout")
    for d in out:   # the line itself, for integrity checks: drop absurd lines past the end of file
        if d["line"] > len(lines):
            d["line"] = len(lines)
    return out
