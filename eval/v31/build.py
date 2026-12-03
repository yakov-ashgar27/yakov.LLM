"""v3.1 benchmark: debugging, architecture, data flow and impact (>= 150 new questions).

    python eval/v31/build.py /path/to/checkouts     # writes dev.json and hidden.json

Built BEFORE the root-cause engine, so the questions don't follow its design. Ground truth comes
from the source text only (never from yakov.LLM's index, graph or scan):
  * error messages: the file that contains the exact message literal (+ the condition before it);
  * failing endpoints: the file whose decorator declares the route and raises that status code;
  * login / permission / validation / persistence / config / startup: files matched by plain regexes;
  * architecture: the files that implement a layer (entry, bootstrap, data, auth, async, integrations);
  * flows: the frontend file that calls a path + the backend file that serves it;
  * impact: files that call a function (text search).
Nothing here overlaps eval/v3 (questions, functions and routes already used there are excluded).
Split by hash: 40% dev (for development), 60% hidden (measured once at the end, never tuned on).
"""
from __future__ import annotations

import hashlib
import json
import random
import re
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
ROOT = HERE.parent.parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "eval" / "v3"))
from build import CODE, HE, TEST, TITLES, callers, defs, load, typo  # noqa: E402  (v3 helpers, same loading rules)

BACK = re.compile(r"\.py$|(^|/)(server|backend|api)/.*\.(ts|js)$")
APP = re.compile(r"^(?!.*(?:^|/)(?:scripts|tools|docs|eval|tests?)/).*\.(py|tsx?|jsx?)$")       # app code, not tooling
APP_BACK = re.compile(r"^(?!.*(?:^|/)(?:scripts|tools|docs|eval|tests?)/).*\.py$")
FRONT = re.compile(r"\.(tsx|jsx|ts|js)$")


def used_in_v3():
    qs = sum((json.loads((ROOT / "eval" / "v3" / f"{s}.json").read_text()) for s in ("dev", "validation", "hidden")), [])
    names, texts = set(), {q["q"] for q in qs}
    for q in qs:
        for m in re.finditer(r"[A-Za-z_][\w]{5,}|/[a-z][\w/{}-]+", q["q"]):
            names.add((q.get("repo"), m.group(0)))
    return texts, names


def files_matching(f, rx, where=BACK, limit=5):
    r = re.compile(rx, re.M)
    hits = sorted(p for p, t in f.items() if where.search(p) and not TEST.search(p) and r.search(t))
    return hits if 0 < len(hits) <= limit else []


def error_messages(f):
    """(file, line, message, condition) for raise/throw sites with a literal message."""
    out = []
    rx = re.compile(r"""(?:raise\s+\w+(?:\.\w+)*\(|throw\s+new\s+\w+\(|HTTPException\([^)]*?detail\s*=\s*)\s*(?:status_code\s*=\s*\d+\s*,\s*)?(?:detail\s*=\s*)?["'`]([A-Za-z][^"'`{}\\]{18,90})["'`]""")
    for rel, t in f.items():
        if not rel.endswith(CODE) or TEST.search(rel):
            continue
        lines = t.split("\n")
        for m in rx.finditer(t):
            msg = m.group(1).strip()
            if len(msg.split()) < 4 or sum(msg in x for x in f.values()) > 1:
                continue   # too short, or the same text in several files: not a unique origin
            line = t.count("\n", 0, m.start()) + 1
            cond = next((lines[i].strip() for i in range(line - 1, max(0, line - 7), -1)
                         if re.match(r"\s*(?:if|elif|else if|while)\b", lines[i])), "")
            out.append((rel, line, msg, cond))
    return out


def routes_raising(f):
    """(method, path, handler file, status) for Python routes whose body raises an HTTP error."""
    out = []
    dec = re.compile(r"@\w+\.(get|post|put|patch|delete)\(\s*[\"'](/[\w/{}:-]*)[\"']")
    for rel, t in f.items():
        if not rel.endswith(".py") or TEST.search(rel):
            continue
        for m in dec.finditer(t):
            body = t[m.end():m.end() + 2500]
            nxt = dec.search(body)
            body = body[:nxt.start()] if nxt else body
            code = re.search(r"status_code\s*=\s*(4\d\d|5\d\d)|HTTP_(4\d\d|5\d\d)", body)
            if code:
                out.append((m.group(1).upper(), m.group(2), rel, code.group(1) or code.group(2)))
    return out


