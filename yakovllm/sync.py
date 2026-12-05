"""Keep the knowledge base in step with a GitHub account.

Every SYNC_INTERVAL minutes (and whenever a webhook or the UI asks) we list the
user's public repositories and compare each repo's ``pushed_at`` time with the
one stored in kb.json:

* a new repo        -> cloned and indexed
* a repo with new commits -> pulled and re-indexed (only that repo)
* a deleted / archived repo -> dropped from the index

The new kb.json is written atomically and handed to ``on_update`` so the
running server swaps in the new index without a restart.
"""
from __future__ import annotations

import json
import threading
import time
from pathlib import Path
from typing import Callable

from . import history, ingest, intel

HISTORY_BACKFILL = 4   # projects per sync run that get missing commit history


class GitHubSync:
    def __init__(self, user: str, kb_path: Path, interval_min: float = 30,
                 on_update: Callable[[dict], None] | None = None, current: Callable[[], dict] | None = None,
                 freshness=None):
        self.user = user
        self.kb_path = Path(kb_path)
        self.interval = max(1.0, float(interval_min)) * 60
        self.on_update = on_update
        # the knowledge base the server already holds: re-reading kb.json would build a second
        # full copy in memory (~100 MB at the peak) just to compare push dates
        self.current = current
        self.freshness = freshness   # evidence integrity: GitHub's current commit per project
        self._lock = threading.Lock()
        self._wake = threading.Event()
        self.status: dict = {"user": user, "enabled": True, "interval_min": self.interval / 60,
                             "last_check": None, "last_change": None, "last_error": None,
                             "running": False, "last_result": None}

    # ------------------------------------------------------------------ core
    def _load(self) -> dict:
        if self.current is not None:
            kb = self.current()
            if kb and kb.get("repos") is not None and kb.get("version"):
                return kb
        if self.kb_path.exists():
            return json.loads(self.kb_path.read_text(encoding="utf-8"))
        return {"repos": [], "chunks": []}

    def check(self, force: bool = False) -> dict:
        """One sync pass. Returns {"added": [...], "updated": [...], "removed": [...]}."""
        from .guard import GUARD, trim
        if not GUARD.allow_heavy():   # low on memory: re-indexing waits for a calmer moment
            GUARD.counts["deferred"] += 1
            self.status["last_error"] = f"deferred: memory {GUARD.level}"
            return {"deferred": True}
        if not self._lock.acquire(blocking=False):
            return {"busy": True}
        self.status["running"] = True
        try:
            from .freshness import ls_remote
            api_error = None
            try:
                listed = ingest.list_user_repos_meta(self.user)
            except Exception as e:  # noqa: BLE001 - e.g. 403 rate limit: the REST API is shared per IP without a token
                api_error = f"{type(e).__name__}: {e}"[:200]
                listed = None
            kb = self._load()
            if listed is None:
                # git fallback: the projects already indexed are checked with `git ls-remote` (no API quota);
                # a project whose head moved is re-cloned and re-indexed. New or deleted repositories can't be
                # seen this way: they wait until the API answers again.
                listed = []
                for r in kb.get("repos", []):
                    if not r.get("owner") or not r.get("name"):
                        continue
                    head = ls_remote(r["owner"], r["name"], r.get("branch") or "main")
                    same = bool(head) and (r.get("commit_full") or r.get("commit") or "-") and head.startswith(r.get("commit_full") or r.get("commit"))
                    listed.append({"full_name": f'{r["owner"]}/{r["name"]}', "default_branch": r.get("branch") or "main",
                                   "pushed_at": r.get("pushed_at") if (same or head is None) else f"git:{head}",
                                   "description": r.get("description", ""), "homepage": r.get("homepage", ""), "stars": r.get("stars", 0),
                                   "_head": head})
                if not listed:
                    raise RuntimeError(f"GitHub API unavailable and nothing indexed to check with git ({api_error})")
            if self.freshness is not None:   # GitHub's head per project (git ls-remote: no API quota)
                self.freshness.note_heads({m["full_name"].split("/")[-1].lower(): m["_head"] if "_head" in m else
                                           ls_remote(*m["full_name"].split("/", 1), m.get("default_branch") or "main") for m in listed})
            if kb.get("version") != ingest.KB_VERSION:
                force = True  # the knowledge base format changed: rebuild every repo once
            repos = {r["key"]: r for r in kb["repos"]}
            chunks_by_repo: dict[str, list[dict]] = {}
            for c in kb["chunks"]:
                if c.get("path") != ingest.ACCOUNT_PATH:  # rebuilt by write_kb every time
                    chunks_by_repo.setdefault(c["repo"], []).append(c)

            result = {"added": [], "updated": [], "removed": []}
            # projects the intelligence layer hasn't analysed yet (new layer, or a lost store) are
            # re-indexed once even if GitHub says nothing changed
            intel_data, _ = intel.load(ingest.intel_path(self.kb_path))
            have_intel = set(intel_data.get("repos", {}))
            analysed: dict[str, dict] = {}
            seen = set()
            for m in listed:
                name = m["full_name"].split("/")[-1]
                key = name.lower()
                seen.add(key)
                old = repos.get(key)
                if old and not force and old.get("pushed_at") == m["pushed_at"] and key in have_intel:
                    continue
                # one repo failing (clone error, unreadable commit) must not stop the others:
                # it keeps its previous chunks and the failure is reported
                try:
                    path = ingest.clone(m["full_name"])
                    extra = {k: m[k] for k in ("pushed_at", "description", "homepage", "stars")}
                    meta, cs = ingest.ingest_repo(path, name, extra)
                except Exception as e:  # noqa: BLE001
                    result.setdefault("failed", []).append(f"{key}: {type(e).__name__}: {e}"[:200])
                    continue
                hist = history.fetch(m["full_name"], key, meta.get("title") or name)
                if hist is None:  # no token or GitHub refused: keep the history we had
                    hist = [c for c in chunks_by_repo.get(key, []) if c.get("path") == history.PATH]
                if meta.get("_intel"):
                    analysed[key] = meta.pop("_intel")
                repos[key] = meta
                chunks_by_repo[key] = cs + hist
                result["updated" if old else "added"].append(key)

            # projects that never got their commit history (indexed without a token, or before history
            # existed): fill it in, a few per run so the GitHub API limit is never at risk
            if history.enabled():
                missing = [k for k in repos if k in seen and k not in result["updated"] and k not in result["added"]
                           and not any(c.get("path") == history.PATH for c in chunks_by_repo.get(k, []))]
                for key in missing[:HISTORY_BACKFILL]:
                    full = next((m["full_name"] for m in listed if m["full_name"].split("/")[-1].lower() == key), None)
                    hist = history.fetch(full, key, repos[key].get("title") or key) if full else None
                    if hist:
                        chunks_by_repo[key] = chunks_by_repo.get(key, []) + hist
                        result.setdefault("history_added", []).append(key)

            for key, r in list(repos.items()):
                if api_error:
                    break   # the git fallback can't tell a deleted repository from an unlisted one: delete nothing
                if key not in seen and (r.get("owner", "").lower() == self.user.lower() or not r.get("owner")):
                    del repos[key]
                    chunks_by_repo.pop(key, None)
                    result["removed"].append(key)

            changed = any(v for k, v in result.items() if k not in ("failed",))
            if analysed or result["removed"]:
                try:
                    intel.update(ingest.intel_path(self.kb_path), analysed, result["removed"], keep=set(repos))
                    self.status["intel_updated"] = time.time()
                except Exception as e:  # noqa: BLE001 - the store keeps its previous good version
                    result.setdefault("failed", []).append(f"intel: {type(e).__name__}: {e}"[:200])
            if changed or not self.kb_path.exists():
                ordered = sorted(repos.values(), key=lambda r: r.get("pushed_at") or r.get("committed_at") or "", reverse=True)
                chunks = [c for r in ordered for c in chunks_by_repo.get(r["key"], [])]
                tmp = self.kb_path.with_suffix(".tmp")
                new_kb = ingest.write_kb(ordered, chunks, tmp, owner=self.user)
                # never replace a good KB with a broken or truncated file (cheap check, no second parse)
                if tmp.stat().st_size < 1000 or not tmp.read_bytes()[-2:].endswith(b"}"):
                    raise ValueError("refusing to replace the knowledge base with a broken file")
                if self.kb_path.exists():
                    import shutil
                    shutil.copyfile(self.kb_path, self.kb_path.with_suffix(".bak.json"))
                tmp.replace(self.kb_path)
                self.status["last_change"] = time.time()
                if self.on_update:
                    self.on_update(new_kb)
            unchecked = sorted(m["full_name"].split("/")[-1].lower() for m in listed if "_head" in m and not m["_head"])
            if api_error:
                result["mode"] = "git-fallback"
                if unchecked:   # git didn't answer either: these keep their index, but are not confirmed current
                    result["unchecked"] = unchecked
            err = None
            if api_error:
                err = f"GitHub API unavailable ({api_error}); projects checked with git instead"
                if unchecked:
                    err += f"; git couldn't reach {len(unchecked)} of {len(listed)} ({', '.join(unchecked[:5])}), kept as they were"
                err += "; new or deleted projects will be picked up when the API answers"
            self.status.update(last_check=time.time(), last_result=result, last_error=err)
            if self.freshness is not None:
                self.freshness.note_sync(result.get("failed"))
            ingest.log(f"sync {self.user}: {result}")
            return result
        except Exception as e:  # network down, rate limit, git error: keep serving the old index
            self.status.update(last_check=time.time(), last_error=f"{type(e).__name__}: {e}")
            ingest.log(f"sync failed: {e}")
            return {"error": str(e)}
        finally:
            self.status["running"] = False
            self._lock.release()
            trim()  # cloning and indexing leave a large peak behind: hand it back

    # ------------------------------------------------------------ background
    def trigger(self) -> None:
        """Ask the background loop to sync now (webhook, UI button)."""
        self._wake.set()

    def start(self) -> threading.Thread:
        def loop() -> None:
            while True:
                r = self.check()
                # deferred for memory: try again in 5 minutes rather than a full interval
                self._wake.wait(300 if isinstance(r, dict) and r.get("deferred") else self.interval)
                self._wake.clear()
        t = threading.Thread(target=loop, name="github-sync", daemon=True)
        t.start()
        return t
