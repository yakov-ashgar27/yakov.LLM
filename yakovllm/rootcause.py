"""Root-cause analysis: investigate why something fails, with evidence, before the model writes a word.

For "why does X fail / crash / hang / not save / deny access / work locally but not in production?":

 1. Symptom  - what kind of failure (auth, permission, validation, not found, conflict, timeout,
               network, database, config, startup, slow), the HTTP status, a quoted error message,
               the endpoint and the code names in the question.
 2. Entry    - where the failing path starts: the code that raises the quoted message (exact),
               the route that serves the endpoint, or the named function.
 3. Path     - follow the knowledge graph from the entry (calls, handled_by) a few hops: the code
               that actually runs.
 4. Failure points on the path - every raise / error response / except / timeout / DB write /
               environment read there, with the condition (`if ...`) that leads to it.
 5. Hypotheses - one per failure category, scored by evidence: matches the symptom, sits on the path,
               matches the message, matches the status; evidence for and against; what is missing;
               a concrete check that tells the hypotheses apart.
 6. Verdict  - "proven origin" only when the quoted message is raised in exactly one place;
               "most likely" when one hypothesis clearly leads; otherwise "insufficient evidence".
Deterministic, no model calls, bounded: <= 60 nodes, <= 3 hops, <= 25 failure points, time budget.
"""
from __future__ import annotations

import re
import time

from . import envmap
from .freshness import TRUSTED
from collections import defaultdict
from dataclasses import dataclass, field

TOOLING_CFG = re.compile(r"(?:^|/)(?:playwright|vite|vitest|jest|webpack|eslint|tailwind|postcss|babel|next|tsup)\.config\.|(?:^|/)(?:e2e|scripts|tools)/")
MAX_NODES = 60
MAX_DEPTH = 3
MAX_POINTS = 25
TIME_BUDGET = 0.5

SYMPTOM = [  # (category, words in the question)
    ("auth", r"log ?in|sign ?in|התחבר|כניסה|token|טוקן|session|סשן|password|סיסמ|unauthori|401|not authenticated|מאומת"),
    ("permission", r"forbidden|permission|הרשא|denied|\\baccess\\b|גישה|\\broles?\\b|תפקיד|\\badmin\\w*|מנהל|403"),
    ("validation", r"invalid|לא תקינ|reject|נדח|422|400|validation|ולידצי|bad request|\\bformat\\b|פורמט|missing field|שדה חסר"),
    ("not_found", r"not found|404|לא נמצא|missing|חסר|doesn'?t exist|לא קיים"),
    ("conflict", r"409|conflict|already exists|כבר קיים|duplicate|כפיל|busy|תפוס"),
    ("timeout", r"timeout|time out|timed out|hang|נתקע|תקוע|stuck|never (?:returns|finishes)|לא מסתיים"),
    ("network", r"unavailable|לא זמין|offline|connection|חיבור|network|רשת|upstream|external|חיצוני|502|503|refused"),
    ("database", r"not (?:be |being |get |getting )?(?:saved|stored|persisted|written)|(?:isn'?t|aren'?t|wasn'?t|weren'?t|doesn'?t|don'?t|never) "
                 r"(?:get )?(?:saved|stored|persisted|save|store|persist)|לא נשמר|לא נשמרים|לא נשמרות|לא נכתב|נמחק|נעלם|persist|database|"
                 r"מסד|db\b|\\btables?\\b|טבלה|lost (?:data|changes)|נתונים נעלמים|commit|transaction|rollback"),
    ("config", r"locally|מקומית|אצלי|production|פרודקשן|ייצור|environment|סביבה|env\b|config|הגדר|deploy|פריס|works on my|staging|"
               r"\bvariable\b|משתנה|api (?:url|address|base)|כתובת (?:ה-?)?api|\bbuild\b|still uses|עדיין משתמש|"
               r"on the server|בשרת|after deploy|אחרי (?:ה)?פריסה|render|docker|heroku|vercel"),
    ("startup", r"start ?up|on start|boot|עולה|בעלייה|crash on|קורס בעלייה|won'?t start|לא עולה|import error"),
    ("slow", r"slow|איטי|latency|performance|ביצועים|takes (?:long|forever)|לוקח הרבה זמן"),
    ("server", r"crash|קורס|500|exception|traceback|חריגה|error|שגיאה|fails|נכשל|broken|שבור|doesn'?t work|לא עובד"),
]
# competing explanations for each symptom: what else commonly produces the same observable failure
RELATED = {"database": ["error", "validation", "permission", "conflict"], "config": ["network", "database", "startup", "auth"],
           "timeout": ["network", "database", "slow"], "auth": ["permission", "config", "validation"],
           "permission": ["auth", "not_found"], "validation": ["not_found", "conflict", "auth"], "network": ["timeout", "config"],
           "startup": ["config", "database", "network"], "slow": ["database", "network", "timeout"],
           "server": ["error", "validation", "database", "network", "config"], "not_found": ["permission", "validation"],
           "conflict": ["validation", "database"]}
