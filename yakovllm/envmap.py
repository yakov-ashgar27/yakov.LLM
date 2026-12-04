"""Environment map of a project: every configuration value, where it is read, where it is set.

"Works locally, fails in production" is almost always a configuration difference. Answering it
well needs to tell apart:

* backend runtime values  - read when the server runs (os.environ, settings classes, process.env);
* frontend build-time     - baked into the bundle when it is built (VITE_*, NEXT_PUBLIC_*, import.meta.env);
* defaults                - a value the code falls back to; a default that points at localhost works on a
                            laptop and fails in a container or in the cloud;
* required values         - no default: missing -> crash at startup (KeyError) or a failing feature;
* secrets, database, external services - by name;
* deployment configuration - Dockerfile ENV/ARG, docker-compose environment, render.yaml, .env.example,
                            workflows, fly / vercel / netlify; plus the dev-server proxy (vite) that exists
                            only locally, and the production proxy (nginx).

Pure function of the files, bounded (<= 150 variables per project).
"""
from __future__ import annotations

import ast
import re

MAX_VARS = 150
FRONT = re.compile(r"(^|/)(frontend|client|web|ui|app/src|src/(?:components|pages|api|lib|hooks))/|\.(tsx|jsx)$|(^|/)vite\.config\.|(^|/)next\.config\.")
LOCAL = re.compile(r"localhost|127\.0\.0\.1|0\.0\.0\.0|host\.docker\.internal|sqlite:///(?!/)|:memory:|\./")
SECRET = re.compile(r"SECRET|TOKEN|PASSWORD|PASSWD|PRIVATE|API_?KEY|_KEY$|CREDENTIAL|SALT|DSN$", re.I)
DATABASE = re.compile(r"DATABASE|_DB(_|$)|^DB_|POSTGRES|MYSQL|MONGO|REDIS|SQLITE|PG_|SUPABASE", re.I)
URLISH = re.compile(r"URL|URI|HOST|ENDPOINT|BASE|ORIGIN|DOMAIN|PROXY|PORT|WS_|WEBHOOK", re.I)
BUILD_PREFIX = ("VITE_", "NEXT_PUBLIC_", "REACT_APP_", "PUBLIC_")
SKIP_NAMES = {"NODE_ENV", "PROD", "DEV", "MODE", "BASE_URL", "SSR", "PYTHONUNBUFFERED", "PYTHONDONTWRITEBYTECODE", "PATH", "HOME",
              "PIP_NO_CACHE_DIR", "NEXT_TELEMETRY_DISABLED", "TERM", "LANG", "TZ"}


def kind_of(name: str) -> str:
    if SECRET.search(name):
        return "secret"
    if DATABASE.search(name):
        return "database"
    if URLISH.search(name):
        return "url"
    return "setting"


def _line(text: str, pos: int) -> int:
    return text.count("\n", 0, pos) + 1


def _py_reads(rel: str, text: str) -> list[dict]:
    out = []
    try:
        tree = ast.parse(text)
    except (SyntaxError, ValueError):
        return out
    src = lambda n: ast.get_source_segment(text, n) or ""   # noqa: E731
    for node in ast.walk(tree):
        if isinstance(node, ast.Subscript) and src(node.value) == "os.environ" and isinstance(node.slice, ast.Constant):
            out.append({"name": str(node.slice.value), "line": node.lineno, "default": False, "dflt": ""})
        elif isinstance(node, ast.Call) and src(node.func) in ("os.environ.get", "os.getenv", "environ.get", "getenv") and node.args \
                and isinstance(node.args[0], ast.Constant) and isinstance(node.args[0].value, str):
            d = node.args[1] if len(node.args) > 1 else next((k.value for k in node.keywords if k.arg == "default"), None)
            out.append({"name": node.args[0].value, "line": node.lineno, "default": d is not None and src(d) != "None",
                        "dflt": src(d)[:80] if d is not None else ""})
        elif isinstance(node, ast.ClassDef) and any(src(b).endswith("BaseSettings") for b in node.bases):
            prefix = ""
            m = re.search(r"env_prefix\s*=\s*[\"']([^\"']*)", src(node))
            if m:
                prefix = m.group(1)
            for st in node.body:
                if isinstance(st, ast.AnnAssign) and isinstance(st.target, ast.Name) and not st.target.id.startswith("_") \
                        and st.target.id != "model_config":
                    has = st.value is not None and not (isinstance(st.value, ast.Call) and src(st.value.func).endswith("Field")
                                                        and st.value.args and src(st.value.args[0]) == "...")
                    out.append({"name": (prefix + st.target.id).upper(), "line": st.lineno, "default": has,
                                "dflt": src(st.value)[:80] if st.value is not None else "", "settings": node.name})
    return out


