"""Evidence integrity: a quoted line is trusted only if it is still the current code."""
import time

from yakovllm import freshness as F
from yakovllm.search import Index

CODE = "def save(x):\n    if not x:\n        raise ValueError(\"nothing to save\")\n    return x\n"
SHA_OLD = "a" * 40
SHA_NEW = "b" * 40


def ix(code=CODE):
    kb = {"repos": [{"key": "demo", "owner": "me", "name": "demo", "branch": "main", "commit": SHA_OLD[:7], "commit_full": SHA_OLD}],
          "chunks": [{"id": "demo:app.py:1-4", "repo": "demo", "path": "app.py", "start": 1, "end": 4, "title": "app.py › save",
                      "kind": "code", "text": code}]}
    return Index(kb)


def fresh(current_text=None, fail=False):
    def fetch(owner, name, ref, path):
        if fail:
            raise OSError("offline")
        return current_text
    return F.Freshness(fetch=fetch, enabled=True)


def test_index_at_github_head_is_current_without_fetching():
    f = fresh(fail=True)
    f.note_heads({"demo": SHA_OLD})
    ev = f.verify(ix(), "demo", "app.py", 3, expect="nothing to save")
    assert ev["status"] == "current" and ev["indexed_commit"] == SHA_OLD[:12] and ev["current_commit"] == SHA_OLD[:12]


def test_newer_commit_that_did_not_touch_the_line_still_verifies():
    f = fresh(current_text=CODE + "\n# unrelated change\n")
    f.note_heads({"demo": SHA_NEW})
    ev = f.verify(ix(), "demo", "app.py", 3, expect="nothing to save")
    assert ev["project_status"] == "behind" and ev["status"] == "verified" and ev["line"] == 3


def test_moved_code_is_verified_at_its_new_line():
    f = fresh(current_text="import os\n\n" + CODE)
    f.note_heads({"demo": SHA_NEW})
    ev = f.verify(ix(), "demo", "app.py", 3, expect="nothing to save")
    assert ev["status"] == "moved" and ev["line"] == 5 and ev["indexed_line"] == 3


def test_changed_and_deleted_code_is_stale():
    f = fresh(current_text=CODE.replace("nothing to save", "empty input"))
    f.note_heads({"demo": SHA_NEW})
    assert f.verify(ix(), "demo", "app.py", 3, expect="nothing to save")["status"] == "changed"
    g = fresh(current_text=None)   # 404: the file is gone
    g.note_heads({"demo": SHA_NEW})
    assert g.verify(ix(), "demo", "app.py", 3, expect="nothing to save")["status"] == "deleted"


def test_unknown_state_and_no_network_is_unverified():
    f = fresh(fail=True)
    ev = f.verify(ix(), "demo", "app.py", 3, expect="nothing to save")
    assert ev["status"] == "unverified" and ev["project_status"] == "unknown"


def test_old_remote_check_does_not_count_as_current():
    f = fresh(fail=True)
    f.note_heads({"demo": SHA_OLD}, checked=time.time() - F.MAX_AGE_S - 60)
    assert f.verify(ix(), "demo", "app.py", 3, expect="nothing to save")["status"] == "unverified"


def test_failed_sync_is_reported_and_blocks_current():
    f = fresh(fail=True)
    f.note_heads({"demo": SHA_OLD})
    f.note_sync(["demo: CalledProcessError: clone failed"])
    p = f.project("demo", ix().kb["repos"][0])
    assert p["status"] == "unknown" and "sync" in p["reason"]


def test_graph_and_text_index_from_different_commits_relocates_the_line():
    # the code graph says line 2; the text index has the message at line 3
    f = fresh(fail=True)
    f.note_heads({"demo": SHA_OLD})
    ev = f.verify(ix(), "demo", "app.py", 2, expect="nothing to save", intel_commit="c" * 40)
    assert ev["indexed_line"] == 3 and "code graph" in ev["note"]
    assert ev["status"] == "unverified"       # mixed commits: not "current", and offline


def test_rca_never_proves_from_stale_evidence():
    from types import SimpleNamespace
    from yakovllm import rootcause
    from yakovllm.graph import Graph
    point = {"path": "app.py", "line": 3, "func": "save", "kind": "raise", "cond": "not x", "exc": "ValueError",
             "msg": "nothing to save", "code": None, "cat": "validation"}
    intel = SimpleNamespace(faults={"demo": [point]}, arch={"demo": {"layers": {}, "tables": {}}}, commits={"demo": SHA_OLD},
                            graph=Graph({"repos": {}}))
    q = 'Why do I get "nothing to save" in demo?'
    for text, want in ((CODE, "PROVEN ORIGIN"), ("x = 1\n", "INSUFFICIENT EVIDENCE")):
        f = fresh(current_text=text)
        f.note_heads({"demo": SHA_NEW})
        rep = rootcause.investigate(q, ix(), intel, ["demo"], [], fresh=f)
        assert rep.info["verdict"] == want, rep.info["verdict_text"]
    f = fresh(fail=True)
    rep = rootcause.investigate(q, ix(), intel, ["demo"], [], fresh=f)
    assert rep.info["verdict"] == "MOST LIKELY" and "couldn't be confirmed" in rep.info["verdict_text"]


def test_changed_line_with_the_message_still_present_is_not_proof_but_points_to_it():
    from types import SimpleNamespace
    from yakovllm import rootcause
    from yakovllm.graph import Graph
    point = {"path": "app.py", "line": 3, "func": "save", "kind": "raise", "cond": "not x", "exc": "ValueError",
             "msg": "nothing to save", "code": None, "cat": "validation"}
    intel = SimpleNamespace(faults={"demo": [point]}, arch={"demo": {"layers": {}, "tables": {}}}, commits={}, graph=Graph({"repos": {}}))
    f = fresh(current_text="def save(x, strict):\n    if strict and not x:\n        raise TypeError('nothing to save')\n")
    f.note_heads({"demo": SHA_NEW})
    rep = rootcause.investigate('Why "nothing to save" in demo?', ix(), intel, ["demo"], [], fresh=f)
    assert rep.info["verdict"] == "MOST LIKELY" and rep.info["evidence"][0]["current_line"] == 3
