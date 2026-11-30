"""Small conversation rules that a weak model gets wrong on its own.

* reply_language: answer in the language of the user's latest message ("Yes" -> English,
  "כן" -> Hebrew); a message with no letters ("2") keeps the language of the one before.
* resolve_choice: when the previous answer offered numbered options and the user replies with
  just a number ("2", "option 2", "אפשרות 2", "the second one"), that reply means the option's text.
web/app.js has the same rules for the in-browser mode.
"""
from __future__ import annotations

import re

HEBREW = re.compile(r"[א-ת]")
LATIN = re.compile(r"[A-Za-z]")
ORDINALS = {
    "first": 1, "second": 2, "third": 3, "fourth": 4, "fifth": 5, "last": -1,
    "ראשון": 1, "הראשון": 1, "ראשונה": 1, "הראשונה": 1, "שני": 2, "השני": 2, "שנייה": 2, "השנייה": 2, "שניה": 2,
    "השניה": 2, "שלישי": 3, "השלישי": 3, "שלישית": 3, "השלישית": 3, "רביעי": 4, "הרביעי": 4, "רביעית": 4,
    "הרביעית": 4, "אחרון": -1, "האחרון": -1, "האחרונה": -1,
    "אחת": 1, "אחד": 1, "שתיים": 2, "שתים": 2, "שלוש": 3, "ארבע": 4, "one": 1, "two": 2, "three": 3, "four": 4,
}
PICK = re.compile(
    r"^\s*(?:the\s+)?(?:(?:option|choice|number|no\.?|#|אפשרות|מספר|סעיף|את|ה|בחרתי(?: ב)?|i choose|i pick|let'?s go with|go with)\s*)?"
    r"([0-9]{1,2}|[א-תa-z']+)(?:\s*(?:one|please|בבקשה|תודה|אחד|אחת))?\s*[.!)]?\s*$", re.I)
LIST_ITEM = re.compile(r"^\s*(?:[-*]\s*)?(\d{1,2})[.)]\s+(.+)$")


def reply_language(messages: list[dict]) -> str:
    for m in reversed(messages):
        if m.get("role") != "user":
            continue
        text = str(m.get("content", ""))
        he, en = len(HEBREW.findall(text)), len(LATIN.findall(text))
        if he >= 2:  # Hebrew writers mix in English terms ("ה-API של guardstream"); English writers don't mix in Hebrew
            return "Hebrew"
        if en:
            return "English"
    return "Hebrew"


def numbered_options(text: str) -> list[str]:
    """The last numbered list in a message: ["Joint angles in real time — how ...", ...]."""
    groups: list[list[tuple[int, str]]] = []
    current: list[tuple[int, str]] = []
    for line in str(text).split("\n"):
        m = LIST_ITEM.match(line)
        if m:
            n = int(m.group(1))
            if current and n != current[-1][0] + 1:
                groups.append(current)
                current = []
            current.append((n, m.group(2)))
        elif line.strip() and current and not line.startswith((" ", "\t")):
            groups.append(current)
            current = []
    if current:
        groups.append(current)
    groups = [g for g in groups if len(g) >= 2 and g[0][0] == 1]
    if not groups:
        return []
    return [re.sub(r"\*\*|__|`|\[\d+\]", "", t).strip() for _, t in groups[-1]]


def resolve_choice(messages: list[dict]) -> tuple[int, str] | None:
    """(option number, option text) when the latest user message just picks a numbered option."""
    if len(messages) < 2 or messages[-1].get("role") != "user":
        return None
    prev = next((m for m in reversed(messages[:-1]) if m.get("role") == "assistant" and m.get("content")), None)
    if not prev:
        return None
    m = PICK.match(str(messages[-1].get("content", "")))
    if not m:
        return None
    word = m.group(1).lower()
    n = int(word) if word.isdigit() else ORDINALS.get(word)
    if n is None:
        return None
    options = numbered_options(prev["content"])
    if not options:
        return None
    if n == -1:
        n = len(options)
    if not 1 <= n <= len(options):
        return None
    return n, options[n - 1]


# What kind of answer the question wants: each gets a short extra instruction for the model.
INTENTS = [
    ("improve", re.compile(r"לשפר|משפר|תשפר|שיפור|שיפורים|חולשות|חסר|ביקורת|הייתי משנה|באגים|בעיות|improve|weakness|missing|critique|refactor|"
                           r"what would you change|technical debt|bugs?\b", re.I),
     "This asks for a critique. Think like a senior reviewer: name 3-5 concrete improvements, each tied to real files, "
     "functions or facts (biggest functions, open TODOs, missing tests, dependencies), say why it matters and how you'd "
     "do it. Be honest and specific, not generic advice."),
    ("run", re.compile(r"איך מריצים|להריץ|הרצה|התקנה|להתקין|מתקינים|deploy|פריסה|\bhow (?:do i|to) (?:run|install|start|set ?up)|setup|"
                       r"getting started", re.I),
     "This asks how to run it. Give numbered steps with the exact commands in code blocks (from the README, package "
     "scripts, Dockerfile, docker-compose, .env.example), prerequisites first, and what you should see when it works."),
    ("architecture", re.compile(r"ארכיטקטורה|איך .{0,20}בנוי|מבנה המערכת|זרימת|תרשים|דיאגרמה|architecture|how is it (?:built|structured)|"
                                r"diagram|data flow|design", re.I),
     "This asks about architecture. Explain the layers, entry points and core modules and how a request or action flows "
     "through them, then add a small Mermaid diagram in a ```mermaid code block (flowchart LR, at most 12 nodes, short "
     "labels in English, no special characters in node ids)."),
    ("compare", COMPARE_RE := re.compile(r"השוו|השווה|השוואה|לעומת|ההבדל|הבדלים|\bvs\.?\b|\bversus\b|\bcompar|\bdifference", re.I),
     "This asks for a comparison. Start with a Markdown table (rows: purpose, stack, architecture, data, tests, "
     "complexity, what's impressive), then a short verdict on what each shows about the engineer."),
    ("hire", re.compile(r"לגייס|מגייס|גיוס|כישור|חוזק|למה כדאי|\bhire\b|\bhiring\b|\brecruit|\bskills?\b|\bstrengths?\b|why should", re.I),
     "This is a recruiter-style question. Answer about Yakov as an engineer: 4-6 strengths, each backed by a concrete "
     "example from a named project (what he built, a number, a design decision), in plain language a non-engineer can "
     "follow. Confident, specific, never exaggerated."),
    ("explain", re.compile(r"איך .{0,25}עובד|תסביר|הסבר|למה|מדוע|how does|explain|why\b", re.I),
     "This asks how or why something works. Walk through the mechanism step by step, quote the key lines of code, and "
     "explain the design choice behind it and what the alternative would have been."),
]


def intent_hint(question: str) -> str:
    for _, rx, hint in INTENTS:
        if rx.search(question or ""):
            return hint
    return ""


def earlier_questions(history: list[dict], keep: int = 12) -> list[str]:
    """User questions that fall outside the recent window, so a long chat doesn't lose its thread."""
    users = [str(m.get("content", ""))[:160] for m in history[:-keep] if m.get("role") == "user" and m.get("content")]
    return users[-10:]
