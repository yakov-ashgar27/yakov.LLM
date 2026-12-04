"""yakov.LLM server for offline benchmarks: a given knowledge base, "GitHub" = local checkouts.

    KB_PATH=/tmp/kb.json SRC_DIR=/tmp/checkouts PORT=8790 python scripts/_eval_server.py

* no model key: answers are offline, the benchmark reads the evidence (`meta` event);
* no GitHub sync (SYNC_INTERVAL_MIN=0);
* evidence integrity (3.2+): GitHub's current commit of each project = the checkout's HEAD, and the
  current version of a file = `git show HEAD:path` in the checkout. With an index built from an older
  commit this is exactly the "index behind GitHub" situation, without touching GitHub.
Works with older versions of the code too (no freshness layer: nothing to wire).
"""
import os
import subprocess
import sys
from pathlib import Path

sys.path.insert(0, os.environ.get("CODE_DIR") or str(Path(__file__).resolve().parent.parent))
os.environ.setdefault("SYNC_INTERVAL_MIN", "0")
os.environ.setdefault("RATE_LIMIT", "100000")
for k in ("GEMINI_API_KEY", "GROQ_API_KEY", "ANTHROPIC_API_KEY"):
    os.environ.pop(k, None)

from yakovllm import server  # noqa: E402

src = Path(os.environ["SRC_DIR"])
dirs = {p.name.lower(): p for p in src.iterdir() if p.is_dir()}


def head(d: Path) -> str | None:
    try:
        return subprocess.run(["git", "-C", str(d), "rev-parse", "HEAD"], capture_output=True, text=True, check=True).stdout.strip()
    except (subprocess.SubprocessError, OSError):
        return None


fresh = getattr(server.STATE, "freshness", None)
if fresh is not None:
    heads = {}
    for r in server.STATE.index.kb["repos"]:
        d = dirs.get(r["key"])
        h = head(d) if d else None
        if h is None and d is not None:   # a plain folder (no git): "current" = what the index says
            h = (r.get("commit_full") or r.get("commit") or "").ljust(40, "0")
        heads[r["key"]] = h
    fresh.note_heads(heads)

    def fetch(owner, name, ref, path):
        d = dirs.get(name.lower())
        if d is None:
            raise OSError("no checkout")
        try:
            return subprocess.run(["git", "-C", str(d), "show", f"HEAD:{path}"], capture_output=True, text=True, check=True).stdout
        except subprocess.CalledProcessError:
            p = d / path
            if (d / ".git").exists():
                return None   # not in HEAD: deleted
            return p.read_text(encoding="utf-8", errors="replace") if p.exists() else None
    fresh.fetch = fetch

server.main()
