"""Investigation mode: bounded, multi-step evidence gathering for questions one search can't answer.

"Where are the security risks in my projects?", "what happens after the user submits the login
form?", "if I change this model, what breaks?". A single search returns the 8 chunks that share the
most words with the question; these questions need evidence from several places. So:

1. classify the question (security, flow, impact, tests, architecture review) - plain rules, no model;
2. break it into focused sub-queries for that kind of question;
3. search each one inside the projects in play;
4. follow the code graph one hop: for the functions found, add the cards of what calls them,
   what they call and which tests reference them (all by name, so marked as likely);
5. stop at fixed limits and report what was searched, so the answer can say what it covered.

No extra model calls: the steps are deterministic and take milliseconds, so the answer still starts
fast. Every limit is a constant here and the whole run is capped in time.
"""
from __future__ import annotations

import re
import time
from dataclasses import dataclass, field

MAX_SUBQUERIES = 5
PER_SUBQUERY = 3
MAX_EXPAND = 6          # graph neighbours added
MAX_SOURCES = 18
MAX_SOURCES_WIDE = 24   # account-wide questions: about two pieces of evidence per project
TIME_BUDGET = 1.5       # seconds; a run past it stops where it is

KINDS = [
    ("security", re.compile(r"אבטח|פרצ|חולש|סיכון אבטחה|פגיע|security|vulnerab|insecure|exploit|attack|injection|xss|csrf", re.I),
     ["authentication login password hashing token", "secret key api key environment variable config",
      "sql query execute raw input validation", "cors headers csrf cookie", "file upload path validation size limit"]),
    ("flow", re.compile(r"מה קורה (?:אחרי|כש)|מסלול|זרימ|תהליך ה|שלב אחרי שלב|end.to.end|what happens (?:when|after)|flow of|step by step|"
                        r"request (?:path|lifecycle)|from the moment", re.I),
     ["route endpoint handler", "form submit request client", "service logic process", "database model save",
      "response result returned"]),
    ("impact", re.compile(r"אם אשנה|ישפיע|יושפע|ייפגע|יישבר|תלוי ב|מי קורא|who calls|what (?:breaks|depends)|impact of|if i change|"
                          r"depend(?:s|encies) on|callers? of", re.I),
     ["", "import usage", "test"]),
    ("tests", re.compile(r"אילו בדיקות מכסות|מכוסה בבדיקות|כיסוי|לא נבדק|which tests|test coverage|covered by tests|untested", re.I),
     ["test", "pytest test case", "e2e spec"]),
    ("review", re.compile(r"בעי(?:ה|ות) ארכיטקטונ|בעיה משמעותית|חוב טכני|מה הכי בעייתי|architectural (?:problem|issue|flaw)|technical debt|"
                          r"biggest (?:problem|weakness)|code smell|review the (?:code|project)", re.I),
     ["biggest functions complexity", "open todo fixme", "architecture entry points core modules", "error handling exception",
      "tests and ci"]),
]


@dataclass
class Investigation:
    kind: str
    steps: list[str] = field(default_factory=list)
    searched: int = 0
    expanded: int = 0
    stopped: str = ""          # why it stopped early, if it did
    projects: list[str] = field(default_factory=list)

    def summary(self) -> dict:
        return {"kind": self.kind, "steps": self.steps, "searches": self.searched, "graph_hops": self.expanded,
                "projects": self.projects, "stopped": self.stopped}


def classify(question: str) -> str | None:
    for name, rx, _ in KINDS:
        if rx.search(question or ""):
            return name
    return None


USED = re.compile(r"^Used in \(by name[^)]*\): (.+)$", re.M)
TESTED = re.compile(r"^Tested by \(by name\): (.+)$", re.M)
CALLS = re.compile(r"^Calls: (.+)$", re.M)


