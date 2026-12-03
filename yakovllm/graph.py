"""Knowledge graph of a project: what is defined where, and how the pieces are connected.

Nodes: project, file, test file, function, method, class, component, hook, API route, DB table,
environment variable, dependency, document.
Edges, each with a type, the file and line that prove it, a confidence (0-1) and how it was found:

    contains     project/file -> what is inside it                      (structure, 1.0)
    imports      file -> file                                           (AST / resolved import path)
    calls        function -> function                                   (AST call resolved through imports)
    renders      component -> component                                 (JSX <Name ...> resolved through imports)
    extends      class -> class
    handled_by   route -> function that serves it                       (decorator / Next.js route file)
    invokes      function -> route it calls over HTTP (fetch/axios)     (frontend -> backend)
    reads_from   function -> table                                      (ORM query / SQL SELECT)
    writes_to    function -> table                                      (ORM add/delete / SQL INSERT/UPDATE)
    maps_to      class -> table                                         (__tablename__)
    configured_by function -> env var                                   (os.environ / process.env)
    tested_by    function/route -> test function or test file
    depends_on   project -> dependency
    documents    doc -> file / symbol it names

Python is parsed with the ``ast`` module. JavaScript/TypeScript uses static analysis of import
statements (resolved to real files), call sites and JSX inside each function's line range.
A relation that is only a name match, never resolved, gets a low confidence and is marked "name".
"""
from __future__ import annotations

import ast
import hashlib
import json
import posixpath
import re
from collections import defaultdict, deque
from pathlib import Path

from . import facts

EDGE_TYPES = ["contains", "imports", "calls", "renders", "extends", "handled_by", "invokes", "reads_from",
              "writes_to", "maps_to", "configured_by", "tested_by", "depends_on", "documents"]
HOW = ["structure", "ast", "static", "name"]
TEST_FILE = facts.TEST_FILE
CODE_EXT = facts.PY_EXT | facts.JS_EXT
HTTP = ("get", "post", "put", "patch", "delete")
WRITE_VERBS = {"add", "add_all", "delete", "merge", "insert", "update", "bulk_save_objects", "bulk_insert_mappings",
               "create", "save", "upsert", "remove", "destroy", "execute_insert"}
SQL_WRITE = re.compile(r"\b(?:INSERT\s+INTO|UPDATE|DELETE\s+FROM)\s+[\"`]?([A-Za-z_]\w*)", re.I)
SQL_READ = re.compile(r"\b(?:FROM|JOIN)\s+[\"`]?([A-Za-z_]\w*)", re.I)
SQL_HINT = re.compile(r"\b(SELECT|INSERT|UPDATE|DELETE)\b", re.I)
ENV_PY = re.compile(r"""os\.(?:environ\.get|getenv|environ\.setdefault)\(\s*["']([A-Z][A-Z0-9_]+)["']|os\.environ\[\s*["']([A-Z][A-Z0-9_]+)["']\]""")
ENV_JS = re.compile(r"(?:process\.env|import\.meta\.env)\.([A-Z][A-Z0-9_]+)|process\.env\[\s*['\"]([A-Z][A-Z0-9_]+)['\"]\s*\]")
JS_IMPORT_FULL = re.compile(
    r"""import\s+(?:type\s+)?(?P<what>[\w$*{}\s,]+?)\s+from\s+['"](?P<src>[^'"]+)['"]|"""
    r"""(?:const|let|var)\s+(?P<what2>[\w${}\s,:]+?)\s*=\s*require\(\s*['"](?P<src2>[^'"]+)['"]\s*\)""")
JS_CALL = re.compile(r"(?<![\w$.])([A-Za-z_$][\w$]*)\s*(?:<[^<>()]*>)?\s*\(")
JS_NS_CALL = re.compile(r"(?<![\w$])([A-Za-z_$][\w$]*)\.([A-Za-z_$][\w$]*)\s*\(")
JSX_TAG = re.compile(r"<([A-Z][\w$]*)[\s/>]")
FETCH = re.compile(r"""(?:fetch|axios\.(get|post|put|patch|delete)|api\.(get|post|put|patch|delete)|request)\(\s*[`'"]([^`'"]*?/[^`'"]*)[`'"]""")
HTTP_CALL = re.compile(r"""(?<![\w$])([A-Za-z_$][\w$.]*)\s*(?:<[^()]*?>)?\(\s*[`'"]((?:\$\{[^}]+\})?(?:/|https?://)[^`'"]*)[`'"]""")
HTTP_CALLEE = re.compile(r"fetch|axios|api|request|http|client|^(get|post|put|patch|del|delete)$|\.(get|post|put|patch|delete)$")
HTTP_NOT = re.compile(r"navigat|push|redirect|href|route|link|replace|import|open|assign|location|sw|register|cache|url")
FETCH_METHOD = re.compile(r"""method\s*:\s*['"](GET|POST|PUT|PATCH|DELETE)['"]""", re.I)
DOC_REF = re.compile(r"`([^`\n]{3,80})`")
NEXT_ROUTE = re.compile(r"(?:^|/)(?:app|src/app)/(.*?)/route\.[jt]sx?$")
NEXT_PAGES_API = re.compile(r"(?:^|/)pages/api/(.*?)\.[jt]sx?$")
COMMON_METHODS = {"update", "append", "items", "values", "write", "close", "flush", "start", "commit", "query", "filter",
                  "first", "count", "clear", "split", "strip", "format", "replace", "encode", "decode", "lower", "upper",
                  "extend", "insert", "remove", "index", "result", "submit", "shutdown", "cancel", "render", "setup",
                  "teardown", "connect", "execute", "fetchall", "fetchone", "scalar", "scalars", "refresh", "delete",
                  "dumps", "loads", "match", "group", "sleep", "join", "debug", "error", "warning", "info", "setdefault"}
STDLIB_NAMES = {"re", "os", "json", "time", "math", "sys", "random", "logging", "datetime", "threading", "subprocess",
                "shutil", "pathlib", "itertools", "functools", "collections", "hashlib", "base64", "uuid", "asyncio"}
