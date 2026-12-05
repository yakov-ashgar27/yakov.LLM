"""Trust layer: the root-cause verdict decides the certainty of the answer, not the model.

1. ``lead()``  - the server writes the first lines of a debugging answer from the root-cause engine:
                 a certainty header, the opening sentence, conflicting evidence and the ranked
                 hypotheses. The model continues after it and is told not to change the certainty.
2. ``review()`` - after the model finishes, every sentence is classified (fact from the code /
                 conclusion / hypothesis / suggestion / unknown) and checked:
                   * a cause stated as fact while the verdict is not "proven" (or, under "proven",
                     a runtime cause the code doesn't show) -> marked as a hypothesis in the text;
                   * a claim to have run / reproduced / tested something -> warning (nothing was run);
                   * file:line references outside the code that was quoted -> warning;
                   * code names (env vars, snake_case names) found in no source and no project -> warning.
   The checks read content and evidence (citations, identifiers, the verdict), not wording style:
   a hedged sentence ("probably", "ככל הנראה") is a hypothesis and passes; the same claim without
   the hedge under an unproven verdict is the one that gets marked.
"""
from __future__ import annotations

import re

from . import claims

HE = re.compile(r"[א-ת]")
ARABIC = re.compile(r"[\u0600-\u06FF\u0750-\u077F]+")
CITE = re.compile(r"\[(\d+(?:\s*,\s*\d+)*)\]")
TICK = re.compile(r"`([^`\n]{2,120})`")

CAUSAL = re.compile(
    r"\b(?:the (?:root |main |real |underlying |actual |primary )?(?:cause|reason|culprit|problem|issue) (?:is|was|here is|lies)|"
    r"the (?:main |primary |real )?reason (?:why|that) .{3,120}? (?:is|lies)|(?:is|are|was|were) caused by|this (?:happens|occurs|fails) because|(?:fails?|failing|happens|crash(?:es)?) because|"
    r"(?:fails?|happens|crash(?:es)?) due to|stems from|comes from the fact|definitely|certainly|without a doubt)\b|"
    r"הסיבה (?:המרכזית |העיקרית |האמיתית |הישירה )?(?:לכך |לתקלה |לבעיה |לשגיאה )?(?:היא|הוא|נעוצה)|"
    r"הסיבה (?:המרכזית |העיקרית |האמיתית )?לכך ש.{3,140}? (?:היא|הוא|קשורה|נעוצה|נובעת)|"
    r"(?:נגרמ(?:ת|ים|ות)?|קורה|קורית|נכשל(?:ת|ים)?|קורס(?:ת)?) (?:בגלל|מכיוון|כי|עקב)|הבעיה (?:היא|נובעת|נמצאת)|"
    r"(?:נובע|נובעת|נובעים)(?:\s+(?:בעיקר|בעיקרו|בעיקרה|ישירות|כנראה|רק|דווקא))?\s+מ|מקור (?:הבעיה|התקלה|השגיאה) (?:הוא|היא|נמצא)|"
    r"הגורם (?:המרכזי |העיקרי |הישיר )?(?:לכך |לתקלה |לבעיה |לשגיאה )?(?:הוא|היא)|(?:נגרמ\w*|נכשל\w*|קורס\w*|קורה|קורית)\s+(?:בעיקר|רק|ישירות)\s+(?:בגלל|מ|עקב)|"
    r"זה קורה (?:בגלל|כי|מכיוון)|(?:^|\s)בגלל ש.{3,80}(?:ה)?(?:שרת|קוד|מערכת) (?:נכשל|קורס)|"
    r"\b(?:is|are) (?:mainly |mostly |primarily |simply |directly )?(?:due to|caused by|the result of)|"
    r"\b(?:stems|results|comes) (?:mainly |mostly |primarily |directly )?from|\b(?:mainly|primarily) because|"
    r"\b(?:this|that|it) (?:is|happens|occurs|fails) because|\bboils down to|\bcomes down to|\bthe culprit is|"
    r"\bthe (?:root |main |real |underlying )?(?:cause|reason) (?:of|for) (?:this|the \w+|your \w+)(?: \w+){0,4} (?:is|was)|"
    r"בוודאות|ללא ספק|חד[- ]משמעית(?! (?:ש|ה)?(?:אין|לא))", re.I)
