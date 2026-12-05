"""Technical claims about the project's own code that the code doesn't support.

Not every technical sentence is checked - only statements of fact about something the index
knows precisely, where the code can confirm or contradict the claim:

  env_build_time   "X is set / baked in at build time"   - X is read only at runtime, or only by the dev server
  env_runtime      "X is read at runtime"                 - X is a build-time variable
  env_required     "X is required / must be set"          - every read of X has a default and nothing checks it
  env_optional     "X is optional / has a default"        - X is read without a default
  env_default      "the default of X is V"                - the code's default for X is something else
  raises           "`f` raises / throws E"                - f has failure points, none of them E
  auth             "/api/x requires auth / admin"         - the handler has no authentication check
  port             "listens / runs on port N"             - the configuration sets other ports, never N

A claim the code contradicts is marked in the answer; a claim it can't check is left alone (general
knowledge about a library, for instance, is out of scope and says so in the report).
"""
from __future__ import annotations

import re

ENV = r"`?([A-Z][A-Z0-9]*(?:_[A-Z0-9]+)+)`?"
BUILD = re.compile(r"build[- ]?time|at build|during (?:the )?build|when (?:you |it is )?buil[dt]|baked|compiled into|"
                   r"בזמן (?:ה-?)?build|בזמן הבנייה|בזמן הבנייה|בעת הבנייה|נאפה|נצרב|בבנייה", re.I)
RUNTIME = re.compile(r"at runtime|run[- ]?time|when the server (?:starts|runs)|בזמן ריצה|בזמן הריצה|כשהשרת עולה", re.I)
REQUIRED = re.compile(r"\b(?:is |are )?(?:required|mandatory|must be (?:set|defined|provided))\b|without it[^.]{0,40}(?:fail|crash|won'?t start)|"
                      r"(?:הוא |היא )?חובה|חייב(?:ת|ים)? להיות מוגדר|בלעדיו[^.]{0,30}(?:לא יעלה|ייכשל|קורס)", re.I)
OPTIONAL = re.compile(r"\boptional\b|has a (?:sensible |safe )?default|falls back to|אופציונלי|יש (?:לו|לה) ברירת מחדל|נופל(?:ת)? חזרה ל", re.I)
DEFAULT_V = re.compile(r"(?:default(?:s)?(?: value)?(?: of [`\w]+)? (?:is|=|to)|ברירת (?:ה)?מחדל(?: של \S+)? (?:היא|הוא))\s+[`\"']?([\w./:-]{1,60})", re.I)
RAISES = re.compile(r"`([A-Za-z_][\w.]*)`(?:\(\))?\s+(?:raises|throws|will raise|זורק(?:ת)?|מעלה)\s+(?:an? )?`?([A-Z][A-Za-z]+(?:Error|Exception)|HTTPException|\d{3})`?")
AUTH = re.compile(r"(`?(?:GET|POST|PUT|PATCH|DELETE)?\s*/api/[\w/{}:-]+`?)[^.]{0,60}?(?:requires?|needs|is protected by|only (?:for|with)|דורש(?:ת)?|מוגן|מחייב(?:ת)?)\s+"
                  r"(?:an? |ה)?(?:admin|auth\w*|token|login|authentication|הרשא\w*|אימות|טוקן|התחברות|מנהל)", re.I)
AUTH_CODE = re.compile(r"Depends\([^)]*(?:auth|admin|user|token|login|require|verify)|ADMIN_TOKEN|Authorization|login_required|"
                       r"@requires|current_user|verify_token|require_\w+|is_admin|check_admin|bearer|x-admin|api[_-]?key", re.I)
PORT = re.compile(r"(?:listens|runs|served|exposed|מאזין|רץ|עולה)\s+(?:on |at |ב-?|על )?(?:port |פורט |פורט\s)?(\d{2,5})\b", re.I)


def _vars(intel, repos):
    out = {}
    for r in repos:
        for name, v in (((getattr(intel, "env", {}) or {}).get(r) or {}).get("vars") or {}).items():
            out.setdefault(name, []).append((r, v))
    return out


def _proxies(intel, repos):
    return [p for r in repos for p in (((getattr(intel, "env", {}) or {}).get(r) or {}).get("proxies") or [])]


def _dev_only(name, entries, intel, repos, ix):
    """Read only in vite.config, inside the dev-server proxy (not `define`, not the app)."""
    reads = [x for _, v in entries for x in v["reads"]]
    if not reads or not all(re.search(r"(^|/)vite\.config\.[jt]s$", x["path"]) for x in reads):
        return None
    for r in repos:
        text = "\n".join(c["text"] for c in ix.chunks if c["repo"] == r and re.search(r"(^|/)vite\.config\.[jt]s$", c["path"]))
        if "proxy" in text and not re.search(r"define\s*:\s*\{[^}]*" + re.escape(name), text):
            return reads[0]
    return None


