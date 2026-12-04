"""Reasoning orchestrator: decide how much work a question needs, then gather the right evidence.

1. Understand: intent(s), the code names it mentions (found in the knowledge graph), the projects in
   play, and a complexity score - from the question's structure, not one keyword.
2. Plan: a simple answer, a wider search, or a multi-step investigation, plus which analyses apply
   (impact map, flow path, hypotheses, scan findings, criteria comparison, doc-vs-code drift).
3. Gather: every analysis is deterministic code (graph walks, the scan, metrics); no extra model
   calls. Each result becomes a source the model cites, with its confidence and its limits.
4. Budget: fixed limits on hypotheses, searches, graph depth and time; what wasn't reached is said.
"""
from __future__ import annotations

import re
import time
from dataclasses import dataclass, field

from . import graph as G, rootcause, scan

TIME_BUDGET = 1.2
MAX_HYPOTHESES = 6

INTENTS = {
    "impact": re.compile(r"אם (?:אשנה|נשנה|נמחק|אמחק|אסיר|נסיר|נחליף|אחליף)|מה יקרה אם|ישפיע|יושפע|ייפגע|יישבר|תלוי ב|מי קורא ל|מי משתמש ב|"
                         r"who calls|what (?:breaks|depends)|impact of|if (?:i|we) (?:change|remove|delete|rename|replace)|"
                         r"what happens if|depend(?:s|encies) on|callers? of|used by", re.I),
    "flow": re.compile(r"מה קורה (?:אחרי|כש)|מסלול|זרימ|שלב אחרי שלב|איך .* מגיע ל|end.to.end|what happens (?:when|after)|"
                       r"flow of|step by step|request (?:path|lifecycle)|how does .* reach", re.I),
    "debug": re.compile(r"למה .*(?:נכשל|לא עובד|קורס|נתקע|שגיאה|מחזיר|איטי|לא נשמר|לא מצליח|נדח|מקבל|עובד אצלי)|מדוע .*(?:נכשל|לא)|באג|תקלה|"
                        r"שגיאה|קורס|נתקע|לא נשמר|לא מצליח להתחבר|שגיאת הרשאה|לא זמין|"
                        r"why (?:does|is|do|would|can'?t|isn'?t) .*(?:fail|break|crash|error|slow|hang|return|reject|saved|log in|forbidden|denied|time)|"
                        r"\bbug\b|debug|doesn'?t work|not working|keeps failing|what could be wrong|root cause|the error|i get .*error|"
                        r"works locally|fails? in production|crash|time(?:s|d)? ?out|not (?:being )?saved|\b[45]\d\d\b|"
                        r"still uses|עדיין משתמש|wrong (?:api )?(?:address|url)|כתובת (?:API )?לא נכונה|לא עולה|won'?t start|"
                        r"works on my machine|fails? after (?:i |we )?deploy|עובד אצלי|נכשל אחרי (?:ה)?פריסה", re.I),
    "architecture": rootcause.ARCH_Q,
    "async_risk": rootcause.ASYNC_Q,
    "findings": re.compile(r"מצא\b.{0,25}(?:בעי|באג|חולש)|(?:ה)?בעיות (?:ה)?(?:הנדסיות|חשובות|מרכזיות|בקוד)|נקודות (?:ה)?כשל|שאף אחד (?:עוד )?לא שאל|"
                           r"מה (?:הכי )?(?:בעייתי|חלש)|חוב טכני|find (?:me )?(?:problems|issues|bugs|weak)|failure points|"
                           r"what'?s wrong|technical debt|weak(?:ness|nesses|est)|risks?\b|code smells?|"
                           r"(?:find|list|show|what are|top|biggest|main)\b[^.?]{0,50}\b(?:problems|issues|bugs|weaknesses|risks|flaws)", re.I),
    "security": re.compile(r"אבטח|פרצ|חולש|פגיע|security|vulnerab|insecure|exploit|injection|xss|csrf", re.I),
    "readiness": re.compile(r"מוכ(?:ן|נה|נות) ל[- ]?(?:production|פרודקשן|ייצור)|production[- ]?ready|ready for production|מוכנות|"
                           r"closest to production|קרוב ל[- ]?(?:production|פרודקשן)|production readiness|בשל(?:ות)? ל", re.I),
    "cross": re.compile(r"למחזר|שימוש חוזר|לשתף בין|reus|משותפ|בין הפרויקטים|across (?:my |all )?projects|"
                        r"הארכיטקטורה הטובה|best architecture|(?:ה)?חוזקות|strengths|חוזרות|recurring|הכי (?:קרוב|מתקדם|בשל)|"
                        r"most mature|למדתי|learned|שאר הפרויקטים|other projects|השווה|compare", re.I),
    "improve": re.compile(r"איזה שינוי ייתן|השיפור הגדול|הכי משתלם|biggest (?:improvement|win)|what should i (?:fix|improve) first|"
                          r"מה (?:כדאי|לתקן|לשפר) קודם|priorit", re.I),
    "drift": re.compile(r"סתיר|contradict|mismatch|תיעוד (?:מול|לבין)|מתועד(?:ת)? לבין|docs? (?:vs|versus|match|out of date)|"
                        r"documented .* (?:vs|versus|but)|outdated docs", re.I),
}