HEDGE = re.compile(
    r"\b(?:might|may|could|possibly|possible|likely|probably|perhaps|hypothes\w*|suspect\w*|candidate|one (?:possible )?(?:cause|reason|explanation)|"
    r"not (?:yet )?(?:proven|confirmed|verified)|unverified|if |whether|assum\w+|seems?|appears?|would|typically|usually|often|commonly|"
    r"either|most common)\b|בדרך כלל|לרוב|לעיתים|לעתים|השכיח|הנפוץ|"
    r"ייתכן|יתכן|אולי|כנראה|ככל הנראה|השערה|השערות|סביר|עשוי|עשויה|עלול|עלולה|יכול להיות|יכולה להיות|אם |לא הוכח|לא אומת|לא מאומת|"
    r"אפשרות|אפשרי|נראה ש|נראה כי|מניח|בהנחה|חשד", re.I)
SUGGEST = re.compile(
    r"^\s*(?:[-*\d.)]+\s*)?(?:\*\*)?(?:check|run|add|try|verify|make sure|ensure|look at|compare|set|print|log|open|restart|consider|use)\b|"
    r"\b(?:you (?:should|can|could)|i (?:recommend|suggest)|to confirm|to rule out|worth checking)\b|"
    r"(?:^|\s)(?:בדוק|בדקו|הרץ|הריצו|הוסף|הוסיפו|נסה|נסו|ודא|ודאו|השווה|השוו|הגדר|הדפס|פתח|כדאי|מומלץ|אפשר ל|יש לבדוק|כדי לאשר|כדי לשלול)", re.I)
UNKNOWN = re.compile(r"\b(?:not known|unknown|can'?t (?:tell|know|see)|cannot (?:tell|know|see)|the sources don'?t|no evidence|not in the (?:sources|code))\b|"
                     r"לא ידוע|אין (?:לי )?מידע|לא ניתן לדעת|המקורות (?:לא|אינם)|אין ראיה|אין ראיות|לא נמצא(?:ה)? במקורות", re.I)
NEGATED = re.compile(r"\b(?:no|not|never|isn'?t|aren'?t|without)\b|(?:^|\s)[ושכ]?(?:אין|לא|ללא|בלי)\s", re.I)
RAN = re.compile(r"\b(?:i (?:ran|executed|tested|reproduced|ran the tests|confirmed by running)|(?:i'?ve|i have) (?:run|tested|reproduced|executed)|"
                 r"the tests? (?:now )?pass(?:es|ed)?|after (?:my|the) fix,? it works|running it shows)\b|"
                 r"הרצתי|שחזרתי את|בדקתי (?:בהרצה|והבדיקות)|הבדיקות עוברות|אחרי התיקון (?:זה )?עובד|ניסיתי והוא", re.I)
LINE_REF = re.compile(r"`?([\w./-]+\.(?:py|tsx?|jsx?|mjs|go|rs|java|kt|cs|sql|ya?ml|toml|json))`?\s*(?::|,?\s*(?:line|lines|שורה|שורות|בשורה|בשורות)\s*)(\d{1,5})(?:\s*[-–]\s*(\d{1,5}))?", re.I)
ENVLIKE = re.compile(r"^[A-Z][A-Z0-9]*(?:_[A-Z0-9]+)+$")
SNAKE = re.compile(r"^[a-z][a-z0-9]*(?:_[a-z0-9]+)+$")


def he_text(lang: str | None, question: str) -> bool:
    if lang:
        return lang.lower().startswith(("he", "hebrew"))
    return bool(HE.search(question or ""))


