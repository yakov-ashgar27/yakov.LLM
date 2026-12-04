"""Where the code can fail, and how each project is built - extracted from the code at index time.

Failure points (bounded, per project): every place that raises or returns an error, with the
condition that leads there:
    raise / throw (exception type, message literal, HTTP status, enclosing function, the `if` that guards it),
    error responses (res.status(4xx), JSONResponse(status_code=...)), except handlers (and whether they
    swallow the error), timeouts, retries, database writes / commits, environment reads, startup hooks.
Each point gets a category (auth, permission, validation, not_found, conflict, server, timeout, network,
database, config, startup) from its status code, exception type and words - deterministic rules.

Architecture map (per project): which files implement each layer - entry point, browser bootstrap,
routing, API, services, data access, data model, auth, background work, real-time, external
integrations, global error handling, configuration - from code signals, not from file names alone.
Python is read with `ast`; JavaScript/TypeScript with careful patterns.
"""
from __future__ import annotations

import ast
import re
from collections import defaultdict
from pathlib import Path

MAX_POINTS = 900
MAX_PER_FILE = 120
TEST = re.compile(r"(^|/)(tests?|__tests__|e2e|spec)/|(^|/)test_[^/]+\.py$|_test\.py$|\.(test|spec)\.[jt]sx?$")
TOOLING = re.compile(r"(^|/)(scripts|tools|docs|eval|migrations|alembic/versions)/")
CODE = (".py", ".pyw", ".js", ".mjs", ".jsx", ".ts", ".tsx")

STATUS_CAT = {401: "auth", 403: "permission", 400: "validation", 422: "validation", 404: "not_found", 409: "conflict",
              413: "validation", 415: "validation", 429: "rate_limit", 500: "server", 502: "network", 503: "network", 504: "timeout"}
EXC_CAT = [(r"Unauthori[sz]ed|Authentication|InvalidToken|ExpiredSignature|JWT|Credential", "auth"),
           (r"Forbidden|Permission|AccessDenied|NotAllowed", "permission"),
           (r"Validation|ValueError|TypeError|Invalid|BadRequest|Schema|Parse|Decode", "validation"),
           (r"NotFound|DoesNotExist|LookupError|KeyError|FileNotFound|NoResult", "not_found"),
           (r"Integrity|Conflict|Duplicate|AlreadyExists|Unique", "conflict"),
           (r"Timeout|TimedOut|Deadline", "timeout"),
           (r"Connection|HTTPError|RequestException|URLError|Network|Socket|Unavailable", "network"),
           (r"Operational|Database|SQL|DBAPI|sqlite3|asyncpg|Session", "database"),
           (r"Config|Setting|Environment|Missing.*Env|ImproperlyConfigured", "config")]
WORD_CAT = [(r"\b(in production|production|environment variable|env var|is not set|must be set|not configured|missing (?:key|secret|setting))\b", "config"),
            (r"\b(token|login|password|credential|session expired|unauthori[sz]ed|sign.?in|not authenticated)\b", "auth"),
            (r"\b(forbidden|permission|role|not allowed|admin only|access denied)\b", "permission"),
            (r"\b(invalid|must be|required|missing field|too (?:large|long|short|many)|not a valid|expected|format)\b", "validation"),
            (r"\b(not found|no such|does not exist|unknown)\b", "not_found"),
            (r"\b(already exists|duplicate|conflict|in use|busy)\b", "conflict"),
            (r"\b(timeout|timed out|took too long)\b", "timeout"),
            (r"\b(connect|network|unreachable|offline|upstream|service unavailable)\b", "network"),
            (r"\b(database|db|table|commit|transaction|sql)\b", "database"),
            (r"\b(environment|env var|config|setting|not set|api key|secret)\b", "config")]


def categorize(code: int | None, exc: str, text: str) -> str:
    if code and code in STATUS_CAT:
        return STATUS_CAT[code]
    for rx, cat in EXC_CAT:
        if exc and re.search(rx, exc, re.I):
            return cat
    for rx, cat in WORD_CAT:
        if re.search(rx, text or "", re.I):
            return cat
    return "server" if (code or 0) >= 500 else "error"


def _src(node) -> str:
    try:
        return ast.unparse(node)[:140]
    except Exception:  # noqa: BLE001
        return ""