# hypothesis families for "why does X fail?": each searched separately inside the project
HYPOTHESES = [
    ("authentication", "auth token login session jwt expired unauthorized 401"),
    ("permissions", "permission role forbidden 403 access allowed admin"),
    ("network / external service", "timeout fetch request retry connection network status"),
    ("data / validation", "validate schema invalid missing field null parse"),
    ("backend logic / errors", "exception error raise except catch handler 500"),
    ("configuration / environment", "env environment variable config setting default"),
]


@dataclass
class Plan:
    level: str                       # simple | expanded | investigate
    intents: list[str] = field(default_factory=list)
    symbols: list[int] = field(default_factory=list)
    complexity: int = 0
    reasons: list[str] = field(default_factory=list)


def understand(question: str, intel, repos: list[str] | None) -> Plan:
    q = question.strip()
    intents = [k for k, rx in INTENTS.items() if rx.search(q)]
    if "debug" not in intents and intel is not None and getattr(intel, "faults", None):
        # a quoted text that the code raises is an error report, whatever the wording (or typos) around it
        quoted = rootcause.symptom(q)["quoted"]
        if quoted and any(rootcause._msg_match(x, p.get("msg", "")) >= 0.8 for r in (repos or list(intel.faults))
                          for p in intel.faults.get(r, []) if p["kind"] in ("raise", "error_response") for x in quoted):
            intents.append("debug")
    if intel is not None and re.search(r"\b[A-Z][A-Z0-9]*(?:_[A-Z0-9]+)+\b", q) and any(
            name in ((getattr(intel, "env", {}).get(r) or {}).get("vars") or {})
            for r in (repos or []) for name in re.findall(r"\b[A-Z][A-Z0-9]*(?:_[A-Z0-9]+)+\b", q)):
        intents.append("config_value")   # names a configuration value the code reads
    syms = intel.graph.find(q, repos or None) if intel is not None and len(intel.graph) else []
    if not syms and intel is not None and len(intel.graph) and set(intents) & {"impact", "flow", "debug"}:
        syms = intel.graph.find(q, repos or None, loose=True)
    score = 0
    reasons = []
    words = len(q.split())
    if words >= 14:
        score += 1
        reasons.append("long question")
    if len(re.findall(r"[?？]|\bו(?:גם|איך|מה)\b|\band (?:how|what|why)\b", q)) >= 2:
        score += 1
        reasons.append("several parts")
    if intents:
        score += 1 + (len(intents) > 1)
        reasons.append("intent: " + ", ".join(intents))
    if syms:
        score += 1
        reasons.append("names code: " + ", ".join(intel.graph.nodes[i]["n"] for i in syms))
    if repos and len(repos) > 1:
        score += 1
        reasons.append(f"{len(repos)} projects")
    # any recognised engineering intent deserves at least the matching analysis
    level = "investigate" if score >= 3 or set(intents) & {"impact", "debug", "findings", "readiness", "improve", "drift"} \
        else "expanded" if score >= 2 or intents or syms else "simple"
    return Plan(level, intents, syms, score, reasons)