JS_KEYWORDS = {"if", "for", "while", "switch", "catch", "function", "return", "typeof", "await", "new", "super",
               "import", "require", "console", "setTimeout", "setInterval", "Promise", "Array", "Object", "String",
               "Number", "Boolean", "Date", "Math", "JSON", "Error", "Map", "Set", "parseInt", "parseFloat"}


class Builder:
    def __init__(self, repo: str):
        self.repo = repo
        self.nodes: list[dict] = []
        self.index: dict[str, int] = {}
        self.edges: dict[tuple, list] = {}
        self.paths: list[str] = []
        self.path_ix: dict[str, int] = {}

    def node(self, nid: str, t: str, name: str, path: str = "", line: int = 0, end: int = 0, **extra) -> int:
        if nid in self.index:
            return self.index[nid]
        self.index[nid] = len(self.nodes)
        self.nodes.append({"id": nid, "t": t, "n": name, "p": path, "l": line, "e": end, **extra})
        return self.index[nid]

    def edge(self, s: int, d: int, t: str, path: str, line: int, conf: float, how: str) -> None:
        if s == d:
            return
        key = (s, d, t)
        if path not in self.path_ix:
            self.path_ix[path] = len(self.paths)
            self.paths.append(path)
        old = self.edges.get(key)
        if old is None or conf > old[4]:
            self.edges[key] = [s, d, EDGE_TYPES.index(t), self.path_ix[path], line, round(conf, 2), HOW.index(how)]

    def to_dict(self) -> dict:
        return {"nodes": self.nodes, "paths": self.paths, "edges": list(self.edges.values())}


# ---------------------------------------------------------------- helpers
def _module_of(rel: str) -> str:
    p = rel[:-3] if rel.endswith(".py") else rel.rsplit(".", 1)[0]
    if p.endswith("/__init__"):
        p = p[: -len("/__init__")]
    return p.replace("/", ".")


def _route_key(method: str, path: str) -> str:
    """Normalise a route so a frontend call can meet the backend handler: params become {}."""
    path = re.sub(r"\$\{[^}]*\}|\{[^}]*\}|:[A-Za-z_]\w*|\[[^\]]+\]|<[^>]+>", "{}", path.split("?")[0])
    path = re.sub(r"https?://[^/]+", "", path)
    path = re.sub(r"(?<=[\w-])\{\}", "", path).rstrip("/") or "/"
    return f"{method.upper()} {path}"


def _strip_prefix_match(call_path: str, route_path: str) -> bool:
    """A frontend call '/api/items/{}' matches a backend route '/items/{}' mounted under a prefix."""
    if call_path == route_path:
        return True
    a, b = sorted((call_path, route_path), key=len)
    # one side carries a mount prefix (/api, /api/v1) the other doesn't
    prefix = b[: len(b) - len(a)]
    return a not in ("/", "/{}") and b.endswith(a) and prefix.count("/") <= 2 and "{}" not in prefix


def _call_args(text: str, pos: int, limit: int = 600) -> str:
    """The rest of a call's arguments from `pos` (inside the parentheses) to its closing ')'."""
    depth = 1
    for i in range(pos, min(len(text), pos + limit)):
        ch = text[i]
        if ch in "([{":
            depth += 1
        elif ch in ")]}":
            depth -= 1
            if depth == 0:
                return text[pos:i]
    return text[pos:pos + limit]


def fingerprint(body: str) -> str | None:
    """Normalised hash of a function body, to find copy-pasted code (>= 8 meaningful lines)."""
    lines = [re.sub(r"\s+", " ", re.sub(r"#.*|//.*", "", ln)).strip() for ln in body.split("\n")]
    lines = [ln for ln in lines if ln and ln not in ("{", "}", "};", ")", "]")]
    if len(lines) < 8:
        return None
    norm = "\n".join(lines[1:])  # skip the def line: same body under another name is still a copy
    norm = re.sub(r"[\"'][^\"']*[\"']", "S", norm)
    return hashlib.sha1(norm.encode()).hexdigest()[:16]


# ---------------------------------------------------------------- Python
class PyFile:
    def __init__(self, rel: str, text: str):
        self.rel, self.text = rel, text
        self.lines = text.split("\n")
        try:
            self.tree = ast.parse(text)
        except (SyntaxError, ValueError):
            self.tree = None
        self.defs: dict[str, tuple] = {}        # qual -> (kind, node, owner)
        self.top: dict[str, str] = {}           # top-level name -> qual
        self.imports: dict[str, tuple] = {}     # local name -> (module, attr or None)
        self.module_imports: list[tuple] = []   # (module, line)
        self.tables: dict[str, str] = {}        # class name -> table name
        if self.tree:
            self._scan()

    def _scan(self) -> None:
        pkg = _module_of(self.rel).rsplit(".", 1)[0] if "." in _module_of(self.rel) else ""
        is_init = self.rel.endswith("__init__.py")
        if is_init:
            pkg = _module_of(self.rel)
        for n in ast.walk(self.tree):
            if isinstance(n, ast.Import):
                for a in n.names:
                    self.imports[(a.asname or a.name).split(".")[0] if not a.asname else a.asname] = (a.name, None)
                    self.module_imports.append((a.name, n.lineno))
            elif isinstance(n, ast.ImportFrom):
                mod = n.module or ""
                if n.level:
                    base = pkg.split(".") if pkg else []
                    base = base[: len(base) - (n.level - 1)] if n.level > 1 else base
                    mod = ".".join([*base, mod] if mod else base)
                self.module_imports.append((mod, n.lineno))
                for a in n.names:
                    self.imports[a.asname or a.name] = (mod, a.name)

        def visit(body, owner):
            for n in body:
                if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef)):
                    qual = f"{owner}.{n.name}" if owner else n.name
                    self.defs[qual] = ("method" if owner else "function", n, owner)
                    if not owner:
                        self.top[n.name] = qual
                elif isinstance(n, ast.ClassDef):
                    self.defs[n.name] = ("class", n, None)
                    self.top[n.name] = n.name
                    for st in n.body:
                        if isinstance(st, ast.Assign) and any(getattr(t, "id", "") == "__tablename__" for t in st.targets):
                            if isinstance(st.value, ast.Constant) and isinstance(st.value.value, str):
                                self.tables[n.name] = st.value.value
                    visit(n.body, n.name)
        visit(self.tree.body, None)


