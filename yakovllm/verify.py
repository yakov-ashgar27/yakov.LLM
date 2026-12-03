"""Check an answer against the sources it was written from, deterministically.

After the model finishes, look for the mistakes we can prove without another model call:
* a citation [n] that points past the list of sources;
* a file path the answer names (`server/app/main.py`, `ai.py`) that exists in none of the projects
  it talks about;
* a function the answer names as a call (`find_path()`) that no indexed code defines (plain names
  and library calls such as `json.loads()` are left alone: too many false alarms).

These come back as warnings shown under the answer. They don't prove the rest is right, but they catch
the invented file or function, the most common and most misleading mistake.
"""
from __future__ import annotations

import re

CITE = re.compile(r"\[(\d+(?:\s*,\s*\d+)*)\]")
CODE_SPAN = re.compile(r"`([^`\n]{2,120})`")
PATHISH = re.compile(r"^[\w.\-/]+\.(py|pyw|ts|tsx|js|jsx|mjs|java|kt|cs|go|rs|md|json|ya?ml|toml|html|css|scss|sql|sh|ps1|bat|txt|ipynb)$", re.I)
CALLISH = re.compile(r"^([A-Za-z_][\w.]*)\(\)?\)?$")
IDENT = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")
SKIP_IDENTS = {"true", "false", "null", "none", "self", "this", "main", "print", "len", "useState", "useEffect", "fetch",
               "async", "await", "return", "import", "export", "const", "let", "var", "def", "class", "pytest", "npm"}


class KnownNames:
    """Every file path and defined symbol in the knowledge base, per project (built once per index)."""

    def __init__(self, ix, graph=None):
        self.paths: dict[str, set[str]] = {}
        self.basenames: dict[str, set[str]] = {}
        self.symbols: dict[str, set[str]] = {}
        # the knowledge graph also knows files kept out of the answer index (.yakovllm-ignore)
        for n in (graph.nodes if graph is not None else []):
            r = n.get("repo")
            if n.get("p") and n["t"] in ("file", "test_file", "doc"):
                self.paths.setdefault(r, set()).add(n["p"].lower())
                self.basenames.setdefault(r, set()).add(n["p"].rsplit("/", 1)[-1].lower())
            elif n["t"] in ("function", "method", "class", "component", "hook", "test"):
                self.symbols.setdefault(r, set()).update({n["n"].lower(), n["n"].split(".")[-1].lower()})
        for c in ix.chunks:
            r = c["repo"]
            if not c["path"].startswith("("):
                self.paths.setdefault(r, set()).add(c["path"].lower())
                self.basenames.setdefault(r, set()).add(c["path"].rsplit("/", 1)[-1].lower())
            if c["kind"] == "symbol":
                name = c["title"].split("›")[-1].strip()
                self.symbols.setdefault(r, set()).update({name.lower(), name.split(".")[-1].lower()})

    def has_path(self, p: str, repos: list[str]) -> bool:
        p = p.lower().lstrip("./")
        for r in repos:
            if p in self.paths.get(r, ()) or p in self.basenames.get(r, ()) or \
                    any(x.endswith("/" + p) for x in self.paths.get(r, ())):
                return True
        return False

    def has_symbol(self, name: str, repos: list[str]) -> bool:
        n = name.lower()
        return any(n in self.symbols.get(r, ()) or n.split(".")[-1] in self.symbols.get(r, ()) for r in repos)


_cache: dict[int, KnownNames] = {}


def known(ix, graph=None) -> KnownNames:
    k = (id(ix), id(graph))
    if k not in _cache:
        _cache.clear()  # only the live index matters
        _cache[k] = KnownNames(ix, graph)
    return _cache[k]


def check(answer: str, sources: list[dict], ix, graph=None) -> dict:
    """{"warnings": [...], "checked": {...}}; warnings are short, user-facing, in the answer's language."""
    he = bool(re.search(r"[א-ת]", answer or ""))
    names = known(ix, graph)
    in_play = sorted({s["repo"] for s in sources if s.get("repo") and s["repo"] != "upload"}) or list(ix.repos)
    everywhere = list(ix.repos)
    warnings: list[str] = []
    n_src = len(sources)

    bad_cites = sorted({int(n) for m in CITE.finditer(answer or "") for n in re.split(r"\s*,\s*", m.group(1))
                        if int(n) < 1 or int(n) > n_src})
    if bad_cites:
        warnings.append(("הפניות שאינן קיימות ברשימת המקורות: " if he else "Citations with no matching source: ")
                        + ", ".join(f"[{n}]" for n in bad_cites))

    files_checked = syms_checked = 0
    missing_files, missing_syms = [], []
    uploads = {s["path"].rsplit("/", 1)[-1].lower() for s in sources if s.get("repo") == "upload"}
    for m in CODE_SPAN.finditer(answer or ""):
        span = m.group(1).strip()
        if PATHISH.match(span) and "/" in span or (PATHISH.match(span) and "." in span and len(span) > 4):
            files_checked += 1
            if span.lower().rsplit("/", 1)[-1] in uploads:
                continue
            if not names.has_path(span, in_play) and not names.has_path(span, everywhere):
                missing_files.append(span)
            continue
        call = CALLISH.match(span)
        ident = call.group(1) if call else None
        if ident and "." in ident:
            continue  # json.loads(), Math.max(), self.run(): too often a library or a method call to judge
        if ident and IDENT.match(ident.split(".")[-1]) and ident.split(".")[-1] not in SKIP_IDENTS and len(ident) >= 4:
            syms_checked += 1
            if not names.has_symbol(ident, in_play) and not names.has_symbol(ident, everywhere):
                missing_syms.append(ident + "()")
    if missing_files:
        warnings.append(("קבצים שלא מופיעים בקוד הקיים (אם זו הצעה לקובץ חדש, זה תקין): " if he
                         else "Files not in the current code (fine if the answer proposes them as new): ")
                        + ", ".join(dict.fromkeys(missing_files)))
    if missing_syms:
        warnings.append(("פונקציות שלא מופיעות בקוד הקיים (אם זו הצעה חדשה, זה תקין): " if he
                         else "Functions not in the current code (fine if the answer proposes them as new): ")
                        + ", ".join(dict.fromkeys(missing_syms)))
    return {"warnings": warnings[:3], "checked": {"citations": len(CITE.findall(answer or "")), "files": files_checked,
                                                   "functions": syms_checked}}