def _neighbours(ix, chunk: dict) -> list[dict]:
    """Cards one hop away in the code graph: files that use it, tests that name it, functions it calls."""
    out = []
    text = chunk.get("text", "")
    files = []
    for rx in (USED, TESTED):
        m = rx.search(text)
        if m:
            files += [f.strip() for f in m.group(1).split(",")]
    for f in files[:4]:
        card = ix.by_id.get(f"{chunk['repo']}:{f}#file")
        if card:
            out.append(card)
    m = CALLS.search(text)
    if m:
        wanted = {c.strip() for c in m.group(1).split(",")[:4]}
        for c in ix.chunks:
            if c["kind"] == "symbol" and c["repo"] == chunk["repo"] and c["title"].split("›")[-1].strip().split(".")[-1] in wanted:
                out.append(c)
                wanted.discard(c["title"].split("›")[-1].strip().split(".")[-1])
                if not wanted:
                    break
    return out


def run(ix, question: str, base: list, targets: list[str], extra_terms: list[str] | None = None,
        kind: str | None = None, deadline: float | None = None):
    """Gather evidence for a complex question. Returns (hits, Investigation)."""
    from .search import Hit  # local import: search imports nothing from here

    kind = kind or classify(question) or "review"
    inv = Investigation(kind=kind)
    deadline = deadline if deadline is not None else time.perf_counter() + TIME_BUDGET
    projects = targets or ix.project_keys()
    inv.projects = list(projects)
    wide = len(projects) > 3
    cap = MAX_SOURCES_WIDE if wide else MAX_SOURCES
    if wide:  # keep the best first-search hit of each project, make room for evidence per project
        firsts, got = [], set()
        for h in base:
            if h.chunk["repo"] not in got:
                got.add(h.chunk["repo"])
                firsts.append(h)
        base = firsts
    else:
        base = list(base)[:10]
    seen = {h.chunk["id"] for h in base}
    hits = list(base)
    subs = next(s for name, _, s in KINDS if name == kind)
    inv.steps.append(f"{len(base)} sources from the first search")

    subs = subs[:4 if wide else MAX_SUBQUERIES]
    for i, sub in enumerate(subs):
        if time.perf_counter() > deadline or len(hits) >= cap:
            inv.stopped = "time" if time.perf_counter() > deadline else "source limit"
            break
        # security and review checks look for the same things in every project, whatever the wording;
        # flow, impact and tests questions are about something specific the question names
        q = sub if kind in ("security", "review") else f"{question} {sub}".strip()
        pool = []
        for repo in projects:  # every project in scope gets its own look
            for h in ix.search(q, k=1 if wide else PER_SUBQUERY, repo=repo, extra_terms=extra_terms):
                if h.chunk["id"] not in seen:
                    pool.append(h)
        room = cap - len(hits)
        if wide:
            # Share the room between the checks that are left and keep the strongest matches. Without this,
            # an account with many projects spends every source on the first check and never reaches the rest.
            room = -(-room // (len(subs) - i))
            pool.sort(key=lambda h: -h.score)
        found = 0
        for h in pool:
            if found >= room:
                break
            if h.chunk["id"] not in seen:
                seen.add(h.chunk["id"])
                hits.append(h)
                found += 1
        inv.searched += 1
        inv.steps.append(f"searched '{sub or 'callers and tests'}' in {len(projects)} project(s): {found} new")

    # one hop through the graph from the functions found so far
    added = 0
    for h in list(hits):
        if added >= MAX_EXPAND or len(hits) >= cap or time.perf_counter() > deadline:
            break
        if h.chunk["kind"] != "symbol":
            continue
        for n in _neighbours(ix, h.chunk):
            if n["id"] not in seen and added < MAX_EXPAND:
                seen.add(n["id"])
                hits.append(Hit(n, 0.0, ["(graph)"]))
                added += 1
    inv.expanded = added
    if added:
        inv.steps.append(f"followed the code graph: {added} related files and functions (by name)")
    return hits[:cap], inv
