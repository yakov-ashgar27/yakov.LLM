"""Code blocks in answers: a block is shown as a quote of the code only if it IS the code.

The model often writes code blocks: some are quotes of the project, some are suggestions, and some
look like quotes but were written from memory (a changed message, an invented log line). This
module checks every block against the indexed code of the projects in play and gives it exactly
one of these statuses, which the answer then shows above the block:

  verified   every line is in one file, in order and consecutive  -> "verified quote: path:a-b"
  partial    every line is in one file, in order, with "..." gaps  -> "verified partial quote"
  corrected  it looks like a quote of a real place, but lines differ -> the model's version is
             DROPPED and the real lines from that place are shown instead, labelled as such
  example    not in the code (a suggestion, a command, pseudo code) -> "example, not from the code"

Formatting differences are ignored: indentation, runs of spaces, spacing around punctuation, ' vs "
quotes, a trailing ; or , and blank lines. Nothing else is: comments are compared like code (a
quote with a changed or invented comment is not the real code).

FenceGate applies this while the answer streams: text outside code blocks passes through at
once; a code block is held until it is complete, checked, and only then sent with its label. So
an unchecked block is never on the screen, not even for a moment.
"""
from __future__ import annotations

import re

ELISION = re.compile(r"^\s*(?:(?:#|//|/\*|<!--)\s*)?(?:\.\.\.|…|\.\.\. ?\w.*\.\.\.)\s*(?:\*/|-->)?\s*$|^\s*(?:#|//)\s*\.\.\..*$")
COMMENT_ONLY = re.compile(r"^\s*(?:#|//|/\*|\*|<!--)")
NON_CODE_LANG = {"bash", "sh", "shell", "console", "zsh", "powershell", "ps1", "cmd", "text", "txt", "mermaid", "diff", "http", "env",
                 "dotenv", "output", "log", "plaintext"}
MAX_CORRECTED_LINES = 30


def norm(line: str) -> str:
    t = line.strip()
    t = t.replace("'", '"').replace("`", '"')
    t = re.sub(r"\s+", " ", t).strip()
    t = re.sub(r"\s*([(){}\[\],:;=+\-*/<>!])\s*", r"\1", t)   # spacing around punctuation
    return t.rstrip(",;")