def check(sentence: str, intel, repos: list[str], ix) -> list[dict]:
    """Contradictions between one sentence and the code. Empty when the sentence is supported or can't be checked."""
    if intel is None or not repos:
        return []
    found = []
    V = _vars(intel, repos)
    names = [n for n in re.findall(ENV, sentence) if n in V]
    for name in dict.fromkeys(names):
        entries = V[name]
        reads = [x for _, v in entries for x in v["reads"]]
        defined = [d for _, v in entries for d in v["defined"]]
        if BUILD.search(sentence) and not re.search(r"\bnot\b|לא\s", sentence[:BUILD.search(sentence).start()][-25:]):
            dev = _dev_only(name, entries, intel, repos, ix)
            if dev:
                found.append({"type": "env_build_time", "name": name,
                              "reason": f"{name} is only used by the dev server's proxy ({dev['path']}:{dev['line']}); the built app never reads it",
                              "he": f"{name} משמש רק את ה-proxy של שרת הפיתוח ({dev['path']}:{dev['line']}); האפליקציה הבנויה לא קוראת אותו"})
            elif reads and not any(x["build_time"] for x in reads) and not any(d["where"] == "dockerfile_arg" for d in defined):
                found.append({"type": "env_build_time", "name": name,
                              "reason": f"{name} is read at runtime ({reads[0]['path']}:{reads[0]['line']}), not at build time",
                              "he": f"{name} נקרא בזמן ריצה ({reads[0]['path']}:{reads[0]['line']}), לא בזמן build"})
        if RUNTIME.search(sentence) and reads and all(x["build_time"] for x in reads) and not _dev_only(name, entries, intel, repos, ix):
            found.append({"type": "env_runtime", "name": name,
                          "reason": f"{name} is a build-time value ({reads[0]['path']}:{reads[0]['line']}): changing it at runtime does nothing until a rebuild",
                          "he": f"{name} נקבע בזמן build ({reads[0]['path']}:{reads[0]['line']}): שינוי בזמן ריצה לא משפיע עד בנייה מחדש"})
        if REQUIRED.search(sentence) and reads and all(x["default"] for x in reads):
            faults = [p for r in repos for p in (getattr(intel, "faults", {}) or {}).get(r, [])
                      if p["kind"] in ("env_required", "raise") and name in (p.get("cond", "") + p.get("msg", ""))]
            if not faults:
                x = reads[0]
                found.append({"type": "env_required", "name": name,
                              "reason": f"{name} has a default in the code ({x['path']}:{x['line']}" + (f", {x['dflt']}" if x.get("dflt") else "") + ")",
                              "he": f"ל-{name} יש ברירת מחדל בקוד ({x['path']}:{x['line']}" + (f", {x['dflt']}" if x.get("dflt") else "") + ")"})
        if OPTIONAL.search(sentence) and reads and not any(x["default"] for x in reads) and not re.search(r"\bnot\b|\bno\b|אין|לא\s", sentence):
            x = reads[0]
            found.append({"type": "env_optional", "name": name, "reason": f"{name} is read without a default ({x['path']}:{x['line']})",
                          "he": f"{name} נקרא בלי ברירת מחדל ({x['path']}:{x['line']})"})
        m = DEFAULT_V.search(sentence)
        if m:
            val = m.group(1).strip("`\"'.,")
            dflts = [x.get("dflt", "") for x in reads if x.get("dflt")]
            if dflts and val and len(val) >= 2 and not any(val in d or d.strip("\"'") in val for d in dflts):
                found.append({"type": "env_default", "name": name, "reason": f"the code's default for {name} is {dflts[0]}",
                              "he": f"ברירת המחדל של {name} בקוד היא {dflts[0]}"})
    for m in RAISES.finditer(sentence):
        func, exc = m.group(1).split(".")[-1], m.group(2)
        pts = [p for r in repos for p in (getattr(intel, "faults", {}) or {}).get(r, [])
               if (p.get("func") or "").split(".")[-1] == func and p["kind"] in ("raise", "error_response")]
        if pts and not any(exc == str(p.get("code")) or exc in (p.get("exc") or "") for p in pts):
            got = ", ".join(sorted({p.get("exc") or str(p.get("code")) for p in pts}))[:80]
            found.append({"type": "raises", "name": func, "reason": f"{func} raises {got}, not {exc}", "he": f"{func} זורק {got}, לא {exc}"})
    for m in AUTH.finditer(sentence):
        path = re.sub(r"`|^(?:GET|POST|PUT|PATCH|DELETE)\s*", "", m.group(1), flags=re.I).strip()
        rx = re.compile(r"[\"']" + re.escape(path.rstrip("/")) + r"/?[\"']")
        handlers, windows = [], []
        for c in ix.chunks:
            if c["repo"] in repos and c.get("kind") == "code" and rx.search(c["text"]):
                rows = c["text"].split("\n")
                k = next(i for i, row in enumerate(rows) if rx.search(row))
                win = [rows[k]]
                for row in rows[k + 1:k + 25]:   # the handler: up to the next route / decorator
                    if re.match(r"\s*@|\s*(?:app|router)\.(?:get|post|put|patch|delete)\(", row):
                        break
                    win.append(row)
                handlers.append(c)
                windows.append("\n".join(win))
        if handlers and not any(AUTH_CODE.search(w) for w in windows):
            found.append({"type": "auth", "name": path,
                          "reason": f"no authentication check in the code that handles {path} ({handlers[0]['path']})",
                          "he": f"אין בדיקת הרשאה בקוד שמטפל ב-{path} ({handlers[0]['path']})"})
    for m in PORT.finditer(sentence):
        port = m.group(1)
        conf = [c for c in ix.chunks if c["repo"] in repos and re.search(r"(^|/)(Dockerfile|docker-compose[^/]*|render\.ya?ml|fly\.toml|Procfile)$|"
                                                                          r"(^|/)(main|server|app|config|settings)\.(py|ts|js)$|vite\.config", c["path"])]
        ports = {p for c in conf for p in re.findall(r"(?:PORT\D{0,12}|port\D{0,6}|EXPOSE\s+|--port[ =]|:)(\d{4,5})\b", c["text"])}
        if ports and port not in ports and len(port) >= 4:
            found.append({"type": "port", "name": port, "reason": f"the configuration uses port(s) {', '.join(sorted(ports)[:4])}, not {port}",
                          "he": f"התצורה משתמשת בפורט {', '.join(sorted(ports)[:4])}, לא {port}"})
    return found
