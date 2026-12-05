"""Evidence integrity: is a piece of evidence still true of the code as it is now?

The index is built from one commit of each project. GitHub moves on; the index catches up at the
next sync (every 30 minutes, or on a webhook). In between, a file:line quoted as proof may point at
code that has moved or no longer exists. This module answers, per project and per piece of evidence:

* which commit the index (and the intelligence store) was built from;
* which commit GitHub has now (``git ls-remote``: no API quota), and when that was checked;
* whether the last sync of that project succeeded;
* whether a quoted line still holds the same code: first inside the index itself (the knowledge base
  and the intelligence store must agree), then, when the project is behind or its state is unknown,
  against the current file on GitHub (one small fetch, cached, bounded).

A commit difference alone never invalidates evidence: most commits don't touch the quoted lines.
The decision is made on the code: same line -> verified; moved -> verified at the new line;
gone -> stale; can't check -> unverified. Only "current" or "verified"/"moved" evidence may prove
a root cause.
"""
from __future__ import annotations

import os
import re
import subprocess
import threading
import time
import urllib.error
import urllib.request
from collections import OrderedDict

MAX_AGE_S = 2 * 3600          # a remote head older than this is "unknown", not "current"
FETCH_TIMEOUT_S = 4
MAX_FILE_BYTES = 400_000
CACHE_FILES = 48

# evidence states, strongest first
CURRENT = "current"          # the project's index is at GitHub's head: the line is the current code
VERIFIED = "verified"        # index is behind / unknown, but the current file has the same line
MOVED = "moved"              # same code, other line number in the current file (line corrected)
CHANGED = "changed"          # the quoted code is no longer in the current file
DELETED = "deleted"          # the file no longer exists at GitHub's head
UNVERIFIED = "unverified"    # couldn't compare with the current code (offline, fetch failed)
TRUSTED = (CURRENT, VERIFIED, MOVED)


def _norm(s: str) -> str:
    return re.sub(r"\s+", " ", (s or "").strip())


def line_text(chunk: dict, line: int) -> str | None:
    """The source line `line` of a code chunk (chunks start at chunk['start'])."""
    try:
        rows = chunk["text"].split("\n")
        i = line - int(chunk.get("start") or 1)
        return rows[i] if 0 <= i < len(rows) else None
    except (KeyError, ValueError, TypeError):
        return None


def locate(text: str, anchor: str, near: int) -> int | None:
    """Line number (1-based) of the line equal to `anchor` closest to `near`, or None."""
    a = _norm(anchor)
    if not a:
        return None
    hits = [i + 1 for i, row in enumerate(text.split("\n")) if _norm(row) == a]
    return min(hits, key=lambda n: abs(n - near)) if hits else None


def github_raw(owner: str, name: str, ref: str, path: str) -> str | None:
    """The file at `ref`, or None when it doesn't exist (404). Raises on network trouble."""
    url = f"https://raw.githubusercontent.com/{owner}/{name}/{ref}/{path}"
    req = urllib.request.Request(url, headers={"User-Agent": "yakov.LLM"})
    try:
        with urllib.request.urlopen(req, timeout=FETCH_TIMEOUT_S) as r:
            data = r.read(MAX_FILE_BYTES + 1)
    except urllib.error.HTTPError as e:
        if e.code == 404:
            return None
        raise
    if len(data) > MAX_FILE_BYTES:
        raise ValueError("file too large to verify")
    return data.decode("utf-8", errors="replace")


def ls_remote(owner: str, name: str, branch: str) -> str | None:
    """GitHub's current head of `branch` (full sha), without spending API quota."""
    try:
        out = subprocess.run(["git", "ls-remote", f"https://github.com/{owner}/{name}.git", f"refs/heads/{branch}"],
                             capture_output=True, text=True, timeout=15, check=True).stdout
    except (subprocess.SubprocessError, OSError):
        return None
    sha = out.split()[0] if out.strip() else ""
    return sha if re.fullmatch(r"[0-9a-f]{40}", sha) else None