CHECKS = {  # a concrete way to tell a hypothesis apart from the others
    "auth": "repeat the request with a fresh valid token / correct credentials: if it now succeeds, it was authentication",
    "permission": "repeat it as a user with the required role (e.g. admin): if it succeeds, it was authorization",
    "validation": "send a minimal valid payload and add fields one by one: the field that flips it to an error is the cause",
    "not_found": "check the id / record / file actually exists for this user before the call",
    "conflict": "check whether the record or the resource already exists / is in use when the call is made",
    "timeout": "time each step (or add a log around the external call / query): the step that eats the time is the cause",
    "network": "call the external service / database directly from the same machine: if it fails there too, it's connectivity",
    "database": "check the transaction is committed and no exception is swallowed around the write; then look in the table",
    "config": "compare the environment variables between the two environments (names listed below): a missing or different one is the cause",
    "startup": "start the server locally with the production environment variables and read the first traceback",
    "slow": "measure the request with and without the heavy step (query / loop / external call) on the path",
    "server": "read the server log / traceback for the failing request: the first frame inside the project is the origin",
    "error": "reproduce it and read the traceback: the first frame inside the project is the origin",
}
CAT_HE = {"auth": "אימות", "permission": "הרשאות", "validation": "ולידציה", "not_found": "לא נמצא", "conflict": "התנגשות",
          "timeout": "timeout", "network": "רשת/שירות חיצוני", "database": "מסד נתונים", "config": "הגדרות/סביבה",
          "startup": "עליית השרת", "slow": "ביצועים", "server": "שגיאת שרת", "error": "שגיאה", "rate_limit": "הגבלת קצב",
          "config_local_default": "ערך ברירת מחדל שמצביע על localhost", "config_required": "משתנה סביבה חובה שלא הוגדר",
          "config_secret": "סוד או מפתח שלא הוגדר בסביבה", "config_frontend_build": "כתובת ה-API שנקבעת בזמן build של ה-frontend",
          "config_database": "חיבור למסד הנתונים", "config_deploy": "הגדרות הפריסה (Docker / שרת / proxy)"}

CAT_EN = {"auth": "authentication", "permission": "permissions", "validation": "input validation", "not_found": "a missing resource",
          "conflict": "a conflict with existing data", "timeout": "a timeout", "network": "the network / an external service",
          "database": "the database", "config": "configuration / environment", "startup": "server startup", "slow": "performance",
          "server": "a server error", "error": "an error path in the code", "rate_limit": "rate limiting",
          "config_local_default": "a default value that points at localhost", "config_required": "a required environment value that isn't set",
          "config_secret": "a secret or key missing from the environment", "config_frontend_build": "the API address fixed at frontend build time",
          "config_database": "the database connection settings", "config_deploy": "deployment settings (Docker / server / proxy)"}
CAT_HE["error"] = "נתיב שגיאה בקוד"
CAT_HE["config"] = "הגדרות / סביבה"


@dataclass
class Report:
    text: str
    hits: list = field(default_factory=list)
    info: dict = field(default_factory=dict)


def symptom(question: str) -> dict:
    q = question.lower()
    cats = [c for c, rx in SYMPTOM if re.search(rx, q, re.I)]
    status = [int(x) for x in re.findall(r"\b([45]\d\d)\b", q)]
    quoted = [m.strip(" .") for m in re.findall(r"[\"“”'`](.{8,160}?)[\"“”'`]", question)]
    quoted = [x.rstrip(".…").strip() for x in quoted if len(x.split()) >= 2]
    return {"cats": cats or ["server"], "status": status, "quoted": quoted}


def _words(t: str) -> set[str]:
    return {w for w in re.findall(r"[a-zA-Z][a-zA-Z0-9_]{2,}|[א-ת]{3,}", (t or "").lower())}