def anchored(question: str, intel, scope: list[str]) -> str:
    """Why the model's query rewrite can be skipped ("" = it can't): the deterministic layer already
    holds strong anchors - a code name, a quoted error message, an endpoint path, or an engineering
    intent inside a named project. Vague questions still get the rewrite."""
    if intel is None or not len(intel.graph):
        return ""
    if re.search(r"[\"“”'`][^\"“”'`]{8,}[\"“”'`]", question):
        return "quoted message"
    if re.search(r"(?<![\w.])/[a-z][\w/{}-]{2,}", question):
        return "endpoint path"
    if intel.graph.find(question, scope or None, limit=1):
        return "code name"
    intents = {k for k, rx in INTENTS.items() if rx.search(question)}
    if scope and intents & {"debug", "architecture", "impact", "flow"}:
        return "intent in a named project"
    return ""


def _tables_from(g, start: int, depth: int = 2) -> list[str]:
    """Tables a handler reaches (reads_from / writes_to), through the functions it calls."""
    tabs, frontier, seen = [], [(start, 0)], set()
    while frontier and len(seen) < 40:
        n, d = frontier.pop(0)
        if n in seen:
            continue
        seen.add(n)
        for e in g.out[n]:
            if e[2] in ("reads_from", "writes_to") and g.nodes[e[1]]["n"] not in tabs:
                tabs.append(g.nodes[e[1]]["n"])
            elif e[2] == "calls" and d < depth:
                frontier.append((e[1], d + 1))
    return tabs


def _src(title: str, text: str, repo: str) -> dict:
    return {"id": f"{repo}:(analysis):{title}", "repo": repo, "path": "(analysis)", "start": 1, "end": 1,
            "title": title, "kind": "analysis", "text": text, "score": 1.0, "terms": [], "url": ""}


