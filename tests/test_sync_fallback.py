"""Controlled tests of syncing when the GitHub API is available, refused (403), or git itself is flaky.

What must hold in every case: nothing is deleted on a guess, a project is never called current
without a fresh confirmation, and the sync status says what actually happened."""
import json
import subprocess
import sys
import urllib.error
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "tests"))

from test_system import _git_repo  # noqa: E402
from yakovllm import freshness, ingest  # noqa: E402
from yakovllm.sync import GitHubSync  # noqa: E402


def head(path):
    return subprocess.run(["git", "-C", str(path), "rev-parse", "HEAD"], capture_output=True, text=True).stdout.strip()


def setup(tmp_path, monkeypatch, names=("alpha", "beta")):
    src = tmp_path / "src"
    for n in names:
        _git_repo(src / n, {f"{n}.py": f"def {n}_v1():\n    return 1\n" * 5})
    listing = [{"full_name": f"u/{n}", "pushed_at": "2026-01-01T00:00:00Z", "description": "", "homepage": "", "stars": 0} for n in names]
    monkeypatch.setattr(ingest, "list_user_repos_meta", lambda user: list(listing))
    monkeypatch.setattr(ingest, "clone", lambda full: src / full.split("/")[1])
    remote = {n: head(src / n) for n in names}                     # what `git ls-remote` would answer
    monkeypatch.setattr(freshness, "ls_remote", lambda o, n, b: remote.get(n))
    fr = freshness.Freshness(fetch=lambda *a: None)
    kb = tmp_path / "kb.json"
    s = GitHubSync("u", kb, freshness=fr)
    assert sorted(s.check()["added"]) == list(names)
    return s, fr, kb, src, listing, remote


def api_403(monkeypatch):
    def refused(user):
        raise urllib.error.HTTPError("https://api.github.com/users/u/repos", 403, "rate limit exceeded", {}, None)
    monkeypatch.setattr(ingest, "list_user_repos_meta", refused)


def repos(kb):
    data = json.loads(kb.read_text())
    return {r["key"]: r for r in data["repos"]}, data


def status(fr, kb, key):
    return fr.project(key, repos(kb)[0][key])["status"]


# 1. API available: normal sync, status clean, projects confirmed current
def test_api_available(tmp_path, monkeypatch):
    s, fr, kb, *_ = setup(tmp_path, monkeypatch)
    r = s.check()
    assert r == {"added": [], "updated": [], "removed": []} and "mode" not in r
    assert s.status["last_error"] is None
    assert status(fr, kb, "alpha") == status(fr, kb, "beta") == "current"


# 2. API returns 403, nothing moved: no work, nothing removed, status says git was used
def test_api_403_nothing_changed(tmp_path, monkeypatch):
    s, fr, kb, *_ = setup(tmp_path, monkeypatch)
    before = kb.read_bytes()
    api_403(monkeypatch)
    r = s.check()
    assert r["mode"] == "git-fallback" and r["updated"] == r["added"] == r["removed"] == [] and "unchecked" not in r
    assert kb.read_bytes() == before                                     # the index wasn't rewritten
    assert "GitHub API unavailable" in s.status["last_error"] and "checked with git" in s.status["last_error"]
    assert status(fr, kb, "alpha") == "current"                          # confirmed by git just now


# 3. API returns 403 and one project changed: only that one is re-indexed
def test_api_403_existing_project_changed(tmp_path, monkeypatch):
    s, fr, kb, src, _, remote = setup(tmp_path, monkeypatch)
    api_403(monkeypatch)
    _git_repo(src / "alpha", {"alpha.py": "def alpha_v2():\n    return 2\n" * 5})
    remote["alpha"] = head(src / "alpha")
    assert status(fr, kb, "alpha") == "current"                          # before the sync: the old confirmation
    fr.note_heads({"alpha": remote["alpha"]})
    assert status(fr, kb, "alpha") == "behind"                           # GitHub moved: not shown as current
    r = s.check()
    assert r["updated"] == ["alpha"] and r["removed"] == [] and r["mode"] == "git-fallback"
    rs, data = repos(kb)
    assert rs["alpha"]["commit_full"] == remote["alpha"]
    assert any("alpha_v2" in c["text"] for c in data["chunks"]) and not any("alpha_v1" in c["text"] for c in data["chunks"])
    assert any("beta_v1" in c["text"] for c in data["chunks"])           # the untouched project is intact
    assert status(fr, kb, "alpha") == status(fr, kb, "beta") == "current"


# 4. A new project and a deleted project while the API is blocked: neither is guessed
def test_api_403_new_and_deleted_projects_are_not_guessed(tmp_path, monkeypatch):
    s, fr, kb, src, listing, remote = setup(tmp_path, monkeypatch)
    api_403(monkeypatch)
    _git_repo(src / "gamma", {"gamma.py": "def gamma():\n    return 3\n" * 5})   # created on GitHub
    remote["gamma"] = head(src / "gamma")
    del remote["beta"]                                                    # deleted on GitHub: ls-remote finds nothing
    r = s.check()
    assert r["added"] == [] and r["removed"] == []                        # no unjustified deletion, nothing invented
    assert r["unchecked"] == ["beta"]
    assert set(repos(kb)[0]) == {"alpha", "beta"}
    assert "couldn't reach 1 of 2 (beta)" in s.status["last_error"] and "new or deleted projects" in s.status["last_error"]
    assert status(fr, kb, "beta") == "unknown"                            # kept, but not called current
    assert "couldn't be reached" in fr.project("beta", repos(kb)[0]["beta"])["reason"]

    # the API answers again: now the deletion and the addition are real
    listing[:] = [m for m in listing if m["full_name"] != "u/beta"] + [
        {"full_name": "u/gamma", "pushed_at": "2026-02-01T00:00:00Z", "description": "", "homepage": "", "stars": 0}]
    monkeypatch.setattr(ingest, "list_user_repos_meta", lambda user: list(listing))
    r = s.check()
    assert r["added"] == ["gamma"] and r["removed"] == ["beta"] and "mode" not in r
    assert s.status["last_error"] is None


# 5. A transient `git ls-remote` failure (API blocked too): nothing removed, nothing re-indexed, not current
def test_transient_ls_remote_failure(tmp_path, monkeypatch):
    s, fr, kb, src, _, remote = setup(tmp_path, monkeypatch)
    before = kb.read_bytes()
    api_403(monkeypatch)
    monkeypatch.setattr(freshness, "ls_remote", lambda o, n, b: None)    # network blip
    r = s.check()
    assert r["updated"] == r["added"] == r["removed"] == [] and r["unchecked"] == ["alpha", "beta"]
    assert kb.read_bytes() == before
    assert "couldn't reach 2 of 2" in s.status["last_error"]
    assert status(fr, kb, "alpha") == status(fr, kb, "beta") == "unknown"   # the earlier "current" no longer counts

    monkeypatch.setattr(freshness, "ls_remote", lambda o, n, b: remote.get(n))   # git is back
    r = s.check()
    assert "unchecked" not in r and status(fr, kb, "alpha") == "current"


# 6. ls-remote fails while the API works: the projects are kept, freshness isn't claimed
def test_ls_remote_failure_with_api_available(tmp_path, monkeypatch):
    s, fr, kb, *_ = setup(tmp_path, monkeypatch)
    monkeypatch.setattr(freshness, "ls_remote", lambda o, n, b: None)
    r = s.check()
    assert r == {"added": [], "updated": [], "removed": []}
    assert status(fr, kb, "alpha") == "unknown"