def _py_graph(b: Builder, files: dict[str, str], file_ix: dict[str, int]) -> dict:
    py = {rel: PyFile(rel, t) for rel, t in files.items() if rel.endswith((".py", ".pyw"))}
    # module name -> file; also suffixes so "app.models" finds "backend/app/models.py"
    mod_file: dict[str, str] = {}
    for rel in py:
        m = _module_of(rel)
        parts = m.split(".")
        for i in range(len(parts)):
            mod_file.setdefault(".".join(parts[i:]), rel)

    def resolve_module(mod: str) -> str | None:
        return mod_file.get(mod) if mod else None

    sym_ix: dict[tuple[str, str], int] = {}
    model_classes: dict[str, int] = {}   # class name -> node of the table it maps to
    routes: list[tuple[int, str]] = []
    out = {"fp": {}, "routes": {}, "funcs": []}
    for rel, f in py.items():
        if not f.tree:
            continue
        is_test = bool(TEST_FILE.search(rel))
        for qual, (kind, n, owner) in f.defs.items():
            end = getattr(n, "end_lineno", n.lineno)
            k = "test" if is_test and kind != "class" and n.name.startswith("test") else kind
            i = b.node(f"{b.repo}:{rel}::{qual}", k, qual, rel, n.lineno, end)
            sym_ix[(rel, qual)] = i
            b.edge(file_ix[rel], i, "contains", rel, n.lineno, 1.0, "structure")
            if kind != "class":
                out["funcs"].append(i)
                fp = fingerprint("\n".join(f.lines[n.lineno - 1:end]))
                if fp:
                    out["fp"].setdefault(fp, [rel, n.lineno, qual])
        for cls, table in f.tables.items():
            t = b.node(f"{b.repo}:table:{table.lower()}", "table", table)
            b.edge(sym_ix[(rel, cls)], t, "maps_to", rel, f.defs[cls][1].lineno, 1.0, "ast")
            model_classes[cls] = t

    # methods whose name is defined exactly once in the project: obj.name(...) very likely means it
    meth_count: dict[str, list[int]] = defaultdict(list)
    for (rel, qual), i in sym_ix.items():
        if "." in qual and not TEST_FILE.search(rel):
            meth_count[qual.rsplit(".", 1)[1]].append(i)
    unique_meth = {m: v[0] for m, v in meth_count.items() if len(v) == 1 and len(m) >= 5
                   and m not in COMMON_METHODS and not m.startswith("__")}

    def resolve_name(f: PyFile, name: str, attr: str | None = None) -> tuple[int, float] | None:
        """A called name -> (node, confidence)."""
        if attr is None and name in f.top:
            return sym_ix.get((f.rel, f.top[name])), 0.95
        if name in f.imports:
            mod, what = f.imports[name]
            if what is None:  # import pkg.mod as name ; name.attr()
                target = resolve_module(mod)
                if target and attr and attr in py[target].top:
                    return sym_ix.get((target, py[target].top[attr])), 0.9
                return None
            target = resolve_module(mod)
            if target and what in py[target].top:
                q = py[target].top[what]
                if attr and f"{q}.{attr}" in py[target].defs:
                    return sym_ix.get((target, f"{q}.{attr}")), 0.85
                return (sym_ix.get((target, q)), 0.9) if not attr else None
            sub = resolve_module(f"{mod}.{what}")  # from pkg import module ; module.f()
            if sub and attr and attr in py[sub].top:
                return sym_ix.get((sub, py[sub].top[attr])), 0.9
        return None

    for rel, f in py.items():
        if not f.tree:
            continue
        for mod, line in f.module_imports:
            t = resolve_module(mod)
            if t and t != rel:
                b.edge(file_ix[rel], file_ix[t], "imports", rel, line, 1.0, "ast")
        for qual, (kind, n, owner) in f.defs.items():
            src = sym_ix[(rel, qual)]
            if kind == "class":
                for base in n.bases:
                    nm = base.id if isinstance(base, ast.Name) else base.attr if isinstance(base, ast.Attribute) else None
                    r = resolve_name(f, nm) if nm else None
                    if r and r[0] is not None:
                        b.edge(src, r[0], "extends", rel, n.lineno, r[1], "ast")
                continue
            # routes from decorators: @app.get("/x"), @router.post("/y")
            for d in n.decorator_list:
                if isinstance(d, ast.Call) and isinstance(d.func, ast.Attribute) and d.func.attr in HTTP + ("route", "api_route", "websocket"):
                    if d.args and isinstance(d.args[0], ast.Constant) and isinstance(d.args[0].value, str):
                        meth = d.func.attr.upper() if d.func.attr in HTTP else "ANY"
                        key = _route_key(meth, d.args[0].value)
                        r = b.node(f"{b.repo}:route:{key}", "route", key, rel, d.lineno, d.lineno)
                        b.edge(r, src, "handled_by", rel, d.lineno, 1.0, "ast")
                        b.edge(file_ix[rel], r, "contains", rel, d.lineno, 1.0, "structure")
                        routes.append((r, key))
            nested_defs = {id(x) for x in ast.walk(n) if isinstance(x, (ast.FunctionDef, ast.AsyncFunctionDef)) and x is not n}
            for c in ast.walk(n):
                if id(c) in nested_defs:
                    continue
                if isinstance(c, ast.Call):
                    fn = c.func
                    r = None
                    if isinstance(fn, ast.Name):
                        r = resolve_name(f, fn.id)
                        if r is None and fn.id in model_classes:
                            b.edge(src, model_classes[fn.id], "writes_to", rel, c.lineno, 0.6, "ast")
                    elif isinstance(fn, ast.Attribute):
                        v = fn.value
                        if isinstance(v, ast.Name) and v.id in ("self", "cls") and owner:
                            q = f"{owner}.{fn.attr}"
                            if q in f.defs:
                                r = (sym_ix.get((rel, q)), 0.9)
                        elif isinstance(v, ast.Name):
                            r = resolve_name(f, v.id, fn.attr)
                        if r is None and fn.attr in unique_meth and not (isinstance(v, ast.Name) and (v.id in f.imports or v.id in STDLIB_NAMES)):
                            b.edge(src, unique_meth[fn.attr], "calls", rel, c.lineno, 0.55, "name")
                        # ORM: session.add(Model(...)), session.query(Model), select(Model)
                        args = [a.id for a in c.args if isinstance(a, ast.Name)] + \
                               [a.func.id for a in c.args if isinstance(a, ast.Call) and isinstance(a.func, ast.Name)]
                        for a in args:
                            if a in model_classes:
                                et = "writes_to" if fn.attr in WRITE_VERBS else "reads_from"
                                b.edge(src, model_classes[a], et, rel, c.lineno, 0.85, "ast")
                    if r and r[0] is not None:
                        b.edge(src, r[0], "calls", rel, c.lineno, r[1], "ast")
                    # tests hitting an HTTP route: client.get("/items")
                    if kind in ("function", "method") and isinstance(fn, ast.Attribute) and fn.attr in HTTP \
                            and c.args and isinstance(c.args[0], ast.Constant) and isinstance(c.args[0].value, str) \
                            and c.args[0].value.startswith("/") and TEST_FILE.search(rel):
                        out.setdefault("test_http", []).append((src, _route_key(fn.attr, c.args[0].value), rel, c.lineno))
                elif isinstance(c, ast.Name) and c.id in model_classes and isinstance(c.ctx, ast.Load):
                    b.edge(src, model_classes[c.id], "reads_from", rel, getattr(c, "lineno", n.lineno), 0.5, "ast")
                elif isinstance(c, ast.Constant) and isinstance(c.value, str) and SQL_HINT.search(c.value):
                    _sql_edges(b, src, c.value, rel, getattr(c, "lineno", n.lineno))
                elif isinstance(c, ast.JoinedStr):
                    s = "".join(p.value for p in c.values if isinstance(p, ast.Constant) and isinstance(p.value, str))
                    if SQL_HINT.search(s):
                        _sql_edges(b, src, s, rel, getattr(c, "lineno", n.lineno))
            body = "\n".join(f.lines[n.lineno - 1:getattr(n, "end_lineno", n.lineno)])
            for m in ENV_PY.finditer(body):
                name = m.group(1) or m.group(2)
                e = b.node(f"{b.repo}:env:{name}", "env", name)
                b.edge(src, e, "configured_by", rel, n.lineno + body[:m.start()].count("\n"), 1.0, "ast")
    out["routes"] = {key: r for r, key in routes}
    return out