# ------------------------------------------------------------------ 1. the lead (server-written)
AGAINST_HE = [(r"none of these is on the code path that runs from the entry", "אף אחת מנקודות הכשל האלה לא נמצאת במסלול שמתחיל בנקודת הכניסה"),
              (r"no (\d{3}) is raised in this category", r"לא נזרק \1 בקטגוריה הזו"),
              (r"every required value is set in a deployment file", "כל ערך חובה מוגדר בקובץ פריסה"),
              (r"(\d+) other values have safe defaults", r"ל-\1 ערכים אחרים יש ברירת מחדל בטוחה"),
              (r"no matching failure point found in the indexed code", "לא נמצאה בקוד נקודת כשל מתאימה")]


def _names(cat: str, he: bool) -> str:
    from .rootcause import CAT_EN, CAT_HE
    return (CAT_HE if he else CAT_EN).get(cat, cat.replace("_", " "))


def _conflict_line(c: dict, he: bool) -> str:
    t, d = c.get("type"), c.get("detail", "")
    if t == "close" and c.get("a"):
        d = f"{_names(c['a'], he)} / {_names(c['b'], he)}"
    if t == "against" and he:
        for rx, rep in AGAINST_HE:
            d = re.sub(rx, rep, d)
    if he:
        return {"multi_origin": f"אותה הודעה נזרקת בכמה מקומות ({d})",
                "against": f"יש ראיה נגד ההשערה המובילה: {d}",
                "close": f"שתי השערות נתמכות כמעט באותה מידה ({d})",
                "stale": f"הראיה מהאינדקס לא תואמת את הקוד הנוכחי ({d})",
                "env_default": f"למשתנה הסביבה יש ערך ברירת מחדל בקוד, כך שחסרונו לבדו לא אמור להפיל ({d})"}.get(t, d)
    return {"multi_origin": f"the same message is raised in several places ({d})",
            "against": f"there is evidence against the leading hypothesis: {d}",
            "close": f"two hypotheses are almost equally supported ({d})",
            "stale": f"the indexed evidence doesn't match the current code ({d})",
            "env_default": f"the environment variable has a default in the code, so its absence alone shouldn't break it ({d})"}.get(t, d)