def _js_reads(rel: str, text: str) -> list[dict]:
    from . import jsscan
    return [{"name": p["msg"], "line": p["line"], "default": bool(p.get("default")), "dflt": "",
             "build_time": bool(p.get("build_time"))} for p in jsscan.points(rel, text) if p["kind"] == "env"]


def _definitions(rel: str, text: str) -> list[dict]:
    """Where deployment files set values: [(name, line, where)]."""
    base = rel.rsplit("/", 1)[-1].lower()
    out = []
    if base == "dockerfile" or base.startswith("dockerfile."):
        for m in re.finditer(r"^\s*(ENV|ARG)\s+(.+)$", text, re.M):
            for n in re.findall(r"([A-Z][A-Z0-9_]+)(?=[= ]|$)", m.group(2)):
                out.append({"name": n, "line": _line(text, m.start()), "where": "dockerfile_" + m.group(1).lower()})
    elif re.search(r"(^|/)(docker-)?compose[^/]*\.ya?ml$", rel):
        for m in re.finditer(r"^\s*-?\s*([A-Z][A-Z0-9_]+)\s*[:=]", text, re.M):
            out.append({"name": m.group(1), "line": _line(text, m.start()), "where": "compose"})
    elif base in ("render.yaml", "render.yml"):
        for m in re.finditer(r"-\s*key:\s*([A-Z][A-Z0-9_]+)", text):
            out.append({"name": m.group(1), "line": _line(text, m.start()), "where": "render"})
    elif base.startswith(".env") or base.endswith((".env.example", ".env.sample")):
        for m in re.finditer(r"^\s*([A-Z][A-Z0-9_]+)\s*=", text, re.M):
            out.append({"name": m.group(1), "line": _line(text, m.start()), "where": "env_example"})
    elif re.search(r"(^|/)\.github/workflows/", rel):
        for m in re.finditer(r"^\s+([A-Z][A-Z0-9_]+)\s*:\s*\$\{\{", text, re.M):
            out.append({"name": m.group(1), "line": _line(text, m.start()), "where": "workflow"})
    elif base in ("fly.toml", "netlify.toml", "vercel.json", "app.yaml", "procfile"):
        for m in re.finditer(r"^\s*\"?([A-Z][A-Z0-9_]+)\"?\s*[:=]", text, re.M):
            out.append({"name": m.group(1), "line": _line(text, m.start()), "where": base.split(".")[0]})
    return out


def deploy_file(rel: str) -> bool:
    base = rel.rsplit("/", 1)[-1].lower()
    return bool(base == "dockerfile" or base.startswith("dockerfile.") or re.search(r"(^|/)(docker-)?compose[^/]*\.ya?ml$", rel)
                or base in ("render.yaml", "render.yml", "fly.toml", "netlify.toml", "vercel.json", "app.yaml", "procfile", "nginx.conf")
                or base.startswith(".env") or (re.search(r"(^|/)\.github/workflows/", rel) and re.search(r"deploy|release|pages|render|publish", rel + base)))