# ---------------------------------------------------------------- Python
from http import HTTPStatus as _HS

# exception classes that mean an HTTP status (werkzeug/flask, aiohttp, django, NestJS-style names)
CLASS_CODE = {"BadRequest": 400, "Unauthorized": 401, "Forbidden": 403, "NotFound": 404, "MethodNotAllowed": 405, "Conflict": 409,
              "Gone": 410, "UnprocessableEntity": 422, "TooManyRequests": 429, "InternalServerError": 500, "ServiceUnavailable": 503,
              "Http404": 404, "PermissionDenied": 403, "SuspiciousOperation": 400}
for _k, _v in list(CLASS_CODE.items()):
    CLASS_CODE["HTTP" + _k] = _v                       # aiohttp: web.HTTPConflict
    CLASS_CODE[_k + "Exception"] = _v                  # NestJS-style: ConflictException
CLASS_CODE.update({"HTTPNotFound": 404, "HTTPConflict": 409, "NotFoundException": 404, "ConflictException": 409})


def status_code_of(text: str) -> int | None:
    """An HTTP status written as a number or a named constant: 409, status.HTTP_409_CONFLICT,
    HTTPStatus.CONFLICT, HTTPStatus(409), StatusCodes.CONFLICT, HttpStatus.CONFLICT."""
    t = (text or "").strip()
    if re.fullmatch(r"[1-5]\d\d", t):
        return int(t)
    m = re.search(r"HTTP_([1-5]\d\d)(?:_[A-Z_]+)?\b", t) or re.search(r"\bHTTPStatus\(\s*([1-5]\d\d)\s*\)", t)
    if m:
        return int(m.group(1))
    m = re.search(r"\b(?:HTTPStatus|StatusCodes|HttpStatus|HttpStatusCode|status)\.([A-Z][A-Z_]+)\b", t)
    if m:
        name = m.group(1)
        try:
            return int(_HS[name])
        except KeyError:
            return {"UNPROCESSABLE_ENTITY": 422, "TOO_MANY_REQUESTS": 429, "PAYLOAD_TOO_LARGE": 413}.get(name)
    return None


def class_code(exc: str) -> int | None:
    return CLASS_CODE.get((exc or "").split(".")[-1])