def lead(rc: dict | None, he: bool) -> str:
    """Header + opening sentence (+ conflicts + ranked hypotheses), from the root-cause verdict."""
    if not rc or not rc.get("verdict"):
        return ""
    v = rc["verdict"]
    od, top = rc.get("origin_detail"), rc.get("top_detail")
    evs = rc.get("evidence") or []
    good = [e for e in evs if e.get("status") in ("current", "verified", "moved")]
    bad = [e for e in evs if e not in good]
    ev = (good or [{}])[0] if v == "PROVEN ORIGIN" else (bad or [{}])[0]
    parts = []
    if v == "PROVEN ORIGIN" and od:
        loc = f"`{od['path']}:{od['line']}`"
        places = od.get("places") or []
        if he:
            where = (f"ב-{loc}" if len(places) <= 1 else
                     f"ב-`{od['path']}` ב-{len(places)} מקומות באותה פונקציה (שורות {', '.join(str(p['line']) for p in places)})")
            s = f"**✅ מקור מאומת בקוד** · המקור אומת בקוד: ההודעה נזרקת {where}" + (f", בפונקציה `{od['func']}`" if od.get("func") else "")
            s += (f", כאשר `{od['cond'][:90]}`." if od.get("cond") and len(places) <= 1 else ".")
            s += " מה גורם לתנאי הזה להתקיים בזמן ריצה תלוי בקלט ובנתונים, ולכן זה עדיין לא מוכח."
            if ev.get("status") == "moved":
                s += f" (הקוד זז מאז האינדוקס: בגרסה הנוכחית הוא בשורה {ev['line']}.)"
            elif ev.get("status") == "verified":
                s += " (אומת מול הגרסה הנוכחית ב-GitHub.)"
        else:
            where = (f"at {loc}" if len(places) <= 1 else
                     f"in `{od['path']}` in {len(places)} places in the same function (lines {', '.join(str(p['line']) for p in places)})")
            s = f"**✅ Origin verified in the code** · The message is raised {where}" + (f", in `{od['func']}`" if od.get("func") else "")
            s += (f", when `{od['cond'][:90]}`." if od.get("cond") and len(places) <= 1 else ".")
            s += " What makes that condition true at runtime depends on the inputs and data, so that part is not proven."
            if ev.get("status") == "moved":
                s += f" (The code moved since indexing: it is now at line {ev['line']}.)"
            elif ev.get("status") == "verified":
                s += " (Checked against the current version on GitHub.)"
        parts.append(s)
    elif v == "MOST LIKELY":
        stale = ev and ev.get("status") not in (None, "current", "verified", "moved")
        if stale and ev.get("current_line"):
            parts.append(("**🟡 השערה מובילה — לא הוכחה** · ההודעה עדיין מופיעה בקוד הנוכחי ב-" f"`{ev['path']}:{ev['current_line']}`, "
                          "אבל הקוד סביבה השתנה מאז האינדוקס, ולכן התנאי שמוביל אליה עדיין לא מאומת.")
                         if he else
                         ("**🟡 Leading hypothesis — not proven** · The message is still in the current code at " f"`{ev['path']}:{ev['current_line']}`, "
                          "but the code around it changed since indexing, so the condition that leads to it isn't verified yet."))
        elif stale:
            parts.append(("**🟡 השערה מובילה — לא הוכחה** · ההודעה נמצאה ב-" f"`{ev['path']}:{ev['indexed_line']}` בגרסה שאונדקסה "
                          f"(commit {ev.get('indexed_commit', '')[:7] or '?'}), אך לא ניתן היה לאמת שהיא עדיין שם בקוד הנוכחי, ולכן זו עדיין השערה ולא הוכחה.")
                         if he else
                         ("**🟡 Leading hypothesis — not proven** · The message was found at " f"`{ev['path']}:{ev['indexed_line']}` in the indexed "
                          f"version (commit {ev.get('indexed_commit', '')[:7] or '?'}), but it couldn't be confirmed in the current code, so this is still a hypothesis."))
        else:
            name = (top or {}).get("cat_he" if he else "cat_en") or _names((top or {}).get("cat", "?"), he)
            parts.append(f"**🟡 השערה מובילה — לא הוכחה** · ההשערה המובילה כרגע היא בתחום {name}, אך היא עדיין לא הוכחה." if he else
                         f"**🟡 Leading hypothesis — not proven** · The leading hypothesis right now is {name}, but it is not proven yet.")
    elif rc.get("quote_missing"):
        where = ", ".join(rc.get("scope") or []) or ("הפרויקט" if he else "the project")
        parts.append((f"**⚪ אין מספיק ראיות** · ההודעה המצוטטת לא מופיעה בשום מקום בקוד המאונדקס של {where}, ולכן אי אפשר "
                      "לקבוע מהקוד מה גורם לה. ייתכן שהיא מגיעה מספרייה חיצונית, מהסביבה, מגרסה אחרת, או שהציטוט לא מדויק.")
                     if he else
                     (f"**⚪ Not enough evidence** · The quoted message does not occur anywhere in the indexed code of {where}, so its "
                      "cause can't be read from this code. It may come from a library, the environment, another version, or a misquote."))
    else:
        if ev and ev.get("status") in ("changed", "deleted"):
            parts.append(("**⚪ אין מספיק ראיות** · אין כרגע מספיק ראיות כדי לקבוע מה גורם לתקלה: הגרסה שאונדקסה "
                          f"(commit {ev.get('indexed_commit', '')[:7] or '?'}) זרקה את ההודעה ב-`{ev['path']}:{ev['indexed_line']}`, "
                          "אבל הקטע הזה כבר לא קיים בקוד הנוכחי. צריך לסנכרן את האינדקס לפני שאפשר לקבוע.")
                         if he else
                         ("**⚪ Not enough evidence** · There isn't enough evidence to say what causes this: the indexed version "
                          f"(commit {ev.get('indexed_commit', '')[:7] or '?'}) raised the message at `{ev['path']}:{ev['indexed_line']}`, "
                          "but that code is no longer in the current version. The index needs a sync before this can be decided."))
        elif not any(h.get("has_evidence") for h in rc.get("ranked") or []):
            parts.append("**⚪ אין מספיק ראיות** · אין כרגע מספיק ראיות כדי לקבוע מה גורם לתקלה: לא נמצאה בקוד שאונדקס נקודת כשל שמתאימה לתיאור." if he else
                         "**⚪ Not enough evidence** · There isn't enough evidence to say what causes this: no failure point in the indexed code matches the description.")
        else:
            parts.append("**⚪ אין מספיק ראיות** · אין כרגע מספיק ראיות כדי לקבוע מה גורם לתקלה. יש כמה השערות שנתמכות בקוד, ואף אחת לא בולטת מספיק." if he else
                         "**⚪ Not enough evidence** · There isn't enough evidence to say what causes this. Several hypotheses have support in the code and none stands out.")
    conflicts = rc.get("conflicts") or []
    if conflicts:
        parts.append(("⚠ ראיות סותרות: " if he else "⚠ Conflicting evidence: ") + "; ".join(_conflict_line(c, he) for c in conflicts[:3]) + ".")
    ranked = [h for h in rc.get("ranked") or [] if h.get("has_evidence")]
    if v != "PROVEN ORIGIN" and len(ranked) >= 2 and not rc.get("quote_missing"):
        parts.append(("השערות לפי חוזק הראיות: " if he else "Hypotheses by strength of evidence: ")
                     + ", ".join(f"{i}) {h.get('cat_he' if he else 'cat_en') or _names(h['cat'], he)}" for i, h in enumerate(ranked[:4], 1)) + ".")
    return "\n\n".join(parts) + "\n\n"