def _sql_edges(b: Builder, src: int, sql: str, rel: str, line: int) -> None:
    if not re.search(r"\b(SELECT|INSERT|UPDATE|DELETE)\b[\s\S]{0,400}\b(FROM|INTO|SET|WHERE)\b", sql, re.I):
        return
    written = set()
    for m in SQL_WRITE.finditer(sql):
        t = b.node(f"{b.repo}:table:{m.group(1).lower()}", "table", m.group(1))
        b.edge(src, t, "writes_to", rel, line, 0.8, "static")
        written.add(m.group(1).lower())
    for m in SQL_READ.finditer(sql):
        name = m.group(1).lower()
        if name in written or name in ("select", "the", "where", "set", "values", "json_each", "unnest", "generate_series"):
            continue
        t = b.node(f"{b.repo}:table:{name}", "table", m.group(1))
        b.edge(src, t, "reads_from", rel, line, 0.75, "static")


# ---------------------------------------------------------------- JavaScript / TypeScript
JS_RESOLVE_EXT = ["", ".ts", ".tsx", ".js", ".jsx", ".mjs", "/index.ts", "/index.tsx", "/index.js", "/index.jsx"]


def _js_resolve(rel: str, src: str, files: dict[str, str]) -> str | None:
    if src.startswith("."):
        base = posixpath.normpath(posixpath.join(posixpath.dirname(rel), src))
        cands = [base]
    elif src.startswith(("@/", "~/")):
        # common alias: "@/x" -> "<app root>/src/x" or "<app root>/x"
        root = rel.split("/src/")[0] + "/src" if "/src/" in rel else ("src" if rel.startswith("src/") else posixpath.dirname(rel).split("/")[0])
        cands = [posixpath.join(root, src[2:]), posixpath.join(rel.split("/")[0], src[2:]), src[2:], "src/" + src[2:]]
    else:
        return None
    for c in cands:
        for ext in JS_RESOLVE_EXT:
            if c + ext in files:
                return c + ext
    return None