class _PyVisitor(ast.NodeVisitor):
    def __init__(self, rel: str, out: list):
        self.rel, self.out = rel, out
        self.func: list[str] = []
        self.conds: list[str] = []

    def _add(self, node, kind, **kw):
        if len(self.out) < MAX_POINTS:
            self.out.append({"path": self.rel, "line": node.lineno, "func": ".".join(self.func) or "(module)",
                             "kind": kind, "cond": self.conds[-1] if self.conds else "", **kw})

    def visit_FunctionDef(self, node):
        self.func.append(node.name)
        self.generic_visit(node)
        self.func.pop()

    visit_AsyncFunctionDef = visit_FunctionDef

    def visit_ClassDef(self, node):
        self.func.append(node.name)
        self.generic_visit(node)
        self.func.pop()

    def visit_If(self, node):
        self.conds.append("if " + _src(node.test))
        for n in node.body:
            self.visit(n)
        self.conds.pop()
        if node.orelse:
            self.conds.append("not (" + _src(node.test) + ")")
            for n in node.orelse:
                self.visit(n)
            self.conds.pop()

    def visit_Raise(self, node):
        exc, msg, code = "", "", None
        e = node.exc
        if isinstance(e, ast.Call):
            exc = _src(e.func).split("(")[0]
            for a in list(e.args) + [k.value for k in e.keywords if k.arg in (None, "detail", "message", "msg", "status_code", "status", "description")]:
                if isinstance(a, ast.Constant) and isinstance(a.value, str) and not msg:
                    msg = a.value[:120]
                elif isinstance(a, ast.Constant) and isinstance(a.value, int) and 100 <= a.value < 600:
                    code = a.value
                elif isinstance(a, (ast.Attribute, ast.Name, ast.Call)) and code is None:
                    code = status_code_of(_src(a))   # status.HTTP_409_CONFLICT, HTTPStatus.CONFLICT
                elif isinstance(a, ast.JoinedStr) and not msg:
                    msg = "".join(p.value if isinstance(p, ast.Constant) else "{…}" for p in a.values)[:120]
            for k in e.keywords:
                if k.arg == "status_code":
                    if isinstance(k.value, ast.Constant):
                        code = k.value.value
                    else:
                        m = re.search(r"(\d{3})", _src(k.value))
                        code = int(m.group(1)) if m else code
        elif e is not None:
            exc = _src(e)
        if code is None:
            code = class_code(exc)   # raise Conflict() / web.HTTPConflict() / NotFound
        self._add(node, "raise", exc=exc, msg=msg, code=code, cat=categorize(code, exc, msg + " " + (self.conds[-1] if self.conds else "")))
        self.generic_visit(node)

    def visit_Try(self, node):
        for n in node.body:
            self.visit(n)
        for h in node.handlers:
            exc = _src(h.type) if h.type else "everything"
            body = h.body
            swallow = len(body) == 1 and isinstance(body[0], (ast.Pass, ast.Continue))
            reraise = any(isinstance(x, ast.Raise) for x in ast.walk(h))
            logged = "log" in _src(h).lower() or "print(" in _src(h)
            self._add(h, "except", exc=exc, msg="", code=None, swallow=swallow, reraise=reraise, logged=logged,
                      cat=categorize(None, exc, ""))
            for n in body:
                self.visit(n)
        for n in node.orelse + node.finalbody:
            self.visit(n)

    visit_TryStar = visit_Try

    def visit_Call(self, node):
        name = _src(node.func)
        kws = {k.arg for k in node.keywords if k.arg}
        if "timeout" in kws or name.endswith(("wait_for", "wait")):
            self._add(node, "timeout", exc="", msg=name[:60], code=None, cat="timeout")
        elif name.endswith((".commit", ".add", ".add_all", ".flush", ".execute", ".executemany")) and \
                re.search(r"session|db|conn|cursor|tx", name, re.I):
            self._add(node, "db_write", exc="", msg=name[:60], code=None, cat="database")
        elif re.search(r"(?:requests|httpx|aiohttp|urllib\.request)\.\w+|\.(?:get|post|put|patch|delete)$", name) and \
                re.match(r"(requests|httpx|client|session|self\.client|aiohttp)", name):
            self._add(node, "external", exc="", msg=name[:60], code=None, cat="network")
        elif re.search(r"(?:JSONResponse|Response|PlainTextResponse|HttpResponse|JsonResponse|make_response)$", name):
            for k in node.keywords:
                if k.arg in ("status_code", "status"):
                    c = k.value.value if isinstance(k.value, ast.Constant) and isinstance(k.value.value, int) else status_code_of(_src(k.value))
                    if c and c >= 400:
                        self._add(node, "error_response", exc=name, msg="", code=c, cat=categorize(c, "", ""))
        elif re.search(r"(?:^|\.)abort$", name) and node.args:   # flask / werkzeug abort(409)
            c = status_code_of(_src(node.args[0]))
            if c and c >= 400:
                msg = next((a.value for a in node.args[1:] + [k.value for k in node.keywords] if isinstance(a, ast.Constant) and isinstance(a.value, str)), "")
                self._add(node, "error_response", exc="abort", msg=msg[:120], code=c, cat=categorize(c, "", msg))
        self.generic_visit(node)

    def visit_Return(self, node):
        v = node.value
        if isinstance(v, ast.Tuple) and len(v.elts) >= 2:   # flask: return jsonify(error=...), 409
            c = status_code_of(_src(v.elts[1]))
            if c and c >= 400:
                self._add(node, "error_response", exc="return", msg="", code=c, cat=categorize(c, "", ""))
        self.generic_visit(node)

    def visit_Subscript(self, node):
        if _src(node.value) == "os.environ":
            self._add(node, "env_required", exc="KeyError", msg=_src(node.slice), code=None, cat="config")
        self.generic_visit(node)


def python_points(rel: str, text: str) -> list[dict]:
    try:
        tree = ast.parse(text)
    except (SyntaxError, ValueError):
        return []
    out: list[dict] = []
    _PyVisitor(rel, out).visit(tree)
    for m in re.finditer(r"os\.(?:environ\.get|getenv)\(\s*[\"']([A-Z][A-Z0-9_]+)", text):
        out.append({"path": rel, "line": text.count("\n", 0, m.start()) + 1, "func": "", "kind": "env", "cond": "",
                    "exc": "", "msg": m.group(1), "code": None, "cat": "config"})
    return out


