"""Memory and load protection: levels, graceful degradation, clean refusals, bounded state, no leaks."""
import json
import os
import socket
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.request
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(Path(__file__).resolve().parent))

from yakovllm.guard import Guard, GUARD, rss_mb  # noqa: E402


def test_levels_have_a_wide_margin_under_512mb():
    g = Guard(limit_mb=512)
    assert g.warn < 300 and g.shed < 360 and g.critical < 420          # far from the hard limit
    for mb, level in ((100, "normal"), (290, "warn"), (360, "shed"), (420, "critical")):
        g.override = mb
        assert g.sample() == level


def test_heavy_work_and_new_chats_are_limited_by_level():
    g = Guard(limit_mb=512)
    g.override = 100
    g.sample()
    slot = g.try_heavy()
    assert slot is not None
    slot.release()
    g.override = 300
    g.sample()
    assert g.try_heavy() is None and g.counts["deferred"] == 1          # warn: heavy work waits
    assert g.admit_chat() is not None                                    # ...but answers go on
    g.override = 430
    g.sample()
    assert g.admit_chat(wait=0.1) is None and g.counts["rejected"] == 1  # critical: refuse new chats


def test_heavy_slots_are_bounded():
    g = Guard(limit_mb=512)
    g.override = 50
    g.sample()
    slots = [g.try_heavy() for _ in range(5)]
    assert sum(s is not None for s in slots) == 2 and g.counts["busy"] == 3
    for s in slots:
        if s:
            s.release()


@pytest.fixture(scope="module")
def app():
    from test_system import FakeClaude, _serve
    import importlib
    claude, claude_url = _serve(FakeClaude)
    os.environ.update(ANTHROPIC_API_KEY="test", ANTHROPIC_BASE_URL=claude_url, RATE_LIMIT="10000")
    from yakovllm import llm, server
    importlib.reload(llm)
    importlib.reload(server)
    srv, url = _serve(server.Handler)
    yield server, url
    server.GUARD.override = None
    server.GUARD.sample()
    srv.shutdown()
    claude.shutdown()
    for k in ("ANTHROPIC_API_KEY", "ANTHROPIC_BASE_URL", "RATE_LIMIT"):
        os.environ.pop(k, None)


def _ask(url, q):
    from test_system import _sse
    return _sse(url + "/api/chat", {"messages": [{"role": "user", "content": q}]})


def test_under_memory_pressure_answers_continue_in_basic_mode(app):
    server, url = app
    server.GUARD.override = server.GUARD.shed + 5
    server.GUARD.sample()
    try:
        events = _ask(url, "If I change resolve_choice, what breaks?")
        meta = next(d for e, d in events if e == "meta")
        assert meta["reasoning"]["level"] == "basic" and meta["reasoning"]["load"] == "shed"
        assert not any(s["kind"] == "analysis" for s in meta["sources"])     # heavy analysis skipped
        assert [e for e, _ in events][-1] == "done"                        # but the answer arrives
        with pytest.raises(urllib.error.HTTPError) as e:                   # analysis endpoints pause
            urllib.request.urlopen(url + "/api/impact?q=resolve_choice", timeout=10)
        assert e.value.code == 503
    finally:
        server.GUARD.override = None
        server.GUARD.sample()


def test_at_critical_new_chats_get_a_clean_503_with_retry_after(app):
    server, url = app
    server.GUARD.override = server.GUARD.critical + 5
    server.GUARD.sample()
    try:
        req = urllib.request.Request(url + "/api/chat", data=json.dumps({"messages": [{"role": "user", "content": "hi"}]}).encode(),
                                     headers={"Content-Type": "application/json"})
        with pytest.raises(urllib.error.HTTPError) as e:
            urllib.request.urlopen(req, timeout=10)
        assert e.value.code == 503 and e.value.headers["Retry-After"] == "5"
        h = json.load(urllib.request.urlopen(url + "/api/health", timeout=10))   # health still answers
        assert h["memory_guard"]["level"] == "critical"
    finally:
        server.GUARD.override = None
        server.GUARD.sample()


def test_full_server_refuses_cleanly_instead_of_resetting(app):
    server, _ = app

    class Tiny(server.BoundedServer):
        max_connections = 1

    srv = Tiny(("127.0.0.1", 0), server.Handler)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    port = srv.server_address[1]
    hold = socket.create_connection(("127.0.0.1", port))              # occupies the only slot
    hold.sendall(b"POST /api/chat HTTP/1.1\r\nHost: x\r\nContent-Length: 100000\r\n\r\n")
    time.sleep(0.3)
    body = json.dumps({"messages": [{"role": "user", "content": "x" * 5000}]}).encode()
    req = urllib.request.Request(f"http://127.0.0.1:{port}/api/chat", data=body, headers={"Content-Type": "application/json"})
    with pytest.raises(urllib.error.HTTPError) as e:
        urllib.request.urlopen(req, timeout=10)
    assert e.value.code == 503 and e.value.read() == b'{"error": "busy"}\n'   # an answer, not a reset
    hold.close()
    srv.shutdown()


def test_rate_limiter_state_is_bounded(app):
    server, _ = app
    rl = server.RateLimiter(5, window_s=0)
    for i in range(6000):
        rl.allow(f"ip-{i}")
    assert len(rl.hits) <= 5001


def test_endurance_and_concurrency_without_leaks_or_crashes():
    """The real server, 10 users at once for 25 s with hang-ups and big attachments (scripts/load_test.py)."""
    r = subprocess.run([sys.executable, str(ROOT / "scripts" / "load_test.py"), "--users", "10", "--seconds", "25"],
                       capture_output=True, text=True, timeout=240)
    assert r.returncode == 0, r.stdout[-1500:] + r.stderr[-800:]
    report = json.loads((ROOT / "eval" / "load_test.json").read_text())
    assert report["memory_mb"]["peak"] < report["memory_mb"]["warn_threshold"]
    assert report["outcomes"].get("ok", 0) > 30


def test_index_memory_is_compact():
    """The search index keeps postings in arrays and the heap is trimmed after a build."""
    code = ("import sys,gc;sys.path.insert(0,'.');from yakovllm import search,guard;"
            "a=guard.rss_mb();ix=search.Index.load('data/kb.json');guard.trim();print(guard.rss_mb()-a)")
    out = subprocess.run([sys.executable, "-c", code], cwd=ROOT, capture_output=True, text=True, timeout=120)
    assert float(out.stdout.strip()) < 80, out.stdout + out.stderr   # was ~150 MB before