def _js_graph(b: Builder, files: dict[str, str], file_ix: dict[str, int], out: dict) -> None:
    js = {rel: t for rel, t in files.items() if rel.endswith(tuple(facts.JS_EXT)) and not rel.endswith((".min.js", ".d.ts"))}
    syms: dict[str, list[dict]] = {}
    exported: dict[str, dict[str, int]] = defaultdict(dict)   # file -> name -> node
    for rel, text in js.items():
        try:
            ss, _ = facts.js_symbols(rel, text)
        except Exception:  # noqa: BLE001
            ss = []
        ss = [s for s in ss if s["kind"] != "route"]
        syms[rel] = ss
        is_test = bool(TEST_FILE.search(rel))
        lines = text.split("\n")
        for s in ss:
            k = "test" if is_test and s["kind"] in ("function",) else s["kind"]
            i = b.node(f"{b.repo}:{rel}::{s['qual']}", k, s["qual"], rel, s["start"], s["end"])
            s["_i"] = i
            b.edge(file_ix[rel], i, "contains", rel, s["start"], 1.0, "structure")
            if s["kind"] != "method":
                exported[rel][s["name"]] = i
            if s["kind"] in ("function", "method", "component", "hook"):
                out["funcs"].append(i)
                fp = fingerprint("\n".join(lines[s["start"] - 1:s["end"]]))
                if fp:
                    out["fp"].setdefault(fp, [rel, s["start"], s["qual"]])
        # Next.js route handlers: app/api/x/route.ts exports GET/POST
        m = NEXT_ROUTE.search(rel) or NEXT_PAGES_API.search(rel)
        if m:
            url = "/" + re.sub(r"\([^)]*\)/?", "", m.group(1))
            if NEXT_PAGES_API.search(rel):
                url = "/api/" + m.group(1)
            for s in ss:
                if s["name"] in ("GET", "POST", "PUT", "PATCH", "DELETE", "handler", "default"):
                    meth = s["name"] if s["name"].isupper() else "ANY"
                    key = _route_key(meth, url)
                    r = b.node(f"{b.repo}:route:{key}", "route", key, rel, s["start"], s["start"])
                    b.edge(r, s["_i"], "handled_by", rel, s["start"], 1.0, "static")
                    b.edge(file_ix[rel], r, "contains", rel, s["start"], 1.0, "structure")
                    out["routes"][key] = r
        # Express: app.get('/x', handler)
        for m in re.finditer(r"""\b(?:app|router|server)\.(get|post|put|patch|delete)\(\s*['"`]([^'"`]+)['"`]\s*,\s*([A-Za-z_$][\w$]*)?""", text):
            key = _route_key(m.group(1), m.group(2))
            line = text.count("\n", 0, m.start()) + 1
            r = b.node(f"{b.repo}:route:{key}", "route", key, rel, line, line)
            b.edge(file_ix[rel], r, "contains", rel, line, 1.0, "structure")
            out["routes"][key] = r
            if m.group(3) and m.group(3) in exported[rel]:
                b.edge(r, exported[rel][m.group(3)], "handled_by", rel, line, 0.9, "static")

    for rel, text in js.items():
        lines = text.split("\n")
        imported: dict[str, tuple[str, str]] = {}   # local -> (file, exported name or '*')
        for m in JS_IMPORT_FULL.finditer(text):
            src = m.group("src") or m.group("src2")
            what = m.group("what") or m.group("what2") or ""
            target = _js_resolve(rel, src, js)
            line = text.count("\n", 0, m.start()) + 1
            if not target:
                continue
            b.edge(file_ix[rel], file_ix[target], "imports", rel, line, 1.0, "static")
            what = what.strip()
            ns = re.match(r"\*\s+as\s+([\w$]+)", what)
            if ns:
                imported[ns.group(1)] = (target, "*")
                continue
            default = re.match(r"([\w$]+)\s*(?:,|$)", what)
            if default and not what.startswith("{"):
                imported[default.group(1)] = (target, "default")
            br = re.search(r"\{([^}]*)\}", what)
            if br:
                for part in br.group(1).split(","):
                    part = part.strip().replace("type ", "")
                    if not part:
                        continue
                    pm = re.match(r"([\w$]+)(?:\s+as\s+([\w$]+)|\s*:\s*([\w$]+))?", part)
                    if pm:
                        imported[pm.group(2) or pm.group(3) or pm.group(1)] = (target, pm.group(1))

        def resolve(name: str, ns_attr: str | None = None) -> tuple[int, float] | None:
            if ns_attr is None and name in exported[rel]:
                return exported[rel][name], 0.85
            if name in imported:
                f, what = imported[name]
                if what == "*" and ns_attr:
                    return (exported[f][ns_attr], 0.85) if ns_attr in exported[f] else None
                if ns_attr:
                    return None
                if what == "default":
                    # default export: the component/function named like the file, or the only one
                    stem = Path(f).stem
                    cand = exported[f].get(name) or exported[f].get(stem)
                    if cand is None and len(exported[f]) == 1:
                        cand = next(iter(exported[f].values()))
                    return (cand, 0.8) if cand is not None else None
                return (exported[f][what], 0.9) if what in exported[f] else None
            return None

        # HTTP calls anywhere in the file (also inside `api = {...}` objects), attributed to the
        # innermost function around them, or to the file
        for m in HTTP_CALL.finditer(text):
            callee = m.group(1)
            low = callee.lower()
            if not HTTP_CALLEE.search(low) or HTTP_NOT.search(low):
                continue
            line = text.count("\n", 0, m.start()) + 1
            mm = re.search(r"(post|put|patch|delete)$", low)
            meth = mm.group(1).upper() if mm else ""
            if not meth:
                near = FETCH_METHOD.search(_call_args(text, m.end()))
                meth = near.group(1).upper() if near else "GET"
            url = re.sub(r"^\$\{[^}]+\}", "", m.group(2))
            url = re.sub(r"^https?://[^/]+", "", url)
            if not url.startswith("/"):
                continue
            around = [x for x in syms.get(rel, []) if x["start"] <= line <= x["end"] and "_i" in x]
            owner = min(around, key=lambda x: x["end"] - x["start"])["_i"] if around else file_ix[rel]
            out.setdefault("calls_http", []).append((owner, _route_key(meth, url), rel, line))

        for s in syms.get(rel, []):
            if s["kind"] not in ("function", "method", "component", "hook", "class"):
                continue
            src = s["_i"]
            body = "\n".join(lines[s["start"] - 1:s["end"]])
            body_nodef = body.split("\n", 1)[1] if "\n" in body else ""
            off = s["start"] + 1
            for m in JS_CALL.finditer(body_nodef):
                nm = m.group(1)
                if nm in JS_KEYWORDS or nm == s["name"]:
                    continue
                r = resolve(nm)
                if r:
                    b.edge(src, r[0], "calls", rel, off + body_nodef.count("\n", 0, m.start()), r[1], "static")
            for m in JS_NS_CALL.finditer(body_nodef):
                r = resolve(m.group(1), m.group(2))
                if r:
                    b.edge(src, r[0], "calls", rel, off + body_nodef.count("\n", 0, m.start()), r[1], "static")
            for m in JSX_TAG.finditer(body_nodef):
                r = resolve(m.group(1))
                if r:
                    b.edge(src, r[0], "renders", rel, off + body_nodef.count("\n", 0, m.start()), r[1], "static")
            for m in ENV_JS.finditer(body):
                name = m.group(1) or m.group(2)
                e = b.node(f"{b.repo}:env:{name}", "env", name)
                b.edge(src, e, "configured_by", rel, s["start"] + body.count("\n", 0, m.start()), 1.0, "static")
            if SQL_HINT.search(body):
                for m in re.finditer(r"`([^`]*)`|'([^'\n]*)'|\"([^\"\n]*)\"", body):
                    sql = m.group(1) or m.group(2) or m.group(3) or ""
                    if SQL_HINT.search(sql):
                        _sql_edges(b, src, sql, rel, s["start"] + body.count("\n", 0, m.start()))