# ---------------------------------------------------------------- JavaScript / TypeScript
JS_THROW = re.compile(r"""throw\s+new\s+(\w+)\(\s*([`'"])((?:(?!\2).){3,120})\2""")
JS_STATUS = re.compile(r"""(?:res|reply|ctx)\.status\(\s*(4\d\d|5\d\d)\s*\)|status:\s*(4\d\d|5\d\d)\b|new Response\([^)]*status:\s*(4\d\d|5\d\d)""")
JS_CATCH = re.compile(r"catch\s*(?:\((\w+)\))?\s*\{(\s*\})?")
JS_FUNC = re.compile(r"(?:function\s+([A-Za-z_$][\w$]*)|(?:const|let)\s+([A-Za-z_$][\w$]*)\s*=\s*(?:async\s*)?\(|^\s*(?:async\s+)?([a-z_$][\w$]*)\s*\([^)]*\)\s*\{)", re.M)


def js_points(rel: str, text: str) -> list[dict]:
    out: list[dict] = []
    funcs = [(text.count("\n", 0, m.start()) + 1, m.group(1) or m.group(2) or m.group(3)) for m in JS_FUNC.finditer(text)]
    lines = text.split("\n")

    def where(pos):
        line = text.count("\n", 0, pos) + 1
        fn = next((n for l, n in reversed(funcs) if l <= line), "(module)")
        cond = next((lines[i].strip()[:140] for i in range(line - 1, max(-1, line - 6), -1)
                     if re.match(r"\s*(?:if|else if)\s*\(", lines[i])), "")
        return line, fn, cond

    for m in JS_THROW.finditer(text):
        line, fn, cond = where(m.start())
        out.append({"path": rel, "line": line, "func": fn, "kind": "raise", "cond": cond, "exc": m.group(1), "msg": m.group(3),
                    "code": None, "cat": categorize(None, m.group(1), m.group(3) + " " + cond)})
    for m in JS_STATUS.finditer(text):
        code = int(m.group(1) or m.group(2) or m.group(3))
        line, fn, cond = where(m.start())
        out.append({"path": rel, "line": line, "func": fn, "kind": "error_response", "cond": cond, "exc": "", "msg": "",
                    "code": code, "cat": categorize(code, "", "")})
    for m in JS_CATCH.finditer(text):
        line, fn, _ = where(m.start())
        out.append({"path": rel, "line": line, "func": fn, "kind": "except", "cond": "", "exc": m.group(1) or "", "msg": "",
                    "code": None, "swallow": bool(m.group(2)), "cat": "error"})
    for m in re.finditer(r"AbortController|setTimeout\([^,]+,\s*\d{4,}\)|timeout\s*:", text):
        line, fn, _ = where(m.start())
        out.append({"path": rel, "line": line, "func": fn, "kind": "timeout", "cond": "", "exc": "", "msg": "", "code": None, "cat": "timeout"})
    for m in re.finditer(r"(?:process\.env|import\.meta\.env)\.([A-Z][A-Z0-9_]+)", text):
        line, fn, _ = where(m.start())
        out.append({"path": rel, "line": line, "func": fn, "kind": "env", "cond": "", "exc": "", "msg": m.group(1), "code": None, "cat": "config"})
    return out


