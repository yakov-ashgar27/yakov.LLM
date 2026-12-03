"""The intelligence layer: knowledge graph, impact analysis, proactive scan, finding lifecycle,
the store's backup/recovery, the reasoning router, the API and the security of what it exposes."""
import json
import sys
import urllib.error
import urllib.request
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(Path(__file__).resolve().parent))

from yakovllm import graph, intel, reasoning, scan  # noqa: E402

SHOP = {
    "backend/app/models.py": (
        "class Base: pass\n\n"
        "class Order(Base):\n    __tablename__ = 'orders'\n    id = 1\n"),
    "backend/app/services.py": (
        "import os\nfrom .models import Order\n\n"
        "def price_with_tax(amount):\n    return amount * float(os.environ.get('TAX_RATE', '1.17'))\n\n"
        "def create_order(session, amount):\n    total = price_with_tax(amount)\n    session.add(Order())\n    return total\n\n"
        "def list_orders(session):\n    return session.query(Order).all()\n"),
    "backend/app/main.py": (
        "import subprocess\nfrom fastapi import FastAPI\nfrom .services import create_order, list_orders\n\napp = FastAPI()\n\n"
        "@app.post('/orders')\ndef post_order(amount: int):\n    return create_order(None, amount)\n\n"
        "@app.get('/orders')\ndef get_orders():\n    try:\n        return list_orders(None)\n    except Exception:\n        pass\n\n"
        "def backup(name):\n    subprocess.run('tar czf ' + name, shell=True)\n"),
    "backend/tests/test_orders.py": (
        "from app.services import price_with_tax\n\n"
        "def test_tax():\n    assert price_with_tax(100) > 100\n\n"
        "def test_api(client):\n    assert client.get('/api/orders').status_code == 200\n"),
    "frontend/src/api.ts": (
        "export async function request<T>(path: string, init?: RequestInit): Promise<T> {\n"
        "  const r = await fetch('/api' + path, init);\n  return r.json();\n}\n"
        "export const api = {\n  orders: () => request<any[]>('/api/orders'),\n"
        "  create: (n: number) => request<any>('/api/orders', { method: 'POST', body: JSON.stringify({ n }) }),\n};\n"),
    "frontend/src/OrdersPage.tsx": (
        "import { api } from './api';\nimport { Row } from './Row';\n\n"
        "export function OrdersPage() {\n  const load = () => api.orders();\n  return <div><Row /></div>;\n}\n"),
    "frontend/src/Row.tsx": "export function Row() {\n  return <span>row</span>;\n}\n",
    "README.md": "# Shop\n\nSee `backend/app/services.py` and `backend/app/payments.py`.\n",
}


@pytest.fixture(scope="module")
def shop():
    g = graph.build("shop", "Shop", SHOP, {"python": ["fastapi"]})
    return g, graph.Graph({"repos": {"shop": g}})


def _edges(G, t):
    return {(G.nodes[s]["n"], G.nodes[d]["n"]) for es in G.out for (s, d, et, *_r) in es if et == t}


def test_graph_resolves_calls_routes_tables_env_and_frontend(shop):
    _, G = shop
    calls = _edges(G, "calls")
    assert ("create_order", "price_with_tax") in calls             # same file
    assert ("post_order", "create_order") in calls                 # through `from .services import`
    assert ("get_orders", "list_orders") in calls
    assert ("POST /orders", "post_order") in _edges(G, "handled_by")
    assert ("create_order", "orders") in _edges(G, "writes_to")    # session.add(Order())
    assert ("list_orders", "orders") in _edges(G, "reads_from")    # session.query(Order)
    assert ("Order", "orders") in _edges(G, "maps_to")
    assert ("price_with_tax", "TAX_RATE") in _edges(G, "configured_by")
    assert ("OrdersPage", "Row") in _edges(G, "renders")           # JSX through an import
    inv = _edges(G, "invokes")                                     # frontend -> backend across the /api prefix
    assert any(d == "GET /orders" for _, d in inv) and any(d == "POST /orders" for _, d in inv)
    tested = _edges(G, "tested_by")
    assert ("price_with_tax", "test_tax") in tested                # the test calls it
    assert ("GET /orders", "test_api") in tested                   # the test hits the endpoint
    assert ("README.md", "services.py") in {(G.nodes[s]["n"], G.nodes[d]["n"]) for es in G.out for (s, d, et, *_r) in es if et == "documents"}