# ---------------------------------------------------------------- project level
def build(repo: str, title: str, files: dict[str, str], deps: dict | None = None) -> dict:
    b = Builder(repo)
    proj = b.node(repo, "project", title)
    file_ix: dict[str, int] = {}
    for rel in files:
        ext = Path(rel).suffix.lower()
        if ext in CODE_EXT or ext in (".md", ".sql", ".java", ".kt"):
            t = "test_file" if TEST_FILE.search(rel) else "doc" if ext == ".md" else "file"
            file_ix[rel] = b.node(f"{repo}:{rel}", t, Path(rel).name, rel, 1, files[rel].count("\n") + 1)
            b.edge(proj, file_ix[rel], "contains", rel, 1, 1.0, "structure")
    out = _py_graph(b, files, file_ix)
    _js_graph(b, files, file_ix, out)

    # frontend -> backend: an HTTP call meets the route that serves it
    routes = out["routes"]
    for src, key, rel, line in out.get("calls_http", []):
        meth, path = key.split(" ", 1)
        for rkey, r in routes.items():
            rm, rp = rkey.split(" ", 1)
            if (rm == meth or rm == "ANY") and _strip_prefix_match(path, rp):
                b.edge(src, r, "invokes", rel, line, 0.8 if path == rp else 0.6, "static")
    for src, key, rel, line in out.get("test_http", []):
        meth, path = key.split(" ", 1)
        for rkey, r in routes.items():
            rm, rp = rkey.split(" ", 1)
            if (rm == meth or rm == "ANY") and _strip_prefix_match(path, rp):
                b.edge(r, src, "tested_by", rel, line, 0.85, "ast")

    # tested_by: a test that calls a function tests it (call proven: AST/static; by name: weaker)
    for (s, d, t), e in list(b.edges.items()):
        if t in ("calls", "renders") and b.nodes[s]["t"] in ("test", "function", "method") \
                and TEST_FILE.search(b.nodes[s]["p"]) and not TEST_FILE.search(b.nodes[d]["p"]):
            b.edge(d, s, "tested_by", b.nodes[s]["p"], e[4], e[5], HOW[e[6]])
    # endpoints a test file names by path (helpers, f-strings, other HTTP clients): weaker evidence
    for key, r in out["routes"].items():
        if any(e[0] == r and e[2] == EDGE_TYPES.index("tested_by") for e in b.edges.values()):
            continue
        stem = re.sub(r"/\{\}.*$", "", key.split(" ", 1)[1]).rstrip("/")
        if len(stem) < 4 or stem.count("/") < 1:
            continue
        rx = re.compile(re.escape(stem) + r"(?![\w-])")
        for rel, txt in files.items():
            if TEST_FILE.search(rel) and rel in file_ix and rx.search(txt):
                b.edge(r, file_ix[rel], "tested_by", rel, txt.count("\n", 0, rx.search(txt).start()) + 1, 0.6, "name")
                break

    # by name, for symbols no resolved test reaches (e.g. tests that import through a package)
    tested = {s for (s, d, t) in b.edges if t == "tested_by"}
    test_text = {rel: txt for rel, txt in files.items() if TEST_FILE.search(rel) and rel in file_ix}
    word = re.compile(r"[A-Za-z_$][\w$]{3,}")
    test_words = {rel: set(word.findall(txt)) for rel, txt in test_text.items()}
    for i, n in enumerate(b.nodes):
        if n["t"] in ("function", "method", "class", "component", "hook") and i not in tested and not TEST_FILE.search(n["p"]):
            name = n["n"].split(".")[-1]
            if len(name) < 5:
                continue
            for rel, ws in test_words.items():
                if name in ws:
                    b.edge(i, file_ix[rel], "tested_by", rel, 1, 0.45, "name")

    # documents: a markdown file that names a real file or symbol in backticks
    by_name: dict[str, list[int]] = defaultdict(list)
    for i, n in enumerate(b.nodes):
        if n["t"] in ("function", "method", "class", "component", "hook", "route"):
            by_name[n["n"].split(".")[-1]].append(i)
    out["doc_refs"] = []
    for rel, text in files.items():
        if not rel.endswith(".md"):
            continue
        for m in DOC_REF.finditer(text):
            ref = m.group(1).strip().rstrip("()")
            line = text.count("\n", 0, m.start()) + 1
            path_like = re.fullmatch(r"[\w./-]+\.(py|ts|tsx|js|jsx|json|yml|yaml|toml|sql|md|html|css)", ref)
            if path_like:
                hit = ref if ref in file_ix else next((p for p in file_ix if p.endswith("/" + ref)), None)
                if hit:
                    b.edge(file_ix[rel], file_ix[hit], "documents", rel, line, 0.9, "static")
                else:
                    out["doc_refs"].append([rel, line, ref])
            elif re.fullmatch(r"[A-Za-z_][\w]{3,}", ref) and len(by_name.get(ref, [])) == 1:
                b.edge(file_ix[rel], by_name[ref][0], "documents", rel, line, 0.7, "static")

    for kind, names in (deps or {}).items():
        for name in names[:60]:
            d = b.node(f"dep:{name.lower()}", "dependency", name)
            b.edge(proj, d, "depends_on", kind, 0, 1.0, "structure")

    g = b.to_dict()
    g["fp"] = out["fp"]
    g["missing_doc_refs"] = out["doc_refs"][:40]
    return g


# ---------------------------------------------------------------- query side
MAX_IMPACT_VISITS = 3000   # nodes one impact analysis may expand: bounds its time and memory
RISK_TYPE = {"route": 1.0, "class": 0.8, "component": 0.7, "function": 0.6, "method": 0.6, "hook": 0.6, "table": 0.9,
             "env": 0.5, "file": 0.4, "test": 0.1, "test_file": 0.1}
# when X changes, these relations carry the change to the *source* of the edge
REVERSE_IMPACT = {"calls": "calls it", "renders": "renders it", "extends": "inherits from it",
                  "handled_by": "is served by it", "invokes": "calls this endpoint", "imports": "imports it"}


PLAIN_WORDS = {"change", "changes", "breaks", "which", "where", "parts", "affected", "would", "calls", "called", "about",
               "there", "these", "those", "function", "method", "class", "files", "after", "before", "happens", "should",
               "could", "depends", "using", "things", "their", "every", "change?", "remove", "delete", "rename", "replace"}


