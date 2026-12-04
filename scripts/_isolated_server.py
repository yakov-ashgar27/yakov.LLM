"""The real yakov.LLM server, isolated for destructive tests (used by scripts/endurance.py).

* knowledge base and analysis store: copies in a temp folder (KB_PATH), never data/;
* visitor memory: a temp file;
* Gemini: the production provider and code path, pointed at a local fake (FAKE_MODEL_URL) that
  fails on purpose;
* GitHub: sync reads local checkouts (SRC_DIR) and each POST /api/sync marks the next project
  as pushed, so a real re-index + index swap happens under load.
"""
import itertools
import os
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from yakovllm import history, ingest, llm  # noqa: E402

llm.PROVIDERS["gemini"]["base"] = os.environ["FAKE_MODEL_URL"]
src = Path(os.environ["SRC_DIR"])
checkouts = {p.name.lower(): p for p in src.iterdir() if p.is_dir()}
pushes = itertools.count()
names = sorted(checkouts)
state = {"bumped": None}


def listing(user):
    # every call (one per sync) bumps one project's push time, round robin: real re-index work
    n = next(pushes)
    bump = names[n % len(names)] if n else None
    state["bumped"] = bump
    return [{"full_name": f"{user}/{p.name}", "pushed_at": f"2026-12-0{1 + (n % 8)}T00:00:{n % 60:02d}Z" if k == bump else "keep",
             "description": "", "homepage": "", "stars": 0} for k, p in checkouts.items()]


_orig_check = None
ingest.list_user_repos_meta = listing
ingest.clone = lambda full: checkouts[full.split("/")[1].lower()]
history.fetch = lambda *a, **k: None

# "keep" means: same as what the KB already has (no re-index for that project)
from yakovllm import sync  # noqa: E402

_check = sync.GitHubSync.check


def check(self, force=False):
    kb = self._load()
    have = {r["key"]: r.get("pushed_at") for r in kb.get("repos", [])}
    real = ingest.list_user_repos_meta

    def patched(user):
        rows = real(user)
        for r in rows:
            if r["pushed_at"] == "keep":
                r["pushed_at"] = have.get(r["full_name"].split("/")[1].lower(), "")
        return rows
    ingest.list_user_repos_meta = patched
    try:
        return _check(self, force)
    finally:
        ingest.list_user_repos_meta = real


sync.GitHubSync.check = check

from yakovllm import server  # noqa: E402

# evidence integrity under load: "GitHub" = EVIDENCE_SRC checkouts (e.g. with injected edits), so every
# root-cause answer verifies its evidence against a newer commit (git show), like a stale index in production
ev_src = os.environ.get("EVIDENCE_SRC")
if ev_src and getattr(server.STATE, "freshness", None) is not None:
    import subprocess
    evd = {p.name.lower(): p for p in Path(ev_src).iterdir() if p.is_dir()}

    def _head(d):
        try:
            return subprocess.run(["git", "-C", str(d), "rev-parse", "HEAD"], capture_output=True, text=True, check=True).stdout.strip()
        except (subprocess.SubprocessError, OSError):
            return None
    server.STATE.freshness.note_heads({k: _head(d) for k, d in evd.items()})

    def _fetch(owner, name, ref, path):
        d = evd.get(name.lower())
        if d is None:
            raise OSError("no checkout")
        r = subprocess.run(["git", "-C", str(d), "show", f"HEAD:{path}"], capture_output=True, text=True)
        return r.stdout if r.returncode == 0 else None
    server.STATE.freshness.fetch = _fetch

server.main()