def _msg_match(quoted: str, msg: str) -> float:
    """How well a (possibly partial) quoted error matches a message literal (0..1)."""
    if not msg:
        return 0.0
    q, m = quoted.lower().rstrip(". "), msg.lower()
    if q in m or (len(m) >= 12 and m in q):
        return 1.0
    # a typo inside the quote ("chos" for "chaos"): every quoted word matches a message word in order,
    # exactly or one edit away -> it is the same message
    qw, mw = re.findall(r"\w+", q), re.findall(r"\w+", m)
    if len(qw) >= 3:
        j, ok = 0, True
        for w in qw:
            while j < len(mw) and not (mw[j] == w or (len(w) >= 4 and _one_edit(w, mw[j]))):
                j += 1
            if j == len(mw):
                ok = False
                break
            j += 1
        if ok and sum(w in mw for w in qw) >= len(qw) - 1:
            return 0.995
    a, b = _words(q), _words(m)
    return len(a & b) / len(a) if a else 0.0


def _one_edit(a: str, b: str) -> bool:
    if abs(len(a) - len(b)) > 1 or a == b:
        return a == b
    if len(a) == len(b):
        d = [i for i in range(len(a)) if a[i] != b[i]]
        return len(d) == 1 or (len(d) == 2 and d[1] == d[0] + 1 and a[d[0]] == b[d[1]] and a[d[1]] == b[d[0]])
    s, t = (a, b) if len(a) < len(b) else (b, a)
    return any(s == t[:i] + t[i + 1:] for i in range(len(t)))


def _literal_part(msg: str) -> str:
    """The longest stretch of a message that is literal text in the source (f-string holes, %s, ... cut)."""
    parts = [x.strip() for x in re.split(r"\{[^}]*\}|%[sdrf]|…|\.\.\.|\$\{\}", msg)]
    best = max(parts, key=len) if parts else ""
    return best[:60] if len(best) >= 8 else ""