# ---------------------------------------------------------------- architecture
LAYERS = [  # (layer, regex over the file text, which files, weight)
    ("entry", r"=\s*FastAPI\(|Flask\(__name__\)|express\(\)|uvicorn\.run\(|ThreadingHTTPServer\(|if __name__ == [\"']__main__[\"']:\s*\n\s*(?:main|app\.run|uvicorn)", r"\.(py|js|ts|mjs)$"),
    ("bootstrap", r"createRoot\(|ReactDOM\.render\(|createApp\(|hydrateRoot\(", r"\.(tsx|jsx|ts|js)$"),
    ("routing", r"APIRouter\(|include_router\(|createBrowserRouter|<Route[\s>]|useRoutes\(|express\.Router\(|app\.use\([\"']/", r"."),
    ("api", r"@\w+\.(?:get|post|put|patch|delete)\(\s*[\"']/|router\.(?:get|post|put|patch|delete)\(\s*[\"']/", r"."),
    ("data_access", r"create_engine|create_async_engine|sessionmaker|sqlite3\.connect|asyncpg\.create_pool|new Pool\(|def get_(?:db|session)\b|IndexedDB|indexedDB\.open", r"."),
    ("data_model", r"__tablename__|table=True|CREATE TABLE|class \w+\(Base\)|declarative_base\(", r"\.(py|sql)$"),
    ("auth", r"def (?:login|authenticate|create_access_token|verify_password|hash_password|get_current_user|require_role)\b|jwt\.(?:encode|decode)|OAuth2PasswordBearer|passlib|argon2|bcrypt", r"."),
    ("async", r"BackgroundTasks|asyncio\.create_task|APScheduler|BackgroundScheduler|celery|\brq\b|setInterval\(|threading\.Thread\(|Worker\(", r"."),
    ("realtime", r"WebSocket\(|@\w+\.websocket\(|new EventSource\(|[\"']text/event-stream", r"."),
    ("integrations", r"(?:requests|httpx|aiohttp)\.\w+\(\s*f?[\"']https?://(?!localhost|127)|googleapis\.com|import (?:openai|anthropic|boto3|stripe|redis)|from (?:openai|anthropic|google\.\w+|redis) import", r"."),
    ("error_handling", r"exception_handler|ErrorBoundary|componentDidCatch|@app\.errorhandler|onerror\s*=|window\.addEventListener\([\"']error", r"."),
    ("config", r"class \w+\(BaseSettings\)|os\.environ\.get\(|getenv\(|process\.env\.|import\.meta\.env\.", r"."),
]


def architecture(files: dict[str, str]) -> dict:
    layers: dict[str, list] = defaultdict(list)
    tables: dict[str, str] = {}
    for rel, text in files.items():
        if TEST.search(rel):
            continue
        for m in re.finditer(r"CREATE TABLE(?: IF NOT EXISTS)?\s+[\"`]?([A-Za-z_]\w*)", text, re.I):   # migrations count here
            tables.setdefault(m.group(1).lower(), f"{rel}:{text.count(chr(10), 0, m.start()) + 1}")
        if TOOLING.search(rel):
            continue
        for layer, rx, where in LAYERS:
            if re.search(where, rel) and (rel.endswith(CODE) or rel.endswith(".sql")):
                n = len(re.findall(rx, text))
                if n:
                    layers[layer].append((n, rel))
        for m in re.finditer(r"__tablename__\s*=\s*[\"'](\w+)[\"']", text):
            tables.setdefault(m.group(1).lower(), f"{rel}:{text.count(chr(10), 0, m.start()) + 1}")
    out = {k: [r for _, r in sorted(v, key=lambda x: (-x[0], len(x[1])))[:6]] for k, v in layers.items()}
    return {"layers": out, "tables": dict(list(tables.items())[:80])}


# what a root-cause investigation needs most, first: when a project has more points than the cap,
# the least telling ones (awaits, status checks) are the ones left out
PRIORITY = {"raise": 0, "error_response": 0, "env_required": 1, "env": 1, "except": 2, "promise_catch": 2, "reject": 2,
            "db_write": 3, "timeout": 3, "external": 3, "http_check": 4, "await": 5}


def extract(files: dict[str, str]) -> dict:
    points: list[dict] = []
    for rel, text in files.items():
        if TEST.search(rel) or not rel.endswith(CODE):
            continue
        try:
            if rel.endswith((".py", ".pyw")):
                pts = python_points(rel, text)
            else:   # only what can fail: routes are in the graph, awaits inside a try are handled
                pts = [p for p in js_points_v2(rel, text) if p["kind"] != "route" and not (p["kind"] == "await" and p.get("in_try"))]
        except RecursionError:
            pts = []
        points.extend(pts[:MAX_PER_FILE])
    if len(points) > MAX_POINTS:
        points.sort(key=lambda p: PRIORITY.get(p["kind"], 4))
        points = points[:MAX_POINTS]
    return {"faults": points, "arch": architecture(files)}


def js_points_v2(rel: str, text: str) -> list[dict]:
    """Lexer + block-structure scanner (yakovllm/jsscan.py), measured against the TypeScript AST."""
    from . import jsscan
    return jsscan.points(rel, text)