def instruction(rc: dict | None, lead_text: str) -> str:
    """What the model is told about the lead it continues."""
    if not lead_text:
        return ""
    v = rc.get("verdict")
    rule = {"PROVEN ORIGIN": "The location is proven; why the condition is true at runtime is NOT. Explain the condition and what "
                             "inputs/data/environment make it true as possibilities to check, not as facts.",
            "MOST LIKELY": "The cause is NOT proven. Present the leading hypothesis and the others as hypotheses, each with its evidence "
                           "and the check that would confirm or rule it out. Never write 'the cause is' / 'הסיבה היא' as a fact.",
            }.get(v, "There is NOT enough evidence for a cause. Don't name one as the cause; list what the code shows, what is "
                     "missing, and the checks. If no failure point matched, don't invent one.")
    return ("\n\n<verdict>\nThe answer ALREADY BEGINS with the text below, written by the server from the root-cause engine "
            "(deterministic, not yours). Continue right after it: don't repeat it, don't restate the verdict, and never "
            "raise or lower its certainty. " + rule + " Keep these apart: facts read in the code (cite file:lines), "
            "conclusions from several sources, hypotheses, suggested checks (you ran nothing: never say a check was done), "
            "and what is unknown." + (" The quoted message is NOT in the code: say so plainly and don't explain it as if it were."
                                       if rc.get("quote_missing") else "")
            + "\n---\n" + lead_text.strip() + "\n</verdict>")


# ------------------------------------------------------------------ 2. review of the finished answer
def sentences(text: str) -> list[tuple[int, int]]:
    """(start, end) spans of sentences / list items, code blocks skipped."""
    spans, pos = [], 0
    for block in re.split(r"(```[\s\S]*?```)", text):
        if not block.startswith("```"):
            for m in re.finditer(r"[^\n]+", block):
                line_start = pos + m.start()
                seg = m.group(0)
                k = 0
                for s in re.finditer(r".+?(?:[.!?](?=\s|$)|$)", seg):
                    if s.group(0).strip():
                        spans.append((line_start + s.start(), line_start + s.end()))
                    k = s.end()
        pos += len(block)
    return spans