def investigate(question: str, ix, intel, scope: list[str], symbols: list[int], fresh=None) -> Report | None:
    """`fresh` (freshness.Freshness): checks that the origin's evidence is still the current code.
    Without it (offline tools, old callers) the evidence is taken as of the indexed commit."""
    t0 = time.perf_counter()
    sym = symptom(question)
    repos = [r for r in (scope or list(intel.faults)) if r in intel.faults]
    if not repos:
        return None
    g = intel.graph
    steps = [f"symptom: {', '.join(sym['cats'])}" + (f", status {sym['status']}" if sym["status"] else "")
             + (f", message \"{sym['quoted'][0][:60]}\"" if sym["quoted"] else "")]

    # ---- 2. entry: exact message origin > named route/function > nothing
    origin = []
    if sym["quoted"]:
        for r in repos if scope else list(intel.faults):
            for p in intel.faults.get(r, []):
                s = max(_msg_match(q, p.get("msg", "")) for q in sym["quoted"])
                if s >= 0.6 and p["kind"] in ("raise", "error_response"):
                    origin.append((s, r, p))
        origin.sort(key=lambda x: -x[0])
        best = origin[0][0] if origin else 0
        origin = [o for o in origin if o[0] >= best - 0.05][:4]
        if origin:
            repos = sorted({o[1] for o in origin}) if not scope else repos
            steps.append(f"message origin: {len(origin)} place(s) raise it")
    # a quoted message that occurs nowhere in the indexed code is a fact worth stating: the cause can't
    # be read from this code (a library, the platform, another version, or a misquote)
    quote_missing = False
    if sym["quoted"] and not any(o[0] >= 0.8 for o in origin):
        needles = [q.lower()[:40] for q in sym["quoted"]]
        look = repos if scope else list(ix.repos)
        quote_missing = not any(n in c["text"].lower() for c in ix.chunks if c["repo"] in look for n in needles)
        if quote_missing:
            steps.append("the quoted message occurs nowhere in the indexed code")
    entry_nodes = list(symbols[:2])
    for s, r, p in origin[:2]:  # the function that raises the message is an entry too
        nid = next((i for i, n in enumerate(g.nodes) if n["repo"] == r and n["p"] == p["path"]
                    and n["t"] in ("function", "method") and n["l"] <= p["line"] <= (n["e"] or n["l"])), None)
        if nid is not None:
            entry_nodes.append(nid)

    # ---- 3. path: what runs from the entry (forward over calls / handled_by), bounded
    on_path: dict[tuple, int] = {}   # (repo, path, func) -> distance
    seen, frontier = set(), [(n, 0) for n in entry_nodes]
    while frontier and len(seen) < MAX_NODES and time.perf_counter() - t0 < TIME_BUDGET:
        n, d = frontier.pop(0)
        if n in seen:
            continue
        seen.add(n)
        nd = g.nodes[n]
        if nd["t"] in ("function", "method", "component", "hook", "test"):
            on_path[(nd["repo"], nd["p"], nd["n"].split(".")[-1])] = d
        if d >= MAX_DEPTH:
            continue
        for e in g.out[n]:
            if e[2] in ("calls", "handled_by", "invokes") and e[5] >= 0.5:
                frontier.append((e[1], d + 1))
    if entry_nodes:
        steps.append(f"followed the code from {len(entry_nodes)} entry point(s): {len(on_path)} functions on the path")

    # ---- 4. failure points: on the path first; otherwise the ones that match the symptom
    qwords = _words(question)
    related = {c for cat in sym["cats"] for c in RELATED.get(cat, [])} - set(sym["cats"])
    core_files = {r: set(sum((intel.arch.get(r, {}).get("layers", {}).get(l, []) for l in ("config", "entry", "data_access")), []))
                  for r in repos}
    scored = []
    for r in repos:
        for p in intel.faults.get(r, []):
            func = (p.get("func") or "").split(".")[-1]
            dist = on_path.get((r, p["path"], func))
            s = 0.0
            if p.get("cat") in sym["cats"]:
                s += 3
            elif p.get("cat") in related:
                s += 1.5
                if p["kind"] in ("except", "promise_catch") and p.get("swallow"):
                    s += 1.5   # a swallowed error is a classic hidden cause
            if p.get("code") and p["code"] in sym["status"]:
                s += 4
            if dist is not None:
                s += 3 - 0.5 * dist
            if sym["quoted"] and p.get("msg"):
                s += 6 * max(_msg_match(q, p["msg"]) for q in sym["quoted"])
            s += 0.4 * len(qwords & _words(f'{p.get("msg", "")} {p.get("cond", "")} {func} {p["path"]}'))
            if p["kind"] in ("except", "promise_catch") and p.get("swallow"):
                s += 1 if ("database" in sym["cats"] or "server" in sym["cats"]) else 0
            if p["kind"] in ("env", "env_required") and "config" in sym["cats"]:
                s += 1.5
            if TOOLING_CFG.search(p["path"]):
                s -= 2.5   # test-runner / bundler configs rarely explain a production failure
            if p["path"] in core_files.get(r, ()):
                s += 1.5   # files the architecture map knows as config / entry / data access
            if s >= 3 or dist is not None:
                scored.append((s, r, p, dist))
    scored.sort(key=lambda x: -x[0])
    # keep the strongest per category so competing hypotheses survive the cut, not 25 of the same kind
    points, per_cat = [], defaultdict(int)
    for item in scored:
        c = item[2].get("cat", "error")
        if per_cat[c] < (10 if c in sym["cats"] else 4):
            points.append(item)
            per_cat[c] += 1
        if len(points) >= MAX_POINTS:
            break

    # ---- 5. hypotheses per category
    by_cat: dict[str, list] = defaultdict(list)
    for s, r, p, dist in points:
        by_cat[p.get("cat", "error")].append((s, r, p, dist))
    hyps = []
    for cat, items in by_cat.items():
        score = sum(s for s, *_ in items[:4]) + (3 if cat in sym["cats"] else 0)
        for_ = [f'{r}:{p["path"]}:{p["line"]} {p["kind"]}' + (f' {p.get("exc")}' if p.get("exc") else "")
                + (f' {p.get("code")}' if p.get("code") else "") + (f' "{p["msg"][:70]}"' if p.get("msg") else "")
                + (f' when `{p["cond"][:80]}`' if p.get("cond") else "") + (f' (in {p["func"]}, {dist} hop(s) from the entry)' if dist is not None else "")
                for s, r, p, dist in items[:3]]
        against = []
        if cat in sym["cats"] and not any(d is not None for *_, d in items) and on_path:
            against.append("none of these is on the code path that runs from the entry")
        if sym["status"] and not any(p.get("code") in sym["status"] for _, _, p, _ in items) and cat not in ("config", "database", "timeout", "network"):
            against.append(f"no {sym['status'][0]} is raised in this category")
        hyps.append({"cat": cat, "score": round(score, 1), "for": for_, "against": against, "check": CHECKS.get(cat, CHECKS["error"])})
    for cat in sym["cats"]:  # a symptom category with no evidence at all is a hypothesis we couldn't support
        if cat not in by_cat and cat != "server":
            hyps.append({"cat": cat, "score": 0.0, "for": [], "against": ["no matching failure point found in the indexed code"],
                         "check": CHECKS.get(cat, CHECKS["error"])})
    # configuration failures: the generic "config" category becomes concrete hypotheses from the
    # project's environment map (localhost defaults, required values, build-time URLs, secrets, ...)
    env_files = []
    if {"config", "startup"} & set(sym["cats"]):
        envh = []
        for r in repos[:2]:
            for h in envmap.hypotheses(getattr(intel, "env", {}).get(r) or {}, sym["cats"]):
                envh.append({**h, "for": [f"{r}:{x}" if ":" in x.split(" ")[0] else x for x in h["for"]], "repo": r})
        if envh:
            gen = next((h for h in hyps if h["cat"] == "config"), None)
            base = gen["score"] if gen else max([h["score"] for h in hyps] + [10])
            top = max(h["score"] for h in envh)
            hyps = [h for h in hyps if h["cat"] != "config"]
            for h in envh:
                hyps.append({"cat": h["cat"], "score": round(base * h["score"] / top, 1), "for": h["for"], "against": h["against"],
                             "check": h["check"]})
                env_files += [(h["repo"], f) for f in h["files"][:2]]
            steps.append(f"environment map: {len(envh)} configuration hypotheses")
    hyps.sort(key=lambda h: -h["score"])
    hyps = hyps[:6]

    # ---- 6. evidence integrity: an origin proves something only if it is still the current code
    exact = [o for o in origin if o[0] >= 0.99]   # exact, or the same message with one typo
    if any(o[0] >= 1.0 for o in exact):            # an exact quote beats near-identical messages elsewhere
        exact = [o for o in exact if o[0] >= 1.0]
    evidence, stale = [], []
    if fresh is not None and exact:
        kept = []
        for s, r, p in exact:
            ev = fresh.verify(ix, r, p["path"], p["line"], expect=_literal_part(p.get("msg") or ""),
                              intel_commit=getattr(intel, "commits", {}).get(r))
            evidence.append(ev)
            if ev["status"] in TRUSTED:
                kept.append((s, r, {**p, "line": ev["line"]}))
            else:
                stale.append((r, p, ev))
        exact = kept
        if stale:
            steps.append(f"evidence check: {len(stale)} origin(s) not confirmed in the current code")

    same_func = len({(r, p["path"], p["func"]) for _, r, p in exact}) == 1
    # a stale origin whose message is still in the current file (or couldn't be checked) is still a
    # possible place: the origin can't be called unique, so no proof
    pending = [x for x in stale if x[2]["status"] == "unverified" or x[2].get("current_line")]
    if pending:
        r, p, ev = pending[0]
        verdict = (f"MOST LIKELY: the message is raised at {r}:{p['path']}:{p['line']} in the indexed code (commit "
                   f"{ev['indexed_commit'][:7] or '?'}), but that couldn't be confirmed against the current code ({ev['note']})."
                   + (f" It is also raised at {exact[0][1]}:{exact[0][2]['path']}:{exact[0][2]['line']}." if exact else "")
                   + " Not proven until it is.")
    elif len(exact) == 1:
        s, r, p = exact[0]
        verdict = (f"PROVEN ORIGIN: the message is raised only at {r}:{p['path']}:{p['line']} (in {p['func']})"
                   + (f", when `{p['cond']}`" if p.get("cond") else ", (no guarding condition: read the lines above it)")
                   + ". Why that condition is true at runtime still needs the inputs / data / environment.")
    elif exact and same_func:
        s, r, p = exact[0]
        verdict = (f"PROVEN ORIGIN: the message is raised in {r}:{p['path']} ({p['func']}) in {len(exact)} places - "
                   + "; ".join(f"line {q['line']} when `{q.get('cond') or '?'}`" for _, _, q in exact)
                   + ". Which of these conditions is true needs the runtime inputs; the checks below tell them apart.")
    elif stale:
        r, p, ev = stale[0]
        verdict = (f"INSUFFICIENT EVIDENCE: the indexed code (commit {ev['indexed_commit'][:7] or '?'}) raised this message at "
                   f"{r}:{p['path']}:{p['line']}, but {ev['note']}. The index is out of date for this file; the cause can't be "
                   "named from it.")
    elif len(hyps) >= 2 and hyps[0]["score"] >= 1.5 * max(hyps[1]["score"], 1) and hyps[0]["for"]:
        verdict = f"MOST LIKELY: {CAT_EN.get(hyps[0]['cat'], hyps[0]['cat'])} (score {hyps[0]['score']} vs {hyps[1]['score']}) - a hypothesis, not proven."
    elif hyps and hyps[0]["for"] and len(hyps) == 1:
        verdict = f"MOST LIKELY: {CAT_EN.get(hyps[0]['cat'], hyps[0]['cat'])} - the only category with evidence; still a hypothesis."
    else:
        verdict = "INSUFFICIENT EVIDENCE to name one cause: several hypotheses fit equally; use the checks below to tell them apart."
    missing = ["runtime values: the request payload, the user's role/token, the data in the database",
               "the server log / traceback of the failing call"]
    if "config" in sym["cats"] or any(h["cat"] == "config" for h in hyps):
        envs = sorted({p["msg"] for r in repos for p in intel.faults.get(r, []) if p["kind"] in ("env", "env_required") and p.get("msg")})[:12]
        if envs:
            missing.insert(0, "the environment variables in each environment: " + ", ".join(envs))

    # error handling on the path: swallowed errors hide the real cause
    swallowed = [f'{r}:{p["path"]}:{p["line"]} except {p.get("exc", "")}' for s, r, p, d in points if p["kind"] in ("except", "promise_catch") and p.get("swallow")][:3]
    tests = []
    for n in entry_nodes + [i for i in list(seen)[:20]]:
        for e in g.out[n] if n < len(g.out) else []:
            if e[2] == "tested_by":
                tests.append(g.label(e[1]))
    tests = list(dict.fromkeys(tests))[:5]

    lines = ["# Root-cause investigation (deterministic: code paths, raise sites and conditions; no model)",
             "Steps: " + "; ".join(steps), "Verdict: " + verdict, "Hypotheses, strongest evidence first:"]
    for i, h in enumerate(hyps, 1):
        lines.append(f"{i}. {CAT_EN.get(h['cat'], h['cat'])} (evidence score {h['score']})")   # readable: the model repeats it
        lines += [f"   for: {x}" for x in h["for"]] or ["   for: (none)"]
        lines += [f"   against: {x}" for x in h["against"]]
        lines.append(f"   check: {h['check']}")
    if swallowed:
        lines.append("Errors swallowed on the path (they can hide the real cause): " + "; ".join(swallowed))
    lines.append("Tests that cover this path: " + ("; ".join(tests) if tests else "none found"))
    lines.append("Missing to be certain: " + "; ".join(missing))

    # evidence: the exact code of the origin and the strongest failure points
    hits, seen_c = [], set()
    for s, r, p in origin[:2]:
        h = ix.chunk_at(r, p["path"], p["line"])
        if h and h.chunk["id"] not in seen_c:
            seen_c.add(h.chunk["id"])
            hits.append(h)
    for r, path in dict.fromkeys(env_files):   # the settings / deployment files behind the config hypotheses
        if len(hits) >= 4:
            break
        for i in ix.chunks_of(r, path)[:1]:
            c = ix.chunks[i]
            if c["id"] not in seen_c:
                seen_c.add(c["id"])
                from .search import Hit
                hits.append(Hit(c, 1.0, []))
    for s, r, p, d in points[:8]:
        if len(hits) >= 7:
            break
        h = ix.chunk_at(r, p["path"], p["line"])
        if h and h.chunk["id"] not in seen_c:
            seen_c.add(h.chunk["id"])
            hits.append(h)
    if quote_missing:
        verdict = ("INSUFFICIENT EVIDENCE: the quoted message does not occur anywhere in the indexed code of "
                   + ", ".join(repos[:3]) + ". It may come from a library, the platform or another version; nothing here "
                   "can be named as its cause.")
    # contradictions the answer must not hide
    conflicts = []
    if len({(r, p["path"], p.get("func")) for sc, r, p in origin if sc >= 0.99}) > 1 and not (len(exact) == 1 or (exact and same_func)):
        conflicts.append({"type": "multi_origin", "detail": ", ".join(f'{r}:{p["path"]}:{p["line"]}' for _, r, p in origin[:3])})
    if hyps and hyps[0]["for"] and hyps[0]["against"]:
        conflicts.append({"type": "against", "detail": "; ".join(hyps[0]["against"]), "cat": hyps[0]["cat"]})
    if len(hyps) >= 2 and hyps[1]["for"] and hyps[0]["score"] and hyps[1]["score"] >= 0.8 * hyps[0]["score"]:
        conflicts.append({"type": "close", "detail": f"{CAT_EN.get(hyps[0]['cat'], hyps[0]['cat'])} / {CAT_EN.get(hyps[1]['cat'], hyps[1]['cat'])}",
                          "a": hyps[0]["cat"], "b": hyps[1]["cat"]})
    for r, p, ev in stale:
        conflicts.append({"type": "stale", "detail": f"{p['path']}:{p['line']}: {ev['note']}"})
    if evidence:
        lines.append("Evidence vs the current code: " + "; ".join(
            f'{e["path"]}:{e["indexed_line"]} {e["status"]}' + (f' (now line {e["line"]})' if e["line"] != e["indexed_line"] else "")
            + f' [indexed {e["indexed_commit"][:7] or "?"}, GitHub {(e["current_commit"] or "unknown")[:7]}]' for e in evidence))
    if conflicts:
        lines.append("Conflicting evidence: " + " | ".join(f'{c["type"]}: {c["detail"]}' for c in conflicts))
    od = None
    if verdict.startswith("PROVEN") and exact:
        _, r, p = exact[0]
        od = {"repo": r, "path": p["path"], "line": p["line"], "func": p.get("func"), "cond": p.get("cond"),
              "places": [{"line": q["line"], "cond": q.get("cond")} for _, _, q in exact]}
    head = verdict.split(":")[0]
    canon = next((c for c in ("PROVEN ORIGIN", "MOST LIKELY", "INSUFFICIENT EVIDENCE") if head.startswith(c)), head)
    info = {"verdict": canon, "verdict_text": verdict, "origin_detail": od,
            "top_detail": ({"cat": hyps[0]["cat"], "cat_he": CAT_HE.get(hyps[0]["cat"], hyps[0]["cat"]),
                            "cat_en": CAT_EN.get(hyps[0]["cat"], hyps[0]["cat"]), "for": hyps[0]["for"][:2],
                            "check": hyps[0]["check"]} if hyps and hyps[0]["for"] else None),
            "ranked": [{"cat": h["cat"], "cat_he": CAT_HE.get(h["cat"], h["cat"]), "cat_en": CAT_EN.get(h["cat"], h["cat"]),
                        "score": h["score"], "has_evidence": bool(h["for"]),
                        "check": h["check"]} for h in hyps],
            "conflicts": [] if quote_missing else conflicts, "evidence": evidence, "quote_missing": quote_missing,
            "scope": repos[:3],
            "top": hyps[0]["cat"] if hyps else None, "hypotheses": [(h["cat"], h["score"]) for h in hyps],
            "points": len(points), "path_functions": len(on_path), "origin": [f'{r}:{p["path"]}:{p["line"]}' for s, r, p in origin[:3]],
            "ms": round((time.perf_counter() - t0) * 1000, 1)}
    return Report("\n".join(lines)[:4500], hits, info)