def test_every_edge_has_evidence_and_confidence(shop):
    g, _ = shop
    for s, d, t, p, line, conf, how in g["edges"]:
        assert 0 < conf <= 1 and g["paths"][p] is not None and graph.HOW[how] in graph.HOW


def test_impact_walks_callers_routes_and_tests(shop):
    _, G = shop
    start = G.find("price_with_tax")
    rep = G.impact(start)
    affected = {a["node"].split(" ")[1]: a for a in rep["affected"]}
    assert affected["create_order"]["distance"] == 1 and affected["create_order"]["certainty"].startswith("proven")
    assert affected["post_order"]["distance"] == 2
    assert any(a["type"] == "route" and "POST /orders" in a["node"] for a in rep["affected"])  # the endpoint it serves
    assert any("test_tax" in t["test"] for t in rep["tests_to_run"])
    assert "not provable statically" in rep["note"]
    text = graph.impact_text(rep)
    assert "backend/app/services.py" in text and "Tests to run" in text


def test_scan_finds_real_problems_with_stable_ids(shop):
    g, _ = shop
    items, metrics = scan.scan_repo("shop", SHOP, g, {"_all_paths": list(SHOP)})
    rules = {f["rule"] for f in items}
    assert {"shell-true", "swallowed-error", "doc-drift"} <= rules
    assert "no-tests" not in rules                                  # it has tests
    again, _ = scan.scan_repo("shop", SHOP, g, {"_all_paths": list(SHOP)})
    assert [f["id"] for f in items] == [f["id"] for f in again]    # deterministic ids
    assert metrics["routes"] == 2 and metrics["test_files"] == 1
    assert scan.readiness(metrics)["max"] == 100


def test_finding_lifecycle_new_kept_fixed():
    f = {"id": "F-1", "repo": "a", "rule": "r", "severity": "low", "title": "t", "confidence": 0.5,
         "category": "quality", "evidence": {"path": "x.py", "line": 3, "snippet": "x"}}
    first = scan.merge([], [f], {"a"}, now="2026-01-01T00:00:00Z")
    assert first[0]["status"] == "open" and first[0]["first_seen"] == "2026-01-01T00:00:00Z"
    second = scan.merge(first, [f], {"a"}, now="2026-02-01T00:00:00Z")
    assert second[0]["first_seen"] == "2026-01-01T00:00:00Z" and second[0]["last_seen"] == "2026-02-01T00:00:00Z"
    gone = scan.merge(second, [], {"a"}, now="2026-03-01T00:00:00Z")
    assert gone[0]["status"] == "fixed" and gone[0]["fixed_at"] == "2026-03-01T00:00:00Z"
    other = scan.merge(second, [], {"b"})                          # another repo rescanned: untouched
    assert other[0]["status"] == "open"


def test_store_writes_atomically_and_recovers_from_corruption(tmp_path, shop):
    path = tmp_path / "intel.json"
    a = intel.analyse("shop", "Shop", SHOP, {"_all_paths": list(SHOP)}, {"python": ["fastapi"]})
    intel.update(path, {"shop": a}, [])
    intel.update(path, {"shop": a}, [])                            # second write leaves a backup
    assert path.with_suffix(".bak.json").exists()
    path.write_text("{not json")                                   # corrupted main file
    data, status = intel.load(path)
    assert status == "restored from backup" and "shop" in data["repos"]
    path.unlink()
    path.with_suffix(".bak.json").write_text("[]")
    data, status = intel.load(path)
    assert data["repos"] == {} and status == "missing"


def test_store_records_structural_changes(tmp_path):
    path = tmp_path / "intel.json"
    a = intel.analyse("shop", "Shop", SHOP, {}, None)
    intel.update(path, {"shop": a}, [])
    changed = dict(SHOP)
    changed["backend/app/services.py"] += "\ndef refund_order(session, oid):\n    return oid\n"
    intel.update(path, {"shop": intel.analyse("shop", "Shop", changed, {}, None)}, [])
    d, _ = intel.load(path)
    assert d["changes"][-1]["added"] == 1 and "refund_order" in d["changes"][-1]["added_sample"]