class Verifier:
    """Checks blocks against the indexed code of the projects in play (built lazily, per answer)."""

    def __init__(self, ix, repos: list[str], fresh=None, intel=None, extra: dict | None = None):
        self.ix, self.repos, self.fresh, self.intel = ix, [r for r in repos if r in ix.repos], fresh, intel
        self.extra = extra or {}   # (repo, path) -> text: files attached to the chat
        self._files: dict[tuple[str, str], dict[int, str]] | None = None
        self._where: dict[str, list[tuple[str, str, int]]] | None = None

    def _build(self) -> None:
        files: dict[tuple[str, str], dict[int, str]] = {}
        for i, c in enumerate(self.ix.chunks):
            if c["repo"] not in self.repos or c.get("kind") not in ("code", "config", "page") or not c.get("start"):
                continue
            rows = files.setdefault((c["repo"], c["path"]), {})
            for k, row in enumerate(c["text"].split("\n")):
                rows.setdefault(int(c["start"]) + k, row)
        for key, text in self.extra.items():
            files[key] = {k + 1: row for k, row in enumerate((text or "").split("\n"))}
        where: dict[str, list[tuple[str, str, int]]] = {}
        for (r, p), rows in files.items():
            for n, row in rows.items():
                t = norm(row)
                if len(t) >= 3:
                    where.setdefault(t, []).append((r, p, n))
        self._files, self._where = files, where

    def check(self, lang: str, body: str) -> dict:
        if self._files is None:
            self._build()
        lines = body.split("\n")
        items = []   # (normalized, is_elision)
        for ln in lines:
            if not ln.strip():
                continue
            if ELISION.match(ln):
                items.append((None, True))
            else:   # comment lines are part of a quote too: a changed or invented comment is not the real code
                items.append((norm(ln), False))
        code = [t for t, e in items if not e and t]
        if not code:
            return {"status": "example", "reason": "no code lines"}
        # every place where one of the first lines occurs is a possible start
        best = None
        for anchor_i, (t, e) in enumerate(items[:6]):
            if e or not t:
                continue
            for r, p, n in self._where.get(t, [])[:40]:
                rows = self._files[(r, p)]
                matched, first, last, gaps, ok_seq = self._align(rows, items[anchor_i:], n)
                before = sum(1 for t0, e0 in items[:anchor_i] if not e0)   # quoted lines before the anchor: unmatched
                # more lines matched, then an exact run, then the tightest span (repeated lines like "</button>"
                # occur in many places: the anchor that makes the quote consecutive is the right one)
                score = (matched, ok_seq and before == 0, -((last or 0) - (first or 0)), -before)
                if best is None or score > best[0]:
                    best = (score, r, p, first, last, ok_seq and before == 0, gaps, before)
        if best is None:
            return {"status": "example", "reason": "not in the code"}
        (matched, *_), r, p, first, last, all_in_seq, gaps, before = best
        total = len(code)
        if matched == total and all_in_seq:
            return {"status": "partial" if gaps else "verified", "repo": r, "path": p, "start": first, "end": last}
        if matched >= max(2, (total + 1) // 2):
            rows = self._files[(r, p)]
            a = max(first - before, min(rows))   # the quoted lines before the first match stand for these
            b = max(last, a + total - 1)
            have = {norm(rows[k]) for k in range(first, last + 1) if k in rows}
            unmatched = [set(re.findall(r"\w+", t)) for t in code if t not in have]
            for k in range(last + 1, last + 8):   # reach the real version of the last quoted lines
                toks = set(re.findall(r"\w+", norm(rows.get(k, ""))))
                if toks and any(len(toks & u) / max(len(u), 1) >= 0.5 for u in unmatched):
                    b = max(b, k)
            b = min(b, a + MAX_CORRECTED_LINES - 1, max(rows))
            while b > a and not rows.get(b, "").strip():
                b -= 1
            real = "\n".join(rows.get(k, "") for k in range(a, b + 1))
            return {"status": "corrected", "repo": r, "path": p, "start": a, "end": b, "real": real,
                    "matched": matched, "lines": total}
        return {"status": "example", "reason": f"{matched} of {total} lines are in the code"}

    @staticmethod
    def _align(rows: dict[int, str], items: list, n: int):
        """Walk the quoted lines from file line n: consecutive lines must follow each other (blank and
        comment lines in the file may sit between them); after a "..." any later line may follow."""
        matched, first, last, gaps, ok, pos, gap = 0, None, None, False, True, n - 1, False
        for t, e in items:
            if e:
                gap = True
                continue
            nxt, k = None, pos + 1
            if gap:
                for k in range(pos + 1, pos + 120):
                    if k in rows and norm(rows[k]) == t:
                        nxt = k
                        break
            else:
                while k in rows and not rows[k].strip() and k - pos <= 6:   # only blank lines may be left out
                    k += 1
                if k in rows and norm(rows[k]) == t:
                    nxt = k
                else:   # not the next line: a nearby one (the quote skipped or changed lines) counts, but isn't exact
                    for k2 in range(pos + 1, pos + 5):
                        if k2 in rows and norm(rows[k2]) == t:
                            nxt, ok = k2, False
                            break
            if nxt is None:
                ok, gap = False, False
                pos += 1   # assume this quoted line stands for (a changed version of) the next file line
                continue
            gaps = gaps or gap
            matched += 1
            first = nxt if first is None else first
            last, pos, gap = nxt, nxt, False
        return matched, first, last, gaps, ok

    def link(self, r: str, p: str, a: int, b: int) -> str:
        if r == "upload":
            return f"`{p}:{a}-{b}`" + " (קובץ מצורף / attached file)"
        meta = self.ix.repos.get(r) or {}
        if not meta.get("owner"):
            return f"`{p}:{a}-{b}`"
        return f"[{p}:{a}–{b}](https://github.com/{meta['owner']}/{meta.get('name') or r}/blob/{meta.get('branch') or 'main'}/{p}#L{a}-L{b})"

    def commit_note(self, r: str, he: bool) -> str:
        if r == "upload":
            return ""
        meta = self.ix.repos.get(r) or {}
        c = (meta.get("commit") or "")[:7]
        status = None
        if self.fresh is not None:
            try:
                status = self.fresh.project(r, meta, getattr(self.intel, "commits", {}).get(r))["status"]
            except Exception:  # noqa: BLE001
                status = None
        if status == "behind":
            return (f" (מהגרסה שאונדקסה, commit {c}; ב-GitHub יש גרסה חדשה יותר)" if he else f" (indexed version, commit {c}; GitHub has newer code)")
        return f" (commit {c})" if c else ""

    def render(self, fence_open: str, body: str, fence_close: str, he: bool) -> tuple[str, dict]:
        lang = fence_open.strip().lstrip("`").strip().lower()
        info = {"status": "example", "reason": "command / non-code"} if lang in NON_CODE_LANG else self.check(lang, body)
        st = info["status"]
        if st in ("verified", "partial"):
            label = (("✓ ציטוט מאומת מהקוד: " if st == "verified" else "✓ ציטוט חלקי מאומת (שורות הושמטו): ") if he else
                     ("✓ Verified quote from the code: " if st == "verified" else "✓ Verified partial quote (lines omitted): "))
            label += self.link(info["repo"], info["path"], info["start"], info["end"]) + self.commit_note(info["repo"], he)
            return f"{label}\n{fence_open}{body}{fence_close}", info
        if st == "corrected":
            label = ("⚠ הקוד שנכתב כאן לא תאם את הקוד האמיתי, ולכן הוא הוסר. זה הקוד כפי שהוא ב-" if he else
                     "⚠ The code written here did not match the real code, so it was removed. This is the code as it is at ")
            label += self.link(info["repo"], info["path"], info["start"], info["end"]) + self.commit_note(info["repo"], he) + ":"
            return f"{label}\n{fence_open}\n{info['real']}\n{fence_close.lstrip()}", info
        label = "ⓘ דוגמה שנכתבה בתשובה, לא ציטוט מהקוד:" if he else "ⓘ Example written for this answer, not a quote from the code:"
        return f"{label}\n{fence_open}{body}{fence_close}", info


ARABIC = re.compile(r"[؀-ۿݐ-ݿ]+")
BADGE_LINE = re.compile(r"^\s*(?:\*\*(?:✅|🟡|⚪)|⚠ (?:Conflicting evidence|ראיות סותרות)|Hypotheses by strength|השערות לפי חוזק)")


class FenceGate:
    """Streams text through, holding each code block until it is complete and checked."""

    def __init__(self, verifier: Verifier | None, he: bool, lead: str = ""):
        self.v, self.he, self.lead = verifier, he, lead
        self.buf = ""          # text not yet released
        self.in_block = False
        self.open_line = ""
        self.block: list[str] = []
        self.started = False   # past the model's first lines (lead dedupe)
        self.blocks: list[dict] = []
        self.removed_lead_lines = 0
        self.removed_foreign = 0

    def _clean(self, s: str) -> str:
        n = len(ARABIC.findall(s))
        if n:
            self.removed_foreign += n
            s = ARABIC.sub("", s)
        return s

    def _dedupe(self, s: str) -> str:
        """Drop the model's repetition of the server's verdict lines at the start of its text."""
        out, dropping = [], True
        for ln in s.split("\n"):
            if dropping and (not ln.strip() or BADGE_LINE.match(ln)):
                if ln.strip():
                    self.removed_lead_lines += 1
                continue
            dropping = False
            out.append(ln)
        return "\n".join(out)

    def feed(self, text: str) -> str:
        self.buf += text
        if not self.started:
            if not self.lead:
                self.started = True
            else:
                # drop the model's copy of the verdict lines, one complete paragraph at a time
                while True:
                    lead_ws = len(self.buf) - len(self.buf.lstrip("\n"))
                    body = self.buf[lead_ws:]
                    cut = body.find("\n\n")
                    para = body if cut < 0 else body[:cut]
                    if cut < 0 and len(body) < 1500:
                        if para.strip() and not any(x.startswith(para.strip()[:len(x)]) or para.strip().startswith(x)
                                                    for x in ("**✅", "**🟡", "**⚪", "⚠ ", "Hypotheses by", "השערות לפי")):
                            self.started = True   # clearly not a verdict line: no need to wait
                        else:
                            return ""
                        break
                    if para.strip() and BADGE_LINE.match(para.strip()):
                        self.removed_lead_lines += 1
                        self.buf = body[cut + 2:] if cut >= 0 else ""
                        continue
                    self.started = True
                    break
        out = []
        while True:
            if not self.in_block:
                m = re.search(r"(?m)^[ \t]*```", self.buf)
                if m is None:
                    # release all but a possible partial fence at the end
                    cut = len(self.buf)
                    tail = self.buf.rfind("\n")
                    if tail >= 0 and re.fullmatch(r"[ \t]*`{0,2}", self.buf[tail + 1:]):
                        cut = tail + 1
                    elif tail < 0 and re.fullmatch(r"[ \t]*`{0,2}", self.buf) and self.buf:
                        cut = 0
                    out.append(self._clean(self.buf[:cut]))
                    self.buf = self.buf[cut:]
                    break
                nl = self.buf.find("\n", m.end())
                if nl < 0:   # the opening line isn't complete yet
                    out.append(self._clean(self.buf[:m.start()]))
                    self.buf = self.buf[m.start():]
                    break
                out.append(self._clean(self.buf[:m.start()]))
                self.open_line = self.buf[m.start():nl]
                self.buf = self.buf[nl + 1:]
                self.in_block, self.block = True, []
            else:
                m = re.search(r"(?m)^[ \t]*```[ \t]*$", self.buf)
                if m is None or (m.end() == len(self.buf) and not self.buf.endswith("\n") and False):
                    break
                body = self.buf[:m.start()]
                close = self.buf[m.start():m.end()]
                self.buf = self.buf[m.end():]
                out.append(self._emit(body, close))
                self.in_block = False
        return "".join(out)

    def _emit(self, body: str, close: str) -> str:
        ind = re.match(r"[ \t]*", self.open_line).group(0)
        body = body if body.endswith("\n") or not body else body + "\n"
        if self.v is None:
            rendered = ("ⓘ דוגמה, לא אומתה מול הקוד:" if self.he else "ⓘ Example, not checked against the code:") + "\n" + self.open_line + "\n" + body + close
            info = {"status": "example", "reason": "no verifier"}
        else:
            rendered, info = self.v.render(self.open_line + "\n", body, close, self.he)
            if ind:
                rendered = "\n".join(ind + ln if i and ln else ln for i, ln in enumerate(rendered.split("\n")))
                rendered = ind + rendered
        self.blocks.append(info)
        return rendered

    def flush(self) -> str:
        if not self.started:
            self.started = True
            self.buf = self._dedupe(self.buf) if self.lead else self.buf
        out = self.feed("")
        if self.in_block:   # the stream ended inside a block: check what there is
            out += self._emit(self.buf, "```")
            self.buf, self.in_block = "", False
        out += self._clean(self.buf)
        self.buf = ""
        return out