def gather(plan: Plan, question: str, ix, intel, repos: list[str], home: str, fresh=None) -> tuple[list[dict], list, dict]:
    """(analysis sources, extra search hits, info for the UI)."""
    t0 = time.perf_counter()
    out: list[dict] = []
    extra_hits: list = []
    info: dict = {"level": plan.level, "intents": plan.intents, "reasons": plan.reasons, "analyses": []}
    if intel is None or not len(intel.graph):
        return out, extra_hits, info
    g = intel.graph
    scope = repos or None
    where = repos[0] if len(repos) == 1 else home
    rca = None
    if "debug" in plan.intents:
        rca = rootcause.investigate(question, ix, intel, repos, plan.symbols, fresh=fresh)
        if rca is not None:
            out.append(_src("Root-cause investigation", rca.text, rca.hits[0].chunk["repo"] if rca.hits else where))
            extra_hits = rca.hits + extra_hits
            info["rootcause"] = rca.info
            info["analyses"].append(f"root cause: {rca.info['verdict'].lower()}, {len(rca.info['hypotheses'])} hypotheses")
    envq = re.findall(r"\b[A-Z][A-Z0-9]*(?:_[A-Z0-9]+)+\b", question)
    if envq and repos:   # a named configuration value: where it is read, its default, where deployment sets it
        lines, hits_env = [], []
        for r in repos[:2]:
            V = (getattr(intel, "env", {}).get(r) or {}).get("vars") or {}
            for name in dict.fromkeys(envq):
                v = V.get(name)
                if not v:
                    continue
                lines.append(f"## {name} in {r} ({v['kind']})")
                for x in v["reads"]:
                    lines.append(f"- read at {x['path']}:{x['line']} ({x['side']}"
                                 + (", build time" if x.get("build_time") else "")
                                 + (f", default {x['dflt']}" if x.get("dflt") else ", has a default" if x["default"] else ", NO default: required")
                                 + (", the default points at localhost" if x.get("local_default") else "") + ")")
                    h = ix.chunk_at(r, x["path"], x["line"])
                    if h:
                        hits_env.append(h)
                for d in v["defined"]:
                    lines.append(f"- set in {d['path']}:{d['line']} ({d['where']})")
                if not v["defined"]:
                    lines.append("- not set in any deployment file of the repository (Dockerfile, compose, render.yaml, .env.example)")
        if lines:
            out.append(_src("Configuration values", "# Configuration values named in the question (environment map)\n" + "\n".join(lines),
                            repos[0]))
            extra_hits = hits_env[:4] + extra_hits
            info["analyses"].append(f"configuration: {len(set(envq))} value(s)")
    if "async_risk" in plan.intents and repos:
        ar = rootcause.async_risks(question, ix, intel, repos)
        if ar is not None:
            out.append(_src("Error-handling map", ar.text, repos[0]))
            extra_hits = ar.hits + extra_hits
            info["analyses"].append("error-handling map")
    if "architecture" in plan.intents and repos:
        arc = rootcause.architecture(question, ix, intel, repos)
        if arc is not None:
            out.append(_src("Architecture map", arc.text, repos[0]))
            extra_hits = arc.hits + extra_hits
            info["analyses"].append(f"architecture: {', '.join(arc.info['layers_asked']) or 'overview'}")

    if plan.symbols and ("impact" in plan.intents or ("findings" not in plan.intents and "debug" not in plan.intents
                                                       and plan.level == "investigate")):
        rep = g.impact(plan.symbols[:2])
        out.append(_src("Impact analysis", G.impact_text(rep), g.nodes[plan.symbols[0]]["repo"]))
        info["impact"] = {"changed": rep["changed"], "total": rep["total_affected"],
                          "affected": [{k: a[k] for k in ("node", "distance", "risk", "confidence", "certainty", "evidence")}
                                       for a in rep["affected"][:12]],
                          "tests": [t["test"] for t in rep["tests_to_run"][:8]]}
        info["analyses"].append(f"impact map: {rep['total_affected']} affected, {len(rep['tests_to_run'])} tests")
        # the code of the most affected places, so the answer can show the lines
        for a in rep["affected"][:4]:
            hits = ix.search(f"{a['node'].split(' ')[1]} {a['path']}", k=1, repo=a["repo"])
            extra_hits.extend(hits)

    if plan.symbols and ("flow" in plan.intents or ("impact" not in plan.intents and plan.level != "simple")):
        if len(plan.symbols) >= 2:
            hops = g.path(plan.symbols[0], plan.symbols[1])
            if hops:
                out.append(_src("Flow path", "# Path between the two components (knowledge graph)\n" + "\n".join(f"- {h}" for h in hops),
                                g.nodes[plan.symbols[0]]["repo"]))
                info["analyses"].append(f"flow path: {len(hops)} hops")
        for sym in plan.symbols[:2]:   # an endpoint: bring the code of who calls it and who serves it
            if g.nodes[sym]["t"] == "route":
                for e in g.inc[sym] + g.out[sym]:
                    if e[2] in ("invokes", "handled_by"):
                        other = g.nodes[e[0] if e[1] == sym else e[1]]
                        h = ix.chunk_at(other["repo"], other["p"], other["l"]) or next(iter(ix.search(f'{other["n"]} {other["p"]}', k=1, repo=other["repo"])), None)
                        if h:
                            extra_hits.append(h)
                        if e[2] == "handled_by":   # ... and on to the tables it reads/writes, and where they are defined
                            tabs = _tables_from(g, e[1])
                            for path, line in rootcause.table_files(intel, other["repo"], tabs)[:2]:
                                th = ix.chunk_at(other["repo"], path, line)
                                if th:
                                    extra_hits.append(th)
                            if tabs:
                                info["analyses"].append(f"route to tables: {', '.join(tabs[:3])}")
        nb = g.neighborhood(plan.symbols[0])
        lines = [f"# Direct relations of {nb['node']} (knowledge graph, both directions)"]
        lines += [f"- it {e['relation']} {e['node']} — evidence {e['evidence']}, confidence {e['confidence']}" for e in nb["outgoing"]]
        lines += [f"- {e['node']} {e['relation']} it — evidence {e['evidence']}, confidence {e['confidence']}" for e in nb["incoming"]]
        if len(lines) > 1:
            out.append(_src("Relations", "\n".join(lines), g.nodes[plan.symbols[0]]["repo"]))
            info["analyses"].append(f"relations: {len(lines) - 1}")

    if "debug" in plan.intents and rca is None:
        lines = ["# Competing hypotheses (each searched separately; evidence for and against, not a diagnosis)"]
        n = 0
        for name, terms in HYPOTHESES[:MAX_HYPOTHESES]:
            if time.perf_counter() - t0 > TIME_BUDGET:
                lines.append("(time budget reached: remaining hypotheses not checked)")
                break
            hits = []
            for r in (repos or [None])[:3]:
                hits += ix.search(f"{question} {terms}", k=2, repo=r)
            hits = [h for h in hits if h.score > 0][:2]
            n += 1
            if hits:
                extra_hits.extend(hits)
                lines.append(f"- {name}: related code found in " + ", ".join(f"{h.chunk['repo']}:{h.chunk['path']}:{h.chunk['start']}" for h in hits)
                             + " — check whether this path can produce the failure.")
            else:
                lines.append(f"- {name}: no related code found in the sources — less likely, or outside the indexed code.")
        out.append(_src("Hypotheses", "\n".join(lines), where))
        info["analyses"].append(f"hypotheses: {n}")

    if set(plan.intents) & {"findings", "security", "improve", "readiness"} or (plan.level == "investigate" and not plan.symbols):
        rows = intel.open_findings(scope)
        if "security" in plan.intents:
            rows = [f for f in rows if f["category"] == "security"] or rows
        if rows:
            txt = scan.findings_text(rows, None, limit=14 if not scope or len(scope) > 1 else 10)
            out.append(_src("Scan findings", txt, where))
            info["analyses"].append(f"scan: {len(rows)} open findings")
            info["findings"] = [{k: f[k] for k in ("id", "repo", "severity", "title")} | {"where": f"{f['evidence']['path']}:{f['evidence']['line']}"}
                                for f in sorted(rows, key=lambda f: (scan.SEV.index(f["severity"]), -f["confidence"]))[:10]]

    if set(plan.intents) & {"cross", "readiness", "improve"} or (not repos and "findings" in plan.intents):
        txt = intel.compare_text(None if "cross" in plan.intents or not repos else repos)
        if txt:
            out.append(_src("Project comparison", txt, home))
            info["analyses"].append("criteria comparison")

    if "drift" in plan.intents:
        rows = [f for f in intel.open_findings(scope) if f["rule"] == "doc-drift"]
        txt = "# Documentation vs code (automatic check)\n" + ("\n".join(
            f"- {f['repo']}: {f['evidence']['path']}:{f['evidence']['line']} mentions {f['title'].split('mention ')[-1]}" for f in rows[:20])
            if rows else "- Every file path named in the docs exists in the code (only backticked paths are checked).")
        out.append(_src("Docs vs code", txt, where))
        info["analyses"].append(f"doc drift: {len(rows)}")

    for a in out:  # link each analysis to its project on GitHub, like every other source
        a["url"] = ix.github_url(a) if a["repo"] in ix.repos else ""
        if not a["url"] and ix.repos:
            a["url"] = next((ix.github_url({**a, "repo": r}) for r in ix.repos if ix.repos[r].get("url")), "")
    info["ms"] = round((time.perf_counter() - t0) * 1000, 1)
    return out, extra_hits, info