def classify(s: str) -> str:
    if UNKNOWN.search(s):
        return "unknown"
    if SUGGEST.search(s):
        return "suggestion"
    if HEDGE.search(s):
        return "hypothesis"
    if len(CITE.findall(s)) >= 2 and re.search(r"\b(?:therefore|so|thus|which means)\b|לכן|ולכן|מכאן|כלומר", s, re.I):
        return "conclusion"
    return "fact"


def _origin_terms(rc: dict) -> set[str]:
    od = rc.get("origin_detail") or {}
    t = set()
    for k in ("path", "func", "cond"):
        v = od.get(k) or ""
        t |= {w.lower() for w in re.findall(r"[A-Za-z_][A-Za-z0-9_]{2,}", v)}
        if k == "path" and v:
            t.add(v.rsplit("/", 1)[-1].lower())
    return t - {"not", "and", "self", "none", "true", "false", "len"}


GH_LINK = re.compile(r"\[([^\]\n]{1,200})\]\((https://github\.com/([\w.-]+)/([\w.-]+)/blob/([\w.-]+)/([^)\s#]+)(?:#L(\d+)(?:-L(\d+))?)?)\)")


def fix_links(text: str, ix) -> tuple[str, int, int]:
    """GitHub links to project files must point at a file that exists, at lines that exist. A broken path
    that can be repaired (a repeated "/blob/main/" segment, a unique file name) is repaired; otherwise the
    link is removed and its text kept. Returns (text, fixed, removed)."""
    if ix is None:
        return text, 0, 0
    names = {(m.get("owner", "").lower(), (m.get("name") or k).lower()): k for k, m in ix.repos.items()}
    paths: dict[str, dict[str, int]] = {}
    fixed = removed = 0

    def files(repo):
        if repo not in paths:
            d = {}
            for c in ix.chunks:
                if c["repo"] == repo and c.get("path") and not c["path"].startswith("("):
                    d[c["path"]] = max(d.get(c["path"], 0), int(c.get("end") or 0))
            paths[repo] = d
        return paths[repo]

    def repl(m):
        nonlocal fixed, removed
        label, url, owner, name, branch, path, l1, l2 = m.groups()
        repo = names.get((owner.lower(), name.lower()))
        if repo is None:
            return m.group(0)   # not one of the indexed projects: leave it
        fs = files(repo)
        p = path.split("/blob/")[-1].split("/", 1)[-1] if "/blob/" in path else path
        if p not in fs:
            same = [f for f in fs if f.rsplit("/", 1)[-1] == p.rsplit("/", 1)[-1]]
            if len(same) == 1:
                p = same[0]
            else:
                removed += 1
                return label
        anchor = ""
        if l1:
            if int(l1) <= fs[p] + 2 and (not l2 or int(l2) <= fs[p] + 2):
                anchor = f"#L{l1}" + (f"-L{l2}" if l2 else "")
        new = f"https://github.com/{owner}/{name}/blob/{branch}/{p}{anchor}"
        if new != url:
            fixed += 1
        return f"[{label}]({new})"
    return GH_LINK.sub(repl, text), fixed, removed