ARCH_Q = re.compile(r"ארכיטקט|שכבות|שכבה|בנוי|מבנה|\b(?:layers?|architecture|structure|organi[sz]ed)\b|\bhow\b.*\b(?:built|assembled|wired)\b|"
                    r"\bboot(?:s|ed|strap(?:ped)?)?\b|עולה בדפדפן|(?:נטענ|נפתח|מתחיל)\w* בדפדפן|in the browser|מאותחל|\bentry ?points?\b|נקודת (?:ה)?כניסה|\bwhere does\b.*\bstart\b|מתחיל|"
                    r"\bend to end\b|מקצה לקצה|\bbackground\b|ברקע|\breal.?time\b|זמן אמת|\blive updates\b|\bexternal services\b|שירותים חיצוניים|"
                    r"\bintegrat\w*|אינטגרצי|\bhandled globally\b|גלובלי|\bconfiguration\b|הגדרות|\bdata model\b|מודל הנתונים|\bdatabase connection\b|"
                    r"חיבור למסד|\bnavigation\b|ניווט|\brouting\b|איך עובד|איך .* עובדת|\bhow does (?:the )?(?:\w+ ){0,3}(?:auth\w*|login|sign.?in)\b.*\bwork", re.I)
LAYER_Q = [("bootstrap", r"boot|bootstrap|browser|דפדפן|מאותחל|frontend start|client side|צד הלקוח"),
           ("entry", r"entry|start|assembled|נקודת (?:ה)?כניסה|מתחיל|server start|השרת"),
           ("routing", r"navigation|ניווט|routing|router|pages|מסכים"),
           ("api", r"\\bapi\\b|\\bendpoints?\\b|\\broutes\\b|נקודות קצה"),
           ("data_access", r"database connection|חיבור למסד|session|engine|db connection|connection pool"),
           ("data_model", r"data model|מודל הנתונים|tables|טבלאות|schema|סכמה|models"),
           ("auth", r"\\bauth\\w*|\\blog ?in\\b|אימות|התחבר|\\bpasswords?\\b|סיסמ|\\btokens?\\b|הרשא"),
           ("async", r"\\bbackground\\b|ברקע|\\bjobs?\\b|\\bschedul\\w+|\\bworkers?\\b|\\basync\\b|תזמון"),
           ("realtime", r"\\breal.?time\\b|זמן אמת|\\blive\\b|websocket|\\bpush\\w*|\\bstreaming\\b"),
           ("integrations", r"external|חיצוני|integrat|אינטגרצי|third.party|api keys?"),
           ("error_handling", r"errors?.*(?:handled|globally)|שגיאות|error handling|גלובלי|crash"),
           ("config", r"config|setting|הגדרות|environment|env\b|משתני סביבה")]


