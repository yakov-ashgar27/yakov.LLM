"""Root-cause engine, failure-point index, architecture map, rewrite skip/cache."""
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(Path(__file__).resolve().parent))

from yakovllm import faults, intel, rootcause  # noqa: E402
from yakovllm.search import Index  # noqa: E402

APP = {
    "backend/app/main.py": (
        "import os\nfrom fastapi import FastAPI, HTTPException\nfrom .store import save_order\n\napp = FastAPI()\n"
        "TOKEN = os.environ['API_TOKEN']\n\n"
        "@app.post('/orders')\ndef create(order: dict, token: str = ''):\n"
        "    if token != TOKEN:\n        raise HTTPException(status_code=401, detail='Invalid or expired token for this account')\n"
        "    if not order.get('items'):\n        raise HTTPException(status_code=422, detail='An order needs at least one item')\n"
        "    return save_order(order)\n"),
    "backend/app/store.py": (
        "import sqlite3\n\ndef save_order(order):\n    conn = sqlite3.connect('db.sqlite')\n    try:\n"
        "        conn.execute('INSERT INTO orders (body) VALUES (?)', (str(order),))\n        conn.commit()\n"
        "    except Exception:\n        pass\n    return order\n"),
    "frontend/src/main.tsx": "import { createRoot } from 'react-dom/client';\ncreateRoot(document.getElementById('root')!).render(<App />);\n",
    "migrations/001.sql": "CREATE TABLE orders (id INTEGER PRIMARY KEY, body TEXT);\n",
    "tests/test_orders.py": "def test_create(client):\n    assert client.post('/orders').status_code == 401\n",
}


def _setup(tmp_path):
    a = intel.analyse("shop", "Shop", APP, {"_all_paths": list(APP)}, None)
    intel.update(tmp_path / "intel.json", {"shop": a}, [])
    chunks = []
    for rel, t in APP.items():
        n = t.count("\n") + 1
        chunks.append({"id": f"shop:{rel}:1-{n}", "repo": "shop", "path": rel, "start": 1, "end": n, "title": rel, "kind": "code", "text": t})
    ix = Index({"repos": [{"key": "shop", "title": "Shop"}], "chunks": chunks, "owner": "u"})
    return ix, intel.Intel.load(tmp_path / "intel.json")


def test_failure_points_have_category_condition_and_message():
    pts = faults.extract(APP)["faults"]
    auth = next(p for p in pts if p.get("code") == 401)
    assert auth["cat"] == "auth" and "token != TOKEN" in auth["cond"] and "expired token" in auth["msg"] and auth["func"] == "create"
    assert next(p for p in pts if p.get("code") == 422)["cat"] == "validation"
    sw = next(p for p in pts if p["kind"] == "except")
    assert sw["swallow"] is True and sw["path"] == "backend/app/store.py"
    assert any(p["kind"] == "env_required" and "API_TOKEN" in p["msg"] for p in pts)
    assert any(p["kind"] == "db_write" for p in pts)
    assert not any(p["path"].startswith("tests/") for p in pts)                # tests are evidence, not failure points


def test_architecture_map_finds_layers_and_tables():
    a = faults.extract(APP)["arch"]
    assert a["layers"]["entry"] == ["backend/app/main.py"] and a["layers"]["bootstrap"] == ["frontend/src/main.tsx"]
    assert a["tables"]["orders"].startswith("migrations/001.sql")              # migrations count for tables


def test_quoted_message_gives_a_proven_origin(tmp_path):
    ix, it = _setup(tmp_path)
    r = rootcause.investigate('I get "Invalid or expired token for this account" when I post an order', ix, it, ["shop"], [])
    assert r.info["verdict"] == "PROVEN ORIGIN" and r.info["origin"][0] == "shop:backend/app/main.py:11"
    assert "token != TOKEN" in r.text and any(h.chunk["path"] == "backend/app/main.py" for h in r.hits)


def test_vague_symptom_gives_competing_hypotheses_not_a_guess(tmp_path):
    ix, it = _setup(tmp_path)
    r = rootcause.investigate("Why are orders not saved in Shop?", ix, it, ["shop"], [])
    cats = [c for c, _ in r.info["hypotheses"]]
    assert "database" in cats and len(cats) >= 2                              # alternatives, each with a check
    assert "store.py:8 except" in r.text                                       # the swallowed error is surfaced
    assert r.text.count("check:") >= 2 and not r.info["verdict"].startswith("PROVEN")


def test_no_evidence_says_so(tmp_path):
    ix, it = _setup(tmp_path)
    r = rootcause.investigate("Why does the GraphQL subscription drop in Shop?", ix, it, ["shop"], [])
    assert not r.info["verdict"].startswith(("PROVEN", "MOST LIKELY")) or r.info["hypotheses"][0][1] < 10