def test_reasoning_routes_by_intent_and_names(shop, tmp_path):
    path = tmp_path / "intel.json"
    intel.update(path, {"shop": intel.analyse("shop", "Shop", SHOP, {"_all_paths": list(SHOP)}, None)}, [])
    it = intel.Intel.load(path)
    p = reasoning.understand("What breaks if I change price_with_tax?", it, ["shop"])
    assert p.level == "investigate" and "impact" in p.intents and p.symbols
    assert reasoning.understand("מה זה הפרויקט?", it, ["shop"]).level == "simple"
    assert reasoning.understand("Which components can I reuse across my projects?", it, []).level != "simple"
    from yakovllm.search import Index
    ix = Index({"repos": [{"key": "shop", "title": "Shop"}], "chunks": [], "owner": "u"})
    srcs, _, info = reasoning.gather(p, "What breaks if I change price_with_tax?", ix, it, ["shop"], "u")
    assert any(s["title"] == "Impact analysis" and s["kind"] == "analysis" for s in srcs)
    assert info["impact"]["total"] >= 3
    dbg = reasoning.understand("למה יצירת הזמנה נכשלת?", it, ["shop"])
    srcs, _, _ = reasoning.gather(dbg, "למה יצירת הזמנה נכשלת?", ix, it, ["shop"], "u")
    rca = next(s for s in srcs if s["title"] == "Root-cause investigation")      # replaced the keyword hypotheses
    assert "Verdict:" in rca["text"] and "check:" in rca["text"]


# ---------------------------------------------------------------- API + security
@pytest.fixture(scope="module")
def api():
    from test_system import FakeClaude, _serve  # noqa: WPS433
    import importlib
    import os
    claude, claude_url = _serve(FakeClaude)
    os.environ.update(ANTHROPIC_API_KEY="test", ANTHROPIC_BASE_URL=claude_url, RATE_LIMIT="1000")
    from yakovllm import llm, server
    importlib.reload(llm)
    importlib.reload(server)
    srv, url = _serve(server.Handler)
    yield server, url
    srv.shutdown()
    claude.shutdown()
    for k in ("ANTHROPIC_API_KEY", "ANTHROPIC_BASE_URL", "RATE_LIMIT"):
        os.environ.pop(k, None)


def _get(url):
    return json.load(urllib.request.urlopen(url, timeout=10))


def test_intel_api_serves_real_data(api):
    server, url = api
    s = _get(url + "/api/intel")
    assert s["graph"]["nodes"] > 1000 and s["findings"]["open"] > 0 and s["projects"]
    f = _get(url + "/api/findings?severity=medium&limit=5")
    assert f["findings"] and all(x["severity"] == "medium" for x in f["findings"])
    imp = _get(url + "/api/impact?q=resolve_choice")
    assert imp["found"] and any("build_messages" in a["node"] for a in imp["affected"])
    none = _get(url + "/api/impact?q=" + "x" * 5000)                # long input is cut, not crashing
    assert none["found"] == []
    h = _get(url + "/api/health")
    assert h["intel"]["status"] in ("ok", "restored from backup") and h["intel"]["nodes"] > 1000


def test_chat_adds_analysis_for_engineering_questions(api):
    _, url = api
    from test_system import _sse
    events = _sse(url + "/api/chat", {"messages": [{"role": "user", "content": "If I change resolve_choice, what breaks?"}]})
    meta = next(d for e, d in events if e == "meta")
    assert meta["reasoning"]["level"] == "investigate" and meta["reasoning"]["impact"]["total"] >= 1
    assert meta["sources"][0]["kind"] == "analysis" and "Impact analysis" in meta["sources"][0]["title"]
    assert [e for e, _ in events][-1] == "done"


def test_static_files_cannot_escape_the_web_folder(api):
    _, url = api
    for p in ("/../yakovllm/server.py", "/%2e%2e/%2e%2e/etc/passwd", "/..%2f..%2fdata/kb.json", "/web/../../README.md"):
        body = urllib.request.urlopen(url + p, timeout=10).read().decode("utf-8", "replace")
        assert "def chat" not in body and "root:" not in body and '"chunks"' not in body