def architecture(question: str, ix, intel, scope: list[str]) -> Report | None:
    """The layers of the project(s), and the code of the layers the question is about."""
    repos = [r for r in scope if r in intel.arch] if scope else []
    if not repos:
        return None
    want = [l for l, rx in LAYER_Q if re.search(rx, question, re.I)]
    lines = ["# Architecture map (from code signals: entry points, routers, data access, auth, background work...)"]
    hits, seen = [], set()
    for r in repos[:2]:
        a = intel.arch[r]
        layers = a.get("layers", {})
        lines.append(f"## {r}")
        for layer in ("entry", "bootstrap", "routing", "api", "data_access", "data_model", "auth", "async", "realtime",
                      "integrations", "error_handling", "config"):
            if layers.get(layer):
                mark = " <- asked" if layer in want else ""
                lines.append(f"- {layer}: " + ", ".join(layers[layer][:5]) + mark)
        missing = [l for l in want if not layers.get(l)]
        if missing:
            lines.append("- not found in the code: " + ", ".join(missing))
        for layer in (want or ["entry", "bootstrap", "api", "data_access"])[:4]:
            for path in layers.get(layer, [])[:2]:
                for i in ix.chunks_of(r, path):
                    c = ix.chunks[i]
                    if c.get("kind") in ("code", "config", "page") and c["id"] not in seen:
                        seen.add(c["id"])
                        from .search import Hit
                        hits.append(Hit(c, 1.0, []))
                        break
    return Report("\n".join(lines)[:3000], hits[:6], {"layers_asked": want, "repos": repos[:2]})