def build(src: Path) -> list[dict]:
    repos = load(src)
    rnd = random.Random(31)
    v3_texts, v3_names = used_in_v3()
    Q: list[dict] = []

    def add(cat, q, repo, truth, sub, **extra):
        if not truth or q in v3_texts:
            return
        lang = "he" if re.search(r"[א-ת]", q) else "en"
        if lang == "he" and rnd.random() < 0.2:
            q = typo(q, rnd)
            extra["typo"] = True
        Q.append({"cat": cat, "sub": sub, "q": q, "repo": repo, "truth": sorted(set(truth)), "lang": lang, "kind": "files", **extra})

    code_repos = [k for k, f in repos.items() if sum(p.endswith(CODE) for p in f) >= 5]
    # ------------------------------------------------------------------ DEBUGGING (50)
    msgs = []
    for k in code_repos:
        for rel, line, msg, cond in error_messages(repos[k]):
            msgs.append((k, rel, line, msg, cond))
    rnd.shuffle(msgs)
    per = {}
    for k, rel, line, msg, cond in msgs:
        if per.get(k, 0) >= 5 or sum(1 for q in Q if q["sub"] == "error_message") >= 30:
            continue
        per[k] = per.get(k, 0) + 1
        partial = " ".join(msg.split()[:6])
        q = rnd.choice([f'I get the error "{msg}" in {TITLES[k]}. Why does it happen?',
                        f'אני מקבל את השגיאה "{msg}" ב-{HE[k]}. למה זה קורה?',
                        f'{TITLES[k]} keeps failing with something like "{partial}..." - what is the cause?',
                        f'למה {HE[k]} מחזיר "{partial}"?'])
        add("debugging", q, k, [rel], "error_message", line=line, condition=cond, message=msg)
    rr = []
    for k in code_repos:
        for meth, path, rel, code in routes_raising(repos[k]):
            if (k, path) not in v3_names:
                rr.append((k, meth, path, rel, code))
    rnd.shuffle(rr)
    per = {}
    for k, meth, path, rel, code in rr:
        if per.get(k, 0) >= 3 or sum(1 for q in Q if q["sub"] == "endpoint") >= 14:
            continue
        per[k] = per.get(k, 0) + 1
        add("debugging", rnd.choice([f"Why does {meth} {path} in {TITLES[k]} return {code}?",
                                     f"למה הבקשה {meth} {path} ב-{HE[k]} נכשלת עם {code}?",
                                     f"My call to {path} in {TITLES[k]} fails - what could be wrong?"]), k, [rel], "endpoint", status=code)
    TOPIC = [("login", r"status_code\s*=\s*401|HTTP_401|Unauthori[sz]ed\(", "Why can't a user log in to {p} even with the right password?",
              "למה משתמש לא מצליח להתחבר ל-{h}?"),
             ("permission", r"status_code\s*=\s*403|HTTP_403|Forbidden\(|require_role|is_admin", "Why does a user get 'forbidden' in {p}?",
              "למה משתמש מקבל שגיאת הרשאה ב-{h}?"),
             ("persist", r"\.commit\(\)|session\.add\(|INSERT INTO", "Why would data not be saved in {p}?", "למה נתונים לא נשמרים ב-{h}?"),
             ("env", r"BaseSettings|os\.environ\[|getenv\(|environ\.get\(", "Why does {p} work locally but fail in production?",
              "למה {h} עובד אצלי מקומית ונכשל בפרודקשן?"),
             ("startup", r"=\s*FastAPI\(|lifespan|on_event\(\s*[\"']startup|createServer\(|uvicorn\.run\(", "Why would the {p} server crash on startup?",
              "למה השרת של {h} עלול לקרוס בעלייה?"),
             ("timeout", r"timeout\s*=|asyncio\.wait_for|TimeoutError|AbortController", "Why would a request in {p} hang or time out?",
              "למה בקשה ב-{h} נתקעת או מגיעה ל-timeout?")]
    for k in code_repos:
        for sub, rx, en, he in TOPIC:
            t = files_matching(repos[k], rx, BACK if sub != "timeout" else re.compile(r"."), limit=5)
            if t:
                add("debugging", rnd.choice([en.format(p=TITLES[k]), he.format(h=HE[k])]), k, t, sub)
    # ------------------------------------------------------------------ ARCHITECTURE (40)
    ARCH = [("entry", r"=\s*FastAPI\(|Flask\(__name__\)|express\(\)|uvicorn\.run\(", BACK, "Where does the {p} server start and how is it assembled?",
             "איפה מתחיל השרת של {h} ואיך הוא מורכב?"),
            ("bootstrap", r"createRoot\(|ReactDOM\.render\(|createApp\(", FRONT, "How does the {p} web app boot in the browser?",
             "איך אפליקציית הווב של {h} עולה בדפדפן?"),
            ("data", r"create_engine|create_async_engine|sessionmaker|sqlite3\.connect|asyncpg\.create_pool|new Pool\(", BACK,
             "How does {p} manage its database connection?", "איך {h} מנהל את החיבור למסד הנתונים?"),
            ("auth", r"def (?:login|authenticate|create_access_token|verify_password|get_current_user)\b|jwt\.(?:encode|decode)", BACK,
             "How does authentication work end to end in {p}?", "איך עובד מנגנון האימות מקצה לקצה ב-{h}?"),
            ("async", r"BackgroundTasks|asyncio\.create_task|APScheduler|BackgroundScheduler|celery|\brq\b|setInterval\(", re.compile(r"."),
             "What runs in the background in {p}, and how?", "מה רץ ברקע ב-{h} ואיך?"),
            ("realtime", r"WebSocket\(|@\w+\.websocket\(|new EventSource\(|[\"']text/event-stream", APP, "How does {p} push live updates?",
             "איך {h} דוחף עדכונים בזמן אמת?"),
            ("integrations", r"(?:requests|httpx|urllib\.request)\.\w+\(\s*f?[\"']https?://(?!localhost|127)|https?://[a-z0-9.-]+\.googleapis\.com", APP_BACK,
             "Which external services does {p} talk to, and where?", "עם אילו שירותים חיצוניים {h} מתקשר ואיפה?"),
            ("errors", r"exception_handler|ErrorBoundary|componentDidCatch|@app\.errorhandler", re.compile(r"."),
             "How are errors handled globally in {p}?", "איך מטופלות שגיאות באופן גלובלי ב-{h}?"),
            ("layers", r"APIRouter\(|include_router\(", BACK, "What are the backend layers of {p} and how do they talk to each other?",
             "מהן השכבות של צד השרת ב-{h} ואיך הן מתקשרות?"),
            ("models", r"__tablename__|CREATE TABLE", re.compile(r"\.(py|sql)$"), "Where is the data model of {p} defined?", "איפה מוגדר מודל הנתונים של {h}?"),
            ("routing", r"createBrowserRouter|<Route\s|useRoutes\(|react-router", FRONT, "How does page navigation work in the {p} frontend?",
             "איך עובד הניווט בין המסכים בצד הלקוח של {h}?"),
            ("config", r"class \w+\(BaseSettings\)|os\.environ\.get\(|getenv\(", APP_BACK, "Where does {p} read its configuration from?",
             "מאיפה {h} קורא את ההגדרות שלו?")]
    for k in code_repos:
        for sub, rx, where, en, he in ARCH:
            t = files_matching(repos[k], rx, where, limit=6)
            if t:
                add("architecture", rnd.choice([en.format(p=TITLES[k]), he.format(h=HE[k])]), k, t, sub)
    # ------------------------------------------------------------------ DATA FLOW (30)
    fl = []
    for k in code_repos:
        f = repos[k]
        routes = {}
        for rel, t in f.items():
            if rel.endswith(".py") and not TEST.search(rel):
                for m in re.finditer(r"@\w+\.(get|post|put|patch|delete)\(\s*[\"'](/[\w/{}-]*)[\"']", t):
                    routes.setdefault(m.group(2).rstrip("/"), set()).add(rel)
        for rel, t in f.items():
            if not FRONT.search(rel) or TEST.search(rel):
                continue
            for m in re.finditer(r"(?:fetch|api|request|get|post|put|patch|del)\w*\s*(?:<[^()]*>)?\(\s*[\"'`](?:/api)?(/[a-z][\w/-]{2,40})[\"'`$]", t, re.I):
                path = m.group(1).rstrip("/")
                hit = routes.get(path) if path in routes else next(
                    (v for rp, v in routes.items() if "{" in rp and path.startswith(rp.split("{")[0]) and len(rp.split("{")[0]) > 3), None)
                if hit and len(hit) == 1 and (k, path) not in v3_names:
                    fl.append((k, path, rel, next(iter(hit))))
        login_be = [p for p, t in f.items() if p.endswith(".py") and not TEST.search(p) and re.search(r"[\"']/(?:auth/)?login[\"']", t)]
        login_fe = [p for p, t in f.items() if FRONT.search(p) and not TEST.search(p) and re.search(r"[\"'`](?:/api)?/(?:auth/)?login[\"'`]", t)]
        if len(login_be) == 1 and 1 <= len(login_fe) <= 2:
            fl.append((k, "the login form", login_fe[0], login_be[0]))
    rnd.shuffle(fl)
    seen = set()
    for k, path, fe, be in fl:
        if (k, path) in seen or sum(1 for q in Q if q["cat"] == "flow") >= 30:
            continue
        seen.add((k, path))
        add("flow", rnd.choice([f"Walk me through the data flow of {path} in {TITLES[k]}, from the screen to the server and back.",
                                f"איך עוברים הנתונים ב-{path} ב-{HE[k]}, מהמסך לשרת וחזרה?",
                                f"Which files handle {path} in {TITLES[k]} on the frontend and on the backend?"]), k, [fe, be], "endpoint_flow", all_needed=True)
    # request -> database: the handler file + the file defining the model class its body uses
    dbf = []
    for k in code_repos:
        f = repos[k]
        models = {}
        for rel, t in f.items():
            if rel.endswith(".py") and not TEST.search(rel):
                for m in re.finditer(r"^class (\w+)\(([^)]*)\):", t, re.M):
                    head = t[m.end():m.end() + 900]
                    if "table=True" in m.group(2) or re.search(r"^\s+__tablename__", head.split("\nclass ")[0], re.M):
                        models[m.group(1)] = rel
        dec = re.compile(r"@\w+\.(get|post|put|patch|delete)\(\s*[\"'](/[\w/{}-]*)[\"']")
        for rel, t in f.items():
            if not rel.endswith(".py") or TEST.search(rel):
                continue
            for m in dec.finditer(t):
                body = t[m.end():m.end() + 1800]
                nxt = dec.search(body)
                body = body[:nxt.start()] if nxt else body
                used = [c for c in models if re.search(rf"\b{c}\b", body) and models[c] != rel]
                if len(used) == 1:
                    dbf.append((k, m.group(1).upper(), m.group(2), rel, models[used[0]], used[0]))
                    continue
                # raw SQL: the table the handler queries, defined by CREATE TABLE in a schema/migration file
                tabs = set(re.findall(r"(?:FROM|INTO|UPDATE|JOIN)\s+([a-z_][a-z0-9_]{2,})", body, re.I)) - {"select", "where", "values", "set"}
                if len(tabs) == 1:
                    tab = next(iter(tabs))
                    defs_ = [p for p, tt in f.items() if p != rel and re.search(rf"CREATE TABLE(?: IF NOT EXISTS)?\s+[\"`]?{tab}\b", tt, re.I)]
                    if len(defs_) == 1:
                        dbf.append((k, m.group(1).upper(), m.group(2), rel, defs_[0], tab))
    rnd.shuffle(dbf)
    per = {}
    for k, meth, path, rel, mfile, model in dbf:
        if per.get(k, 0) >= 7 or sum(1 for q in Q if q["cat"] == "flow") >= 30:
            continue
        per[k] = per.get(k, 0) + 1
        add("flow", rnd.choice([f"How does {meth} {path} in {TITLES[k]} read or write the database?",
                                f"איך הבקשה {meth} {path} ב-{HE[k]} מגיעה עד מסד הנתונים?",
                                f"Trace {meth} {path} in {TITLES[k]} from the route to the table it touches."]), k, [rel, mfile], "route_to_db",
            all_needed=True, model=model)
    # ------------------------------------------------------------------ IMPACT (30)
    pool = []
    for k in code_repos:
        for name, home in defs(repos[k]).items():
            if (k, name) in v3_names or (None, name) in v3_names:
                continue
            c = callers(repos[k], name, home[0])
            if 1 <= len(c) <= 5:
                pool.append((k, name, c))
    rnd.shuffle(pool)
    per = {}
    for k, name, c in pool:
        if per.get(k, 0) >= 4 or sum(1 for q in Q if q["cat"] == "impact") >= 30:
            continue
        per[k] = per.get(k, 0) + 1
        add("impact", rnd.choice([f"If I refactor {name} in {TITLES[k]}, what else do I need to touch?", f"מה יושפע אם אשנה את {name} ב-{HE[k]}?",
                                  f"What depends on {name}?", f"מי תלוי ב-{name} ב-{HE[k]}?"]), k, c, "callers")
    return Q


def split(qs):
    out = {"dev": [], "hidden": []}
    for q in qs:
        h = int(hashlib.sha1(("v31" + q["q"]).encode()).hexdigest(), 16) % 10
        out["dev" if h < 4 else "hidden"].append(q)
    return out


if __name__ == "__main__":
    qs = build(Path(sys.argv[1] if len(sys.argv) > 1 else "/tmp/fresh2"))
    parts = split(qs)
    for name, items in parts.items():
        (HERE / f"{name}.json").write_text(json.dumps(items, ensure_ascii=False, indent=1), encoding="utf-8")
    from collections import Counter
    print(len(qs), dict(Counter(q["cat"] for q in qs)), dict(Counter(q["sub"] for q in qs if q["cat"] == "debugging")))
    print({k: len(v) for k, v in parts.items()}, "he:", sum(q["lang"] == "he" for q in qs))
