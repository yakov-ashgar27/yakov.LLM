"""Recent commit history of each project, from the GitHub API.

Answers "what changed this week?", "which files changed?", "what was added?". The history is kept
apart from the code: its chunks live at the path "(history)" and say plainly that they describe past
changes, so an answer never presents old code or an old state as the current one.

Needs GITHUB_TOKEN (11 repos x ~9 calls each would exceed the 60 calls an hour GitHub allows
without one). Without a token, or when GitHub fails, fetch() returns None and the caller keeps the
history it already had.
"""
from __future__ import annotations

import os

from . import ingest

PATH = "(history)"
COMMITS = 15          # listed per repo
DETAILED = 8          # of which we fetch the changed files
PER_CHUNK = 4


def enabled() -> bool:
    return bool(os.environ.get("GITHUB_TOKEN")) and os.environ.get("HISTORY", "1") != "0"


def _line(c: dict, files: list[dict] | None) -> str:
    sha = c.get("sha", "")[:7]
    commit = c.get("commit") or {}
    date = ((commit.get("author") or {}).get("date") or "")[:10]
    who = (commit.get("author") or {}).get("name") or ""
    msg = (commit.get("message") or "").strip().split("\n")[0][:160]
    line = f"{date} · {sha} · {who} · {msg}"
    if files:
        parts = [f'{f.get("filename")} ({f.get("status")}, +{f.get("additions", 0)}/-{f.get("deletions", 0)})'
                 for f in files[:12]]
        more = f" and {len(files) - 12} more" if len(files) > 12 else ""
        line += f"\n    files: {', '.join(parts)}{more}"
    return line


def fetch(full_name: str, key: str, title: str, api=None) -> list[dict] | None:
    """History chunks for one repo, newest first; None when it can't be fetched."""
    api = api or ingest.github_api
    if not enabled() and api is ingest.github_api:
        return None
    try:
        commits = api(f"https://api.github.com/repos/{full_name}/commits?per_page={COMMITS}")
        if not isinstance(commits, list):
            return None
        lines = []
        for i, c in enumerate(commits):
            files = None
            if i < DETAILED:
                try:
                    files = (api(f"https://api.github.com/repos/{full_name}/commits/{c['sha']}") or {}).get("files")
                except Exception:  # noqa: BLE001 - one commit's details missing is fine
                    files = None
            lines.append(_line(c, files))
    except Exception:  # noqa: BLE001 - rate limit, network, permissions: keep what we had
        return None
    chunks = []
    for n in range(0, len(lines), PER_CHUNK):
        part = lines[n:n + PER_CHUNK]
        head = (f"{title} — commit history, newest first (PAST changes: the code excerpts show the current version). "
                f"היסטוריית שינויים בפרויקט {title}, מהחדש לישן.")
        chunks.append({"id": f"{key}:{PATH}:{n // PER_CHUNK + 1}", "repo": key, "path": PATH,
                       "start": n // PER_CHUNK + 1, "end": n // PER_CHUNK + 1,
                       "title": f"{title} › commit history {n // PER_CHUNK + 1}", "kind": "history",
                       "text": head + "\n" + "\n".join(part)})
    return chunks