def review(answer: str, rc: dict | None, sources: list[dict], known=None, start: int = 0, in_corpus=None, ix=None, intel=None) -> dict:
    """Classify and check every sentence after `start` (the server's lead is not reviewed).
    Returns {"text": revised answer, "revised": bool, "warnings": [...], "stats": {...}, "flags": [...]}."""
    he = bool(HE.search(answer or ""))
    v = (rc or {}).get("verdict")
    oterms = _origin_terms(rc or {})
    src_text = "\n".join(s.get("text", "") for s in sources)
    by_path: dict[str, list[tuple[int, int]]] = {}
    for s in sources:
        if s.get("path") and s.get("start"):
            by_path.setdefault(s["path"].rsplit("/", 1)[-1].lower(), []).append((int(s["start"]), int(s.get("end") or s["start"])))
    in_play = sorted({s["repo"] for s in sources if s.get("repo") and s["repo"] != "upload"})
    stats = {"sentences": 0, "fact": 0, "conclusion": 0, "hypothesis": 0, "suggestion": 0, "unknown": 0,
             "factual_with_evidence": 0, "unsupported": 0, "overclaimed_cause": 0, "claimed_run": 0, "bad_lines": 0, "unknown_names": 0}
    flags, edits = [], []
    for a, b in sentences(answer):
        if a < start:
            continue
        s = answer[a:b]
        kind = classify(s)
        stats["sentences"] += 1
        stats[kind] += 1
        idents = [t.strip("()") for t in TICK.findall(s)]
        cites = [int(n) for m in CITE.finditer(s) for n in re.split(r"\s*,\s*", m.group(1))]
        # cause stated as fact without the evidence for it
        cm = CAUSAL.search(s)
        # hedged = the claim itself is qualified: after the causal phrase, or just before it ("probably the cause is")
        hedged = bool(cm) and bool(HEDGE.search(s[cm.end():cm.end() + 60]) or HEDGE.search(s[max(0, cm.start() - 30):cm.start()])
                                   or NEGATED.search(s[max(0, cm.start() - 25):cm.start()]))
        if cm and not hedged and kind not in ("suggestion", "unknown") and not s.lstrip().lower().startswith(("if ", "אם ")):
            words = {w.lower() for w in re.findall(r"[A-Za-z_][A-Za-z0-9_./]{2,}", s)}
            restates_code = v == "PROVEN ORIGIN" and len(words & oterms) >= 1
            if v in ("MOST LIKELY", "INSUFFICIENT EVIDENCE") or (v == "PROVEN ORIGIN" and not restates_code):
                stats["overclaimed_cause"] += 1
                flags.append({"type": "overclaimed_cause", "text": s.strip()[:200]})
                lead_ws = len(s) - len(s.lstrip())
                body = s.lstrip()
                m = re.match(r"(?:[-*]\s+|\d+[.)]\s+)", body)   # keep list markers in front
                ins = a + lead_ws + (m.end() if m else 0)
                edits.append((ins, "**(השערה, לא הוכחה)** " if he else "**(Hypothesis, not proven)** "))
        if kind in ("fact", "conclusion") and intel is not None and ix is not None:
            # technical facts about the project that its code contradicts (build vs runtime, defaults, raises, auth, ports)
            for c in claims.check(s, intel, in_play, ix):
                stats["unsupported_claims"] = stats.get("unsupported_claims", 0) + 1
                flags.append({"type": "unsupported_claim", "text": s.strip()[:200], "reason": c["reason"]})
                end = a + len(s.rstrip())
                edits.append((end, f" **(לא תואם לקוד: {c['he']})**" if he else f" **(not what the code says: {c['reason']})**"))
                break
        if RAN.search(s):
            stats["claimed_run"] += 1
            flags.append({"type": "claimed_run", "text": s.strip()[:200]})
        for m in LINE_REF.finditer(s):
            name, l1 = m.group(1).rsplit("/", 1)[-1].lower(), int(m.group(2))
            ranges = by_path.get(name)
            if ranges and not any(x - 3 <= l1 <= y + 3 for x, y in ranges):
                stats["bad_lines"] += 1
                flags.append({"type": "bad_line", "text": f"{m.group(1)}:{l1}"})
        unknown_names = []
        for t in idents:
            core = t.split("(")[0].split(".")[-1]
            if (ENVLIKE.match(core) or SNAKE.match(core)) and core not in src_text and \
                    not (in_corpus is not None and in_corpus(core)) and \
                    not (known is not None and (known.has_symbol(core, in_play) or known.has_symbol(core, list(getattr(known, "symbols", {}))))):
                unknown_names.append(core)
        if unknown_names:
            stats["unknown_names"] += len(unknown_names)
            flags.append({"type": "unknown_name", "text": ", ".join(unknown_names)})
        if kind in ("fact", "conclusion") and (idents or cites):
            cited_ok = any(1 <= n <= len(sources) for n in cites)
            if (cited_ok or any(i.split("(")[0] in src_text for i in idents)) and not unknown_names:
                stats["factual_with_evidence"] += 1
            else:
                stats["unsupported"] += 1
                flags.append({"type": "unsupported", "text": s.strip()[:200]})
    # messages quoted in the prose as what the code says ("the server returns "email taken"") must be in
    # the code: a quote that isn't is marked, like an unverified code block
    unq = 0
    if ix is not None and in_play:
        corpus = None
        for a, b in sentences(answer):
            if a < start:
                continue
            sent = answer[a:b]
            if not re.search(r"message|error|detail|raises?|returns?|throws?|הודע|שגיא|זורק|מחזיר|נזרק", sent, re.I):
                continue
            for m in re.finditer(r"[\"“”]([^\"“”\n]{6,140})[\"“”]", sent):
                qt = m.group(1).strip()
                if len(qt.split()) < 2 or "`" in qt or qt.lower() in (rc or {}).get("_question", "").lower():
                    continue
                if corpus is None:
                    corpus = "\n".join(c["text"].lower() for c in ix.chunks if c["repo"] in in_play) + "\n" + src_text.lower()
                core = re.sub(r"\s+", " ", qt.lower().strip(" .:"))[:60]
                if core and core not in re.sub(r"\s+", " ", corpus):
                    unq += 1
                    flags.append({"type": "quote_not_in_code", "text": qt[:120]})
                    edits.append((a + m.end(), " (לא נמצא בקוד)" if he else " (not in the code)"))
    stats["quotes_not_in_code"] = unq
    text = answer
    for pos, ins in sorted(edits, reverse=True):
        text = text[:pos] + ins + text[pos:]
    text, lfix, lrem = fix_links(text, ix)
    foreign = len(ARABIC.findall(text[start:]))
    if foreign:   # words in an unrelated script (the model sometimes slips into Arabic)
        text = text[:start] + ARABIC.sub("", text[start:])
    stats.update(links_fixed=lfix, links_removed=lrem, foreign_words_removed=foreign)
    if lfix or lrem or foreign:
        edits.append((None, None))
    warnings = []
    if stats["overclaimed_cause"]:
        warnings.append(f"{stats['overclaimed_cause']} משפטים הציגו סיבה כעובדה בלי שהוכחה; סומנו כהשערה." if he else
                        f"{stats['overclaimed_cause']} sentence(s) stated a cause as fact without proof; marked as hypothesis.")
    if stats["claimed_run"]:
        warnings.append("התשובה מתארת הרצה או בדיקה שלא בוצעו בפועל: אף קוד לא הורץ." if he else
                        "The answer describes running or testing something: nothing was actually run.")
    if stats["bad_lines"]:
        warnings.append(("מספרי שורות שלא תואמים את הקוד שצוטט: " if he else "Line numbers outside the quoted code: ")
                        + ", ".join(f["text"] for f in flags if f["type"] == "bad_line")[:200])
    if stats["unknown_names"]:
        warnings.append(("שמות שלא נמצאו במקורות ולא בקוד המאונדקס: " if he else "Names found in no source and no indexed code: ")
                        + ", ".join(dict.fromkeys(f["text"] for f in flags if f["type"] == "unknown_name"))[:200])
    if stats.get("unsupported_claims"):
        warnings.append(f"{stats['unsupported_claims']} טענות טכניות לא תואמות לקוד, וסומנו." if he else
                        f"{stats['unsupported_claims']} technical claim(s) don't match the code; marked.")
    if unq:
        warnings.append(f"{unq} הודעות שצוטטו בטקסט לא נמצאות בקוד, וסומנו." if he else f"{unq} message(s) quoted in the text are not in the code; marked.")
    if lrem:
        warnings.append(f"{lrem} קישורים לקבצים שלא קיימים הוסרו." if he else f"{lrem} link(s) to files that don't exist were removed.")
    return {"text": text, "revised": bool(edits), "warnings": warnings, "stats": stats, "flags": flags[:20]}