def test_investigation_is_bounded(tmp_path):
    ix, it = _setup(tmp_path)
    big = {"repos": {"shop": {"nodes": [], "edges": [], "paths": [], "faults": [dict(p, line=i) for i in range(3000)
                                                                              for p in faults.extract(APP)["faults"][:1]],
                              "arch": {"layers": {}, "tables": {}}}}}
    it2 = intel.Intel(big | {"version": 1, "findings": []})
    r = rootcause.investigate("why does it fail with 401", ix, it2, ["shop"], [])
    assert r.info["points"] <= rootcause.MAX_POINTS and r.info["ms"] < 2000 and len(r.text) <= 4500


def test_architecture_question_brings_the_layer_code(tmp_path):
    ix, it = _setup(tmp_path)
    r = rootcause.architecture("How does the Shop web app boot in the browser?", ix, it, ["shop"])
    assert "bootstrap" in r.info["layers_asked"] and r.hits[0].chunk["path"] == "frontend/src/main.tsx"


def test_anchored_questions_can_skip_the_rewrite(tmp_path):
    from yakovllm import reasoning
    ix, it = _setup(tmp_path)
    assert reasoning.anchored('I get "Invalid or expired token" in Shop', it, ["shop"]) == "quoted message"
    assert reasoning.anchored("What happens on /orders?", it, ["shop"]) == "endpoint path"
    assert reasoning.anchored("Why are orders not saved in Shop?", it, ["shop"]) == "intent in a named project"
    assert reasoning.anchored("tell me something interesting", it, []) == ""


def test_rewrite_cache_is_bounded_and_reused(monkeypatch):
    from yakovllm import llm
    calls = []
    monkeypatch.setattr(llm, "provider", lambda: {"name": "gemini", "fast": "fast-model"})
    monkeypatch.setattr(llm, "_rewrite_call", lambda p, convo, q: calls.append(q) or ["kw"])
    llm._REWRITE_CACHE.clear()
    assert llm.rewrite_query([], "same question") == ["kw"] and llm.rewrite_query([], "Same question ") == ["kw"]
    assert len(calls) == 1                                                     # second time from the cache
    for i in range(llm.REWRITE_CACHE_SIZE + 20):
        llm.rewrite_query([], f"q{i}")
    assert len(llm._REWRITE_CACHE) == llm.REWRITE_CACHE_SIZE


def test_chat_debug_question_gets_root_cause_evidence():
    from test_validation import app as _  # noqa: F401  (fixture module import for helpers)
    from test_system import FakeClaude, _serve, _sse
    import importlib
    import os
    claude, url_c = _serve(FakeClaude)
    os.environ.update(ANTHROPIC_API_KEY="test", ANTHROPIC_BASE_URL=url_c, RATE_LIMIT="10000")
    from yakovllm import llm, server
    importlib.reload(llm)
    importlib.reload(server)
    srv, url = _serve(server.Handler)
    ask = {"messages": [{"role": "user", "content": 'I get the error "refusing to write an invalid intel store" in yakov.LLM. Why?'}],
           "temporary": True}
    fresh = server.STATE.freshness
    try:
        # GitHub's state unknown and the current file unreachable: the origin can't be proven
        fresh.fetch = lambda *a: (_ for _ in ()).throw(OSError("offline"))
        meta = next(d for e, d in _sse(url + "/api/chat", ask) if e == "meta")
        assert meta["sources"][0]["title"] == "Root-cause investigation"
        rc = meta["reasoning"]["rootcause"]
        assert rc["verdict"] == "MOST LIKELY" and rc["evidence"][0]["status"] == "unverified"
        # the index is at GitHub's head: the same evidence proves the origin
        meta = next(r for r in server.STATE.index.kb["repos"] if r["key"] == "yakov.llm")
        commit = meta.get("commit_full") or meta["commit"]
        fresh.note_heads({"yakov.llm": commit + "0" * (40 - len(commit))})
        meta = next(d for e, d in _sse(url + "/api/chat", ask) if e == "meta")
        assert meta["reasoning"]["rootcause"]["verdict"] == "PROVEN ORIGIN"
        assert meta["reasoning"]["rootcause"]["evidence"][0]["status"] == "current"
        assert any(s["path"] == "yakovllm/intel.py" for s in meta["sources"])
    finally:
        srv.shutdown()
        claude.shutdown()
        for k in ("ANTHROPIC_API_KEY", "ANTHROPIC_BASE_URL", "RATE_LIMIT"):
            os.environ.pop(k, None)