class Graph:
    """All projects' graphs merged, with adjacency both ways."""

    def __init__(self, data: dict):
        self.data = data
        self.nodes: list[dict] = []
        self.out: list[list[tuple]] = []
        self.inc: list[list[tuple]] = []
        self.by_id: dict[str, int] = {}
        self.by_name: dict[str, list[int]] = defaultdict(list)
        for repo, g in (data.get("repos") or {}).items():
            base = len(self.nodes)
            local = {}
            for j, n in enumerate(g["nodes"]):
                if n["id"] in self.by_id:  # shared nodes (dependencies) across projects
                    local[j] = self.by_id[n["id"]]
                    continue
                local[j] = len(self.nodes)
                self.by_id[n["id"]] = len(self.nodes)
                self.nodes.append({**n, "repo": repo})
                self.out.append([])
                self.inc.append([])
                key = n["n"].split(".")[-1].lower()
                self.by_name[key].append(len(self.nodes) - 1)
                if "." in n["n"]:
                    self.by_name[n["n"].lower()].append(len(self.nodes) - 1)
            paths = g["paths"]
            for s, d, t, p, line, conf, how in g["edges"]:
                e = (local[s], local[d], EDGE_TYPES[t], paths[p], line, conf, HOW[how])
                self.out[local[s]].append(e)
                self.inc[local[d]].append(e)
            del base

    @classmethod
    def load(cls, path: str | Path) -> "Graph":
        try:
            return cls(json.loads(Path(path).read_text(encoding="utf-8")))
        except (OSError, ValueError):
            return cls({})

    def __len__(self) -> int:
        return len(self.nodes)

    def stats(self) -> dict:
        from collections import Counter
        nt = Counter(n["t"] for n in self.nodes)
        et = Counter(e[2] for es in self.out for e in es)
        return {"nodes": len(self.nodes), "edges": sum(et.values()), "node_types": dict(nt.most_common()),
                "edge_types": dict(et.most_common())}

    def find(self, text: str, repos: list[str] | None = None, limit: int = 3, loose: bool = False) -> list[int]:
        """Code names in the question -> nodes. Only things that look like code count: `backticked`,
        snake_case, camelCase / PascalCase with an inner capital, dotted names, file names, HTTP routes.
        Plain words ("sync", "Ignore") never do, so ordinary questions don't pull in analysis noise."""
        found: list[int] = []
        for r in re.finditer(r"\b(GET|POST|PUT|PATCH|DELETE)\s+(/[\w/{}.:-]*)", text, re.I):
            for i in self.by_name.get(_route_key(r.group(1), r.group(2)).lower(), []):
                if i not in found:
                    found.append(i)
        # a bare endpoint path ("/me/audit", "/api/orders/{id}") names the routes that serve it, any method
        if not found:
            for r in re.finditer(r"(?<![\w.])(/(?:api/)?[a-z][\w-]*(?:/[\w{}:-]+)*)", text):
                want = _route_key("GET", r.group(1)).split(" ", 1)[1]
                for i, n in enumerate(self.nodes):
                    if n["t"] == "route" and (not repos or n["repo"] in repos):
                        rp = n["n"].split(" ", 1)[1]
                        if rp == want or (len(want) > 3 and _strip_prefix_match(want, rp) and want.endswith(rp)):
                            if i not in found:
                                found.append(i)
                if len(found) >= limit:
                    break
        ticked = set(re.findall(r"`([^`\s]{3,80})`", text))
        cands = set(ticked)
        cands |= {m.group(0) for m in re.finditer(r"[\w./-]+\.(?:py|ts|tsx|js|jsx)\b", text)}
        for m in re.finditer(r"(?<![\w$])[A-Za-z_$][\w$]*(?:\.[A-Za-z_$][\w$]*)?", text):
            w = m.group(0)
            if "_" in w.strip("_") or "." in w or re.search(r"[a-z][A-Z]", w):
                cands.add(w)
            elif loose and len(w) >= 5 and w.lower() not in PLAIN_WORDS:
                cands.add(w)  # the question is explicitly about code ("what breaks if I change tokenize?")
        for c in sorted(cands, key=len, reverse=True):
            c = c.rstrip("()")
            if len(c) < 4:
                continue
            if re.search(r"\.(py|ts|tsx|js|jsx)$", c):
                hits = [i for i, n in enumerate(self.nodes) if n["t"] in ("file", "test_file") and (n["p"] == c or n["p"].endswith("/" + c))]
            else:
                hits = self.by_name.get(c.lower(), []) or self.by_name.get(c.split(".")[-1].lower(), [])
                if not hits or (len(hits) > 6 and c not in ticked):
                    continue  # a name defined everywhere (`render`, `main`) says nothing about which one
            hits = [i for i in hits if (not repos or self.nodes[i]["repo"] in repos)
                    and self.nodes[i]["t"] not in ("project", "dependency", "doc", "env")]
            hits.sort(key=lambda i: (self.nodes[i]["t"] in ("test", "test_file"), -len(self.inc[i])))
            for i in hits[:2]:
                if i not in found:
                    found.append(i)
            if len(found) >= limit:
                break
        return found[:limit]

    def label(self, i: int) -> str:
        n = self.nodes[i]
        where = f" ({n['p']}:{n['l']})" if n.get("p") and n.get("l") else (f" ({n['p']})" if n.get("p") else "")
        return f"{n['t']} {n['n']}{where}"

    def impact(self, starts: list[int], max_depth: int = 4, limit: int = 40) -> dict:
        """What may be affected if the start nodes change: walk the relations backwards.

        Each affected node gets its distance, the chain of relations that reaches it, the evidence
        (file:line) of the last hop, a confidence (product of the hops), a risk score, and whether
        the dependency is proven statically or only possible at runtime."""
        best: dict[int, dict] = {}
        q = deque()
        for s in starts:
            best[s] = {"dist": 0, "conf": 1.0, "chain": [], "via": None}
            q.append(s)
        tests: dict[int, dict] = {}
        visited = 0
        while q:
            cur = q.popleft()
            visited += 1
            if visited > MAX_IMPACT_VISITS:  # memory/time budget per analysis
                break
            st = best[cur]
            # tests covering this node
            for (_, d, t, p, line, conf, how) in self.out[cur]:
                if t == "tested_by":
                    c = st["conf"] * conf
                    if d not in tests or tests[d]["conf"] < c:
                        tests[d] = {"conf": round(c, 2), "for": self.nodes[cur]["n"], "evidence": f"{p}:{line}"}
            if st["dist"] >= max_depth:
                continue
            nexts = []
            for (s, _, t, p, line, conf, how) in self.inc[cur]:
                if t in REVERSE_IMPACT:
                    nexts.append((s, t, p, line, conf, how, "static"))
            # data contracts: writing a table can break whoever reads it (possible at runtime)
            for (_, d, t, p, line, conf, how) in self.out[cur]:
                if t == "writes_to":
                    for (s2, _, t2, p2, l2, c2, h2) in self.inc[d]:
                        if t2 == "reads_from" and s2 != cur:
                            nexts.append((s2, "reads_from", p2, l2, conf * c2 * 0.7, h2, "runtime"))
                if t == "handled_by":
                    pass
            for (nb, t, p, line, conf, how, kind) in nexts:
                if self.nodes[nb]["t"] in ("project",):
                    continue
                c = st["conf"] * conf
                if t == "imports" and self.nodes[nb]["t"] in ("file", "test_file", "doc"):
                    c *= 0.6  # importing a file isn't using every symbol in it
                old = best.get(nb)
                if old is None or (old["dist"] > st["dist"] + 1) or (old["dist"] == st["dist"] + 1 and old["conf"] < c):
                    hop = f"{self.nodes[nb]['n']} {REVERSE_IMPACT.get(t, 'reads data written by it')}"
                    best[nb] = {"dist": st["dist"] + 1, "conf": c, "chain": st["chain"] + [hop],
                                "via": t, "evidence": f"{p}:{line}", "how": how, "kind": kind}
                    if old is None:
                        q.append(nb)
        items = []
        for i, st in best.items():
            if st["dist"] == 0:
                continue
            n = self.nodes[i]
            if n["t"] in ("test", "test_file"):
                tests.setdefault(i, {"conf": round(st["conf"], 2), "for": "", "evidence": st.get("evidence", "")})
                continue
            fan_in = len([e for e in self.inc[i] if e[2] in REVERSE_IMPACT])
            risk = st["conf"] * RISK_TYPE.get(n["t"], 0.5) * (1 + min(fan_in, 10) / 10) / (1 + 0.35 * (st["dist"] - 1))
            proven = st.get("kind") == "static" and st["conf"] >= 0.7 and st.get("how") in ("ast", "static")
            items.append({"node": self.label(i), "type": n["t"], "repo": n["repo"], "path": n["p"], "line": n["l"],
                          "distance": st["dist"], "relation": st["via"], "chain": st["chain"],
                          "evidence": st.get("evidence", ""), "confidence": round(st["conf"], 2),
                          "certainty": "proven (static)" if proven else "possible (runtime / by name)",
                          "risk": "high" if risk >= 0.6 else "medium" if risk >= 0.3 else "low",
                          "_score": round(risk, 3)})
        items.sort(key=lambda x: -x["_score"])
        test_list = sorted(({"test": self.label(i), "path": self.nodes[i]["p"], **v} for i, v in tests.items()),
                           key=lambda x: -x["conf"])
        return {"changed": [self.label(s) for s in starts], "affected": items[:limit], "total_affected": len(items),
                "tests_to_run": test_list[:15], "max_depth": max_depth,
                "note": "Static analysis: Python by AST, JS/TS by resolved imports. Dynamic calls, reflection, "
                        "string-built routes and cross-repo HTTP are not provable statically."}

    def neighborhood(self, i: int, limit: int = 12) -> dict:
        """Direct relations of a node both ways, for explaining a flow."""
        def fmt(e, other):
            return {"relation": e[2], "node": self.label(other), "evidence": f"{e[3]}:{e[4]}", "confidence": e[5]}
        outs = [fmt(e, e[1]) for e in self.out[i] if e[2] != "contains"][:limit]
        ins = [fmt(e, e[0]) for e in self.inc[i] if e[2] != "contains"][:limit]
        return {"node": self.label(i), "outgoing": outs, "incoming": ins}

    def path(self, a: int, b: int, max_depth: int = 6) -> list[str] | None:
        """Shortest chain of relations from a to b (any direction), as readable hops."""
        prev = {a: None}
        q = deque([a])
        while q:
            cur = q.popleft()
            if cur == b:
                break
            for e in self.out[cur] + self.inc[cur]:
                if e[2] in ("contains", "depends_on"):
                    continue
                nb = e[1] if e[0] == cur else e[0]
                if nb not in prev:
                    prev[nb] = (cur, e)
                    q.append(nb)
        if b not in prev:
            return None
        hops = []
        cur = b
        while prev[cur] is not None:
            p, e = prev[cur]
            hops.append(f"{self.nodes[e[0]]['n']} --{e[2]}--> {self.nodes[e[1]]['n']} ({e[3]}:{e[4]})")
            cur = p
        return list(reversed(hops))[:max_depth]


def impact_text(rep: dict) -> str:
    """The impact map as a source the model can cite."""
    lines = ["# Impact analysis (from the knowledge graph)", "Changed: " + "; ".join(rep["changed"]),
             f"{rep['total_affected']} affected components found (depth ≤ {rep['max_depth']}), most at risk first:"]
    for a in rep["affected"][:25]:
        lines.append(f"- [{a['risk']} risk] {a['node']} — distance {a['distance']}, {a['relation']}, "
                     f"evidence {a['evidence']}, confidence {a['confidence']}, {a['certainty']}"
                     + (f"; chain: {' → '.join(a['chain'])}" if len(a["chain"]) > 1 else ""))
    if rep["tests_to_run"]:
        lines.append("Tests to run:")
        lines += [f"- {t['test']} (confidence {t['conf']})" for t in rep["tests_to_run"][:12]]
    else:
        lines.append("Tests to run: no test reaches the changed code (a coverage gap).")
    lines.append("Limits: " + rep["note"])
    return "\n".join(lines)