def table_files(intel, repo: str, tables: list[str]) -> list[tuple[str, int]]:
    """Where tables are defined (CREATE TABLE / __tablename__), for route -> database flows."""
    out = []
    for t in tables:
        loc = (intel.arch.get(repo, {}).get("tables") or {}).get(t.lower())
        if loc:
            path, line = loc.rsplit(":", 1)
            out.append((path, int(line)))
    return out


ASYNC_Q = re.compile(r"try.?catch|unhandled|\basync\b|\bawait\b|promise|swallow|בולע|בלי טיפול|ללא טיפול|נבלע|silently|בשקט", re.I)


def async_risks(question: str, ix, intel, scope: list[str]) -> Report | None:
    """Where async work can fail unhandled, and where errors are swallowed (JS/TS and Python)."""
    repos = [r for r in scope if r in intel.faults] if scope else []
    if not repos:
        return None
    lines = ["# Error-handling map (static: awaits outside any try, swallowed catch blocks / .catch handlers, rejections)"]
    hits, seen = [], set()
    for r in repos[:2]:
        pts = intel.faults[r]
        un = [p for p in pts if p["kind"] == "await" and not p.get("in_try")]
        sw = [p for p in pts if p["kind"] in ("except", "promise_catch") and p.get("swallow")]
        rj = [p for p in pts if p["kind"] == "reject"]
        lines.append(f"## {r}: {len(un)} awaits outside a try, {len(sw)} swallowed errors, {len(rj)} rejections")
        for label, xs in (("await outside try", un), ("swallowed", sw), ("rejection", rj)):
            for p in xs[:8]:
                lines.append(f"- {label}: {p['path']}:{p['line']} in {p.get('func') or '(module)'}" + (f" ({p['msg']})" if p.get("msg") else ""))
        for p in (sw[:4] + un[:4]):
            h = ix.chunk_at(r, p["path"], p["line"])
            if h and h.chunk["id"] not in seen:
                seen.add(h.chunk["id"])
                hits.append(h)
    return Report("\n".join(lines)[:3500], hits[:6], {"repos": repos[:2]})