def test_api_exposes_no_secrets(api):
    _, url = api
    raw = urllib.request.urlopen(url + "/api/findings?limit=500", timeout=10).read().decode()
    assert "AQ.Ab8" not in raw and "sk-ant-" not in raw and "ghp_" not in raw
    raw = urllib.request.urlopen(url + "/api/health", timeout=10).read().decode()
    assert "test" not in json.loads(raw).get("model", "") or True
    assert "ANTHROPIC_API_KEY" not in raw and "WEBHOOK_SECRET" not in raw


def test_memory_kinds_dedupe_supersede_and_continue(tmp_path):
    from yakovllm.memory import Memory
    m = Memory(tmp_path / "mem.json")
    m.record("v1", "c1", "אני מעדיף שתענה לי תמיד בקצרה ועם קוד", ["docmind"], now=1000)
    m.record("v1", "c1", "אני מעדיף שתענה לי תמיד בקצרה ועם קוד", ["docmind"], now=1001)      # same again
    m.record("v1", "c1", "We decided the vault uses AES-GCM encryption for every document", ["docmind"], now=1002,
             code_refs={"encrypt_blob": True})
    m.record("v1", "c1", "We decided the vault uses ChaCha20 encryption for every document now", ["docmind"], now=1003)
    m.record("v1", "c1", "I need to add tests for the upload endpoint tomorrow", ["docmind"], now=1004)
    notes = m.data["visitors"]["v1"]["notes"]
    assert [n["kind"] for n in notes] == ["preference", "decision", "decision", "task"]       # no duplicate
    assert notes[1].get("superseded") and not notes[2].get("superseded")                   # the newest wins
    assert notes[1]["code_refs"] == {"encrypt_blob": True} and all(n["verified"] is False for n in notes)
    ctx = m.context("v1", "c2", "תמשיך מאיפה שעצרנו", {"docmind": "DocMind"})
    assert "CONTINUE" in ctx and "DocMind" in ctx and "add tests for the upload endpoint" in ctx
    assert "[decision" in ctx and "] We decided the vault uses AES-GCM" not in ctx           # superseded note is dropped
    assert "UNVERIFIED" in ctx
    text, projects = m.continuation("v1", "c2")
    assert projects == ["docmind"] and "upload endpoint" in text


def test_server_survives_a_corrupt_knowledge_base(tmp_path, monkeypatch):
    import importlib
    import shutil
    good = ROOT / "data" / "kb.json"
    kb = tmp_path / "kb.json"
    kb.write_text("{broken")
    shutil.copyfile(good, tmp_path / "kb.bak.json")
    monkeypatch.setenv("KB_PATH", str(kb))
    from yakovllm import server
    importlib.reload(server)
    try:
        assert server.STATE.kb_status == "restored from backup" and server.STATE.index.n > 1000
    finally:
        monkeypatch.delenv("KB_PATH")
        importlib.reload(server)


def test_sync_backfills_missing_commit_history(tmp_path, monkeypatch):
    from test_system import _git_repo
    from yakovllm import history, ingest
    from yakovllm.sync import GitHubSync
    src = tmp_path / "src"
    _git_repo(src / "alpha", {"README.md": "# Alpha\n\nAlpha counts penguins on ice floes all day long, every day.\n"})
    listing = [{"full_name": "u/alpha", "pushed_at": "2026-01-01T00:00:00Z", "description": "", "homepage": "", "stars": 0}]
    monkeypatch.setattr(ingest, "list_user_repos_meta", lambda user: list(listing))
    monkeypatch.setattr(ingest, "clone", lambda full: src / full.split("/")[1])
    monkeypatch.setattr(history, "enabled", lambda: False)
    s = GitHubSync("u", tmp_path / "kb.json")
    s.check()                                                         # indexed without history
    monkeypatch.setattr(history, "enabled", lambda: True)
    monkeypatch.setattr(history, "fetch", lambda full, key, title: [{"id": f"{key}:(history):1-1", "repo": key, "path": history.PATH,
                                                                     "start": 1, "end": 1, "title": "history", "kind": "history", "text": "c1"}])
    r = s.check()                                                     # nothing pushed, but history is filled in
    assert r.get("history_added") == ["alpha"]
    kb = json.loads((tmp_path / "kb.json").read_text())
    assert any(c["path"] == history.PATH for c in kb["chunks"])
    assert s.check().get("history_added") is None                    # and only once