def build(files: dict[str, str]) -> dict:
    vars_: dict[str, dict] = {}
    proxies, deploy, settings = [], [], set()

    def var(name):
        if name not in vars_ and len(vars_) < MAX_VARS:
            vars_[name] = {"reads": [], "defined": [], "kind": kind_of(name)}
        return vars_.get(name)

    for rel, text in files.items():
        if re.search(r"(^|/)(tests?|__tests__|e2e)/|(^|/)test_[^/]+\.py$|\.(test|spec)\.[jt]sx?$|conftest\.py$", rel):
            continue
        if deploy_file(rel):
            deploy.append(rel)
        try:
            reads = _py_reads(rel, text) if rel.endswith((".py", ".pyw")) else \
                _js_reads(rel, text) if rel.endswith((".js", ".mjs", ".jsx", ".ts", ".tsx", ".cjs")) else []
        except RecursionError:
            reads = []
        front = bool(FRONT.search(rel))
        for r in reads:
            if r["name"] in SKIP_NAMES:
                continue
            v = var(r["name"])
            if v is None:
                continue
            build_time = r.get("build_time") or r["name"].startswith(BUILD_PREFIX)
            if r.get("settings"):
                settings.add(rel)
            v["reads"].append({"path": rel, "line": r["line"], "side": "frontend" if front or build_time else "backend",
                               "default": r["default"], "local_default": bool(r["default"] and LOCAL.search(r.get("dflt") or "")),
                               "dflt": (r.get("dflt") or "")[:60], "build_time": bool(build_time)})
        for d in _definitions(rel, text):
            if d["name"] in SKIP_NAMES:
                continue
            v = var(d["name"])
            if v is not None:
                v["defined"].append({"path": rel, "line": d["line"], "where": d["where"]})
        if re.search(r"(^|/)vite\.config\.[jt]s$", rel):
            for m in re.finditer(r"proxy\s*:\s*\{", text):
                seg = text[m.end():m.end() + 600]
                for t in re.finditer(r"[\"'](/[\w/-]*)[\"']\s*:\s*(?:\{[^}]*?target\s*:\s*)?([^,\n}]+)", seg):
                    proxies.append({"path": rel, "line": _line(text, m.end() + t.start()), "route": t.group(1),
                                    "target": t.group(2).strip()[:80], "where": "vite_dev"})
        if rel.rsplit("/", 1)[-1] == "nginx.conf":
            for m in re.finditer(r"location\s+(\S+)\s*\{[^}]*?proxy_pass\s+([^;]+);", text, re.S):
                proxies.append({"path": rel, "line": _line(text, m.start()), "route": m.group(1), "target": m.group(2).strip()[:80],
                                "where": "nginx"})
    for v in vars_.values():   # each read once per (file, line)
        seen = set()
        v["reads"] = [r for r in v["reads"] if (r["path"], r["line"]) not in seen and not seen.add((r["path"], r["line"]))][:6]
        v["defined"] = v["defined"][:6]
    return {"vars": vars_, "proxies": proxies[:20], "deploy_files": sorted(deploy)[:20], "settings_files": sorted(settings)[:6]}