class Freshness:
    """Per-project commit state + per-evidence verification. Thread-safe, bounded memory."""

    def __init__(self, fetch=github_raw, enabled: bool | None = None):
        self.fetch = fetch
        self.enabled = (os.environ.get("EVIDENCE_VERIFY", "1") != "0") if enabled is None else enabled
        self.remote: dict[str, dict] = {}       # repo -> {"head": sha, "checked": ts}
        self.unreachable: dict[str, float] = {} # repo -> when GitHub last failed to answer for it
        self.failed: dict[str, str] = {}        # repo -> error of its last sync attempt
        self.last_sync: float | None = None
        self._files: OrderedDict = OrderedDict()   # (repo, ref, path) -> text | None
        self._lock = threading.Lock()

    # ---- project level
    def note_heads(self, heads: dict[str, str | None], checked: float | None = None) -> None:
        now = checked or time.time()
        with self._lock:
            for repo, sha in heads.items():
                if sha:
                    self.remote[repo] = {"head": sha, "checked": now}
                    self.unreachable.pop(repo, None)
                else:   # GitHub didn't answer for this project: the last known head is no longer proof it's current
                    self.unreachable[repo] = now

    def note_sync(self, failed: list[str] | None = None, at: float | None = None) -> None:
        """After a sync run: which projects failed to update (their index is older than GitHub)."""
        with self._lock:
            self.last_sync = at or time.time()
            self.failed = {}
            for f in failed or []:
                repo, _, err = str(f).partition(":")
                self.failed[repo.strip()] = err.strip()[:160]

    def project(self, repo: str, meta: dict | None, intel_commit: str | None = None) -> dict:
        """{"indexed_commit", "current_commit", "status", "reason", "checked_at"} for one project."""
        meta = meta or {}
        indexed = meta.get("commit_full") or meta.get("commit") or ""
        r = self.remote.get(repo)
        out = {"indexed_commit": indexed[:12], "current_commit": None, "status": "unknown", "reason": "", "checked_at": None}
        if intel_commit and indexed and not (intel_commit.startswith(indexed) or indexed.startswith(intel_commit)):
            out["reason"] = f"the code graph is from {intel_commit[:7]}, the text index from {indexed[:7]}"
        if repo in self.failed:
            out["reason"] = (out["reason"] + "; " if out["reason"] else "") + "the last sync of this project failed"
        if not r:
            out["reason"] = out["reason"] or "GitHub's current commit hasn't been checked"
            return out
        if self.unreachable.get(repo, 0) > r["checked"]:
            out["current_commit"] = r["head"][:12]
            out["checked_at"] = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(r["checked"]))
            out["reason"] = out["reason"] or "GitHub couldn't be reached at the last check; this is the last confirmed state"
            return out
        out["current_commit"] = r["head"][:12]
        out["checked_at"] = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(r["checked"]))
        if time.time() - r["checked"] > MAX_AGE_S:
            out["reason"] = out["reason"] or "GitHub's current commit was last checked over 2 hours ago"
            return out
        if indexed and r["head"].startswith(indexed):
            out["status"] = "current" if not out["reason"] else "unknown"
        elif indexed:
            out["status"] = "behind"
            out["reason"] = out["reason"] or "GitHub has newer commits than the index"
        return out

    # ---- evidence level
    def _current_file(self, owner: str, name: str, ref: str, repo: str, path: str):
        key = (repo, ref, path)
        with self._lock:
            if key in self._files:
                self._files.move_to_end(key)
                return True, self._files[key]
        try:
            text = self.fetch(owner, name, ref, path)
        except Exception:  # noqa: BLE001 - offline / rate-limited / too large: can't verify
            return False, None
        with self._lock:
            self._files[key] = text
            while len(self._files) > CACHE_FILES:
                self._files.popitem(last=False)
        return True, text

    def verify(self, ix, repo: str, path: str, line: int, expect: str = "", intel_commit: str | None = None) -> dict:
        """Check one piece of evidence. Returns metadata for the answer and the verdict:
        {repo, path, line, indexed_line, indexed_commit, current_commit, project_status, status, note}."""
        meta = next((r for r in ix.kb.get("repos", []) if r["key"] == repo), {})
        proj = self.project(repo, meta, intel_commit)
        ev = {"repo": repo, "path": path, "line": line, "indexed_line": line, "indexed_commit": proj["indexed_commit"],
              "current_commit": proj["current_commit"], "project_status": proj["status"], "status": UNVERIFIED, "note": ""}
        # 1. inside the index: the line the intelligence store points at must hold the quoted code
        hit = ix.chunk_at(repo, path, line)
        anchor = line_text(hit.chunk, line) if hit else None
        if expect and (anchor is None or expect not in anchor):
            moved_to = None
            for i in ix.chunks_of(repo, path):
                c = ix.chunks[i]
                if c.get("kind") not in ("code", "config", "page"):
                    continue
                rows = c["text"].split("\n")
                for k, row in enumerate(rows):
                    if expect in row:
                        cand = int(c.get("start") or 1) + k
                        if moved_to is None or abs(cand - line) < abs(moved_to - line):
                            moved_to = cand
            if moved_to is None:
                ev["status"], ev["note"] = CHANGED, "the indexed text of this file no longer contains the quoted code"
                return ev
            ev["note"] = f"the code graph pointed at line {line}; the indexed file has it at line {moved_to}"
            line = ev["line"] = ev["indexed_line"] = moved_to
            hit = ix.chunk_at(repo, path, line)
            anchor = line_text(hit.chunk, line) if hit else None
        if proj["status"] == "current" and not proj["reason"]:
            ev["status"] = CURRENT
            return ev
        # 2. against GitHub's current code (project behind, or its state unknown)
        if not self.enabled or not anchor or not meta.get("owner"):
            ev["note"] = (ev["note"] + "; " if ev["note"] else "") + (proj["reason"] or "can't compare with the current code")
            return ev
        ref = (self.remote.get(repo) or {}).get("head") or meta.get("branch") or "main"
        ok, text = self._current_file(meta["owner"], meta.get("name") or repo, ref, repo, path)
        if not ok:
            ev["note"] = (ev["note"] + "; " if ev["note"] else "") + "couldn't fetch the current file from GitHub"
            return ev
        if text is None:
            ev["status"], ev["note"] = DELETED, "the file no longer exists in the current code"
            return ev
        new = locate(text, anchor, line)
        if new is None:
            ev["status"], ev["note"] = CHANGED, "the quoted line is no longer in the current version of the file"
            if expect:   # the line changed; is the message itself still raised somewhere in the file?
                rows = [i + 1 for i, row in enumerate(text.split("\n")) if expect in row]
                if rows:
                    ev["current_line"] = min(rows, key=lambda n: abs(n - line))
                    ev["note"] = (f"the code around it changed since indexing; the message is still in the current file "
                                  f"at line {ev['current_line']}")
        elif new == line:
            ev["status"] = VERIFIED
        else:
            ev["status"], ev["line"] = MOVED, new
            ev["note"] = f"same code, now at line {new} (index: line {line})"
        return ev