# ------------------------------------------------------------------ hypotheses for configuration failures
def hypotheses(env: dict, symptom_cats: list[str]) -> list[dict]:
    """Ranked configuration hypotheses with evidence; each names its files and a check."""
    if not env or not env.get("vars"):
        return []
    V = env["vars"]
    deploy_defined = lambda v: [d for d in v["defined"] if d["where"] != "env_example"]   # noqa: E731
    out = []

    def ev(name, r):
        return f'{r["path"]}:{r["line"]} reads {name}' + (f' (default {r["dflt"]})' if r.get("dflt") else " (no default)" if not r["default"] else " (has a default)")

    local = [(n, r) for n, v in V.items() for r in v["reads"] if r["local_default"] and r["side"] == "backend" and not deploy_defined(v)]
    if local:
        out.append({"cat": "config_local_default", "score": 7 + min(len(local), 4),
                    "for": [ev(n, r) for n, r in local[:3]],
                    "against": [], "files": [r["path"] for _, r in local],
                    "check": "in production, print the effective value of " + ", ".join(dict.fromkeys(n for n, _ in local[:4]))
                             + ": if it is still the localhost default, the deployment never set it"})
    required = [(n, r) for n, v in V.items() for r in v["reads"] if not r["default"] and r["side"] == "backend"]
    req_missing = [(n, r) for n, r in required if not deploy_defined(V[n])]
    if required:
        out.append({"cat": "config_required", "score": 5 + 2 * min(len(req_missing), 3) + ("startup" in symptom_cats) * 2,
                    "for": [ev(n, r) + ("; not set in any deployment file" if (n, r) in req_missing else "") for n, r in (req_missing or required)[:3]],
                    "against": [] if req_missing else ["every required value is set in a deployment file"],
                    "files": [r["path"] for _, r in (req_missing or required)],
                    "check": "start the server with exactly the production environment and read the first error: a KeyError / "
                             "missing-setting error names the variable"})
    secrets = [(n, r) for n, v in V.items() if v["kind"] == "secret" for r in v["reads"] if r["side"] == "backend"]
    if secrets:
        out.append({"cat": "config_secret", "score": 3 + min(len(secrets), 3) + 2 * any(not r["default"] for _, r in secrets),
                    "for": [ev(n, r) for n, r in secrets[:3]], "against": [], "files": [r["path"] for _, r in secrets],
                    "check": "confirm each secret exists in the production environment (Render/host dashboard), not only in a local .env"})
    front = [(n, r) for n, v in V.items() for r in v["reads"] if r["side"] == "frontend" and (r["build_time"] or v["kind"] == "url")]
    dev_proxy = [p for p in env.get("proxies", []) if p["where"] == "vite_dev"]
    if front or dev_proxy:
        f = [ev(n, r) + (" - baked in at build time" if r["build_time"] else "") for n, r in front[:2]]
        f += [f'{p["path"]}:{p["line"]} dev-server proxy {p["route"]} -> {p["target"]} (exists only in `vite dev`, not in the built app)'
              for p in dev_proxy[:2]]
        out.append({"cat": "config_frontend_build", "score": 4 + 2 * len(dev_proxy[:2]) + min(len(front), 3),
                    "for": f, "against": [], "files": [r["path"] for _, r in front] + [p["path"] for p in dev_proxy],
                    "check": "open the deployed app's network tab: if API calls go to the wrong host or 404 on /api, the build-time "
                             "API URL or the missing production proxy is the cause; rebuild with the right value"})
    dbs = [(n, r) for n, v in V.items() if v["kind"] == "database" for r in v["reads"] if r["side"] == "backend"]
    if dbs:
        out.append({"cat": "config_database", "score": 3 + min(len(dbs), 3) + 3 * any(r["local_default"] for _, r in dbs)
                                                          + 2 * ("database" in symptom_cats),
                    "for": [ev(n, r) for n, r in dbs[:3]], "against": [], "files": [r["path"] for _, r in dbs],
                    "check": "connect to the production database with the production connection string from the same host"})
    if env.get("deploy_files"):
        nginx = [p for p in env.get("proxies", []) if p["where"] == "nginx"]
        out.append({"cat": "config_deploy", "score": 2 + len(env["deploy_files"][:3]) * 0.5 + len(nginx),
                    "for": [f"deployment files: {', '.join(env['deploy_files'][:4])}"]
                           + [f'{p["path"]}:{p["line"]} production proxy {p["route"]} -> {p["target"]}' for p in nginx[:2]],
                    "against": [], "files": env["deploy_files"][:4] + [p["path"] for p in nginx],
                    "check": "diff the local run command / ports / environment with the Dockerfile CMD, compose and host settings"})
    defaults = [(n, r) for n, v in V.items() for r in v["reads"] if r["default"] and not r["local_default"] and r["side"] == "backend"]
    for h in out:
        if h["cat"] == "config_required" and defaults and not req_missing:
            h["against"].append(f"{len(defaults)} other values have safe defaults")
    out.sort(key=lambda h: -h["score"])
    return out
