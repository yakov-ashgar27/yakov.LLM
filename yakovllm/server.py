"""yakov.LLM web server: the chat UI, a JSON API and live GitHub sync.

    python -m yakovllm.server            # http://localhost:8000

Standard library only (ThreadingHTTPServer), so it runs anywhere Python 3.10+
runs, with no install step. Answers stream to the browser as Server-Sent Events.

Environment:
    GROQ_API_KEY        free written answers (open models on Groq), or
    GEMINI_API_KEY      free written answers (Gemini Flash), or
    ANTHROPIC_API_KEY   Claude answers (paid). Without any key: offline excerpt mode.
    LLM_MODEL           answer model (defaults per provider, see llm.PROVIDERS)
    GITHUB_USER         account to follow       (default: the owner in kb.json)
    GITHUB_TOKEN        optional, raises the GitHub API rate limit
    SYNC_INTERVAL_MIN   minutes between GitHub checks (default 30, 0 = off)
    WEBHOOK_SECRET      secret of the GitHub webhook that triggers an instant sync
    SYNC_TOKEN          if set, POST /api/sync needs "Authorization: Bearer <token>"
    RATE_LIMIT          chat requests per IP per 10 minutes (default 30)
    CORS_ORIGINS        sites whose pages may call this API, comma-separated
                        (default https://yakov-ashgar27.github.io, the static demo)
    ADMIN_TOKEN         password for GET /api/memory (visitors, their questions and unverified notes)
    MEMORY_REPO         private GitHub repo "owner/name" that keeps the memory across deploys
    MEMORY_TOKEN        GitHub token that can write MEMORY_REPO (fine-grained, Contents: read & write)
    MEMORY_PATH         local memory file (default .cache/memory.json)
    HOST / PORT         default 0.0.0.0:8000
"""
from __future__ import annotations

import hashlib
import hmac
import json
import mimetypes
import os
import queue
import re
import socket
import threading
import time
from collections import defaultdict, deque
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlparse

from . import codeverify, dialog, extract, investigate, llm, tokenizer, trust, verify
from . import freshness as freshness_mod, intel as intel_mod, reasoning
from .guard import GUARD, trim
from .memory import Memory
from . import memory as memory_mod
from .search import Index, wants_all
from .sync import GitHubSync

ROOT = Path(__file__).resolve().parent.parent
WEB = ROOT / "web"
KB_PATH = Path(os.environ.get("KB_PATH", ROOT / "data" / "kb.json"))
OWNER_NAME = os.environ.get("OWNER_NAME", "Yakov Ashgar")
STARTED = time.time()
CORS_ORIGINS = {o.strip().rstrip("/") for o in os.environ.get("CORS_ORIGINS", "https://yakov-ashgar27.github.io").split(",") if o.strip()}


class State:
    """The live index. Sync swaps it under a lock; requests read a reference."""

    def __init__(self) -> None:
        self.lock = threading.Lock()
        self.kb_status = "ok"
        self.index = Index({"repos": [], "chunks": []})
        for path, status in ((KB_PATH, "ok"), (KB_PATH.with_suffix(".bak.json"), "restored from backup")):
            try:
                if path.exists():
                    self.index = Index.load(path)
                    self.kb_status = status
                    break
            except (OSError, ValueError, KeyError) as e:  # a corrupt file must not take the server down
                print(f"knowledge base {path.name} unreadable: {e}", flush=True)
                self.kb_status = "corrupt"
        self.sync: GitHubSync | None = None
        self.freshness = freshness_mod.Freshness()   # which commit the evidence is from, and is it still true

    def swap(self, kb: dict) -> None:
        new = Index(kb)
        with self.lock:
            old, self.index = self.index, new
        del old, new, kb
        trim()  # give the old index's memory back to the OS now, not "eventually"

    @property
    def intel(self) -> "intel_mod.Intel":
        """Graph, findings and metrics; reloaded when the sync rewrites data/intel.json."""
        path = KB_PATH.with_name("intel.json")
        try:
            mtime = path.stat().st_mtime
        except OSError:
            mtime = 0.0
        if getattr(self, "_intel", None) is None or mtime != self._intel_mtime:
            loaded = intel_mod.Intel.load(path)
            with self.lock:
                self._intel, self._intel_mtime = loaded, mtime
            del loaded
            trim()
        return self._intel


STATE = State()


class RateLimiter:
    def __init__(self, limit: int, window_s: int = 600):
        self.limit, self.window = limit, window_s
        self.hits: dict[str, deque] = defaultdict(deque)
        self.lock = threading.Lock()

    def allow(self, key: str) -> bool:
        now = time.time()
        with self.lock:
            q = self.hits[key]
            while q and now - q[0] > self.window:
                q.popleft()
            if len(q) >= self.limit:
                return False
            q.append(now)
            if len(self.hits) > 5000:  # bounded: forget clients with nothing in the window
                for k in [k for k, v in self.hits.items() if not v or now - v[-1] > self.window]:
                    del self.hits[k]
            return True


# Skip the model's query rewrite (~3.6 s) when the question already has strong anchors (reasoning.anchored).
# Measured in docs/YAKOV_LLM_3_1_ROOT_CAUSE_REPORT.md before turning it on.
REWRITE_SKIP_ANCHORED = os.environ.get("REWRITE_SKIP_ANCHORED", "1") == "1"
LIMITER = RateLimiter(int(os.environ.get("RATE_LIMIT", "30")))
SEARCH_LIMITER = RateLimiter(int(os.environ.get("SEARCH_RATE_LIMIT", "150")))  # search-only calls are cheap
MEMORY: Memory | None = None


class Metrics:
    """Counts and timings only, never content: how fast answers start, how often a fallback model or the
    investigation mode is used, how many requests fail or are cancelled. Shown in /api/health."""

    def __init__(self):
        self.lock = threading.Lock()
        self.c = {"chats": 0, "errors": 0, "cancelled": 0, "fallbacks": 0, "investigations": 0, "rewrites": 0,
                  "verify_warnings": 0}
        self.t: dict[str, list[float]] = {k: [] for k in ("search_ms", "first_token_ms", "total_ms", "understand_ms", "retrieve_ms",
                                                            "investigate_ms", "analysis_ms", "model_wait_ms", "stream_ms", "verify_ms")}

    def add(self, **kw) -> None:
        with self.lock:
            for k, v in kw.items():
                if k in self.t:
                    self.t[k] = (self.t[k] + [float(v)])[-200:]
                else:
                    self.c[k] = self.c.get(k, 0) + int(v)

    def snapshot(self) -> dict:
        def p(xs, q):
            xs = sorted(xs)
            return round(xs[min(len(xs) - 1, int(q * len(xs)))]) if xs else None
        with self.lock:
            return {**self.c, **{f"{k}_p50": p(v, 0.5) for k, v in self.t.items()},
                    **{f"{k}_p90": p(v, 0.9) for k, v in self.t.items()}}


METRICS = Metrics()
MAX_ATTACH = 10
MAX_ATTACH_CHARS = 3500


def memory() -> Memory:
    global MEMORY
    if MEMORY is None:
        MEMORY = Memory.from_env()
    return MEMORY


def attachment_sources(items) -> list[dict]:
    """Excerpts of files the user attached, already picked in the browser."""
    out = []
    for a in (items or [])[:MAX_ATTACH]:
        if not isinstance(a, dict) or not a.get("text"):
            continue
        name = str(a.get("name") or "file")[:160]
        out.append({"id": f"upload:{name}:{a.get('start', 1)}", "repo": "upload", "path": name,
                    "start": int(a.get("start") or 1), "end": int(a.get("end") or 1),
                    "title": f"📎 {name}", "kind": "upload", "text": str(a["text"])[:MAX_ATTACH_CHARS],
                    "score": 0, "terms": [], "url": ""})
    return out


def source_payload(index: Index, hits) -> list[dict]:
    out = []
    for n, h in enumerate(hits, 1):
        d = h.to_dict(n)
        d["url"] = index.github_url(h.chunk)
        out.append(d)
    return out


def evidence_meta(ix: Index, sources: list[dict], rc: dict | None, fresh, intel) -> dict:
    """Per source: which commit it is from and whether that is still GitHub's code; per project: the state."""
    projects = {}
    for r in sorted({s["repo"] for s in sources if s.get("repo") and s["repo"] != "upload"}):
        meta = ix.repos.get(r)
        if meta:
            projects[r] = fresh.project(r, meta, getattr(intel, "commits", {}).get(r) if intel else None)
    checked = {(e["repo"], e["path"], e["indexed_line"]): e for e in (rc or {}).get("evidence") or []}
    for s in sources:
        pr = projects.get(s.get("repo"))
        if not pr or s.get("kind") == "analysis":
            continue
        ev = {"repo": s["repo"], "path": s["path"], "lines": [s.get("start"), s.get("end")],
              "indexed_commit": pr["indexed_commit"], "current_commit": pr["current_commit"], "freshness": pr["status"]}
        for (r, path, line), e in checked.items():
            if r == s["repo"] and path == s["path"] and (s.get("start") or 0) <= line <= (s.get("end") or 0):
                ev["verified"], ev["note"] = e["status"], e["note"]
        s["evidence"] = ev
    behind = [r for r, pr in projects.items() if pr["status"] == "behind"]
    return {"projects": projects, "behind": behind}


def retrieval_query(messages: list[dict]) -> tuple[str, str]:
    """(latest question, text to search). Short follow-ups borrow the previous question;
    "2" after a numbered list means that option's text."""
    users = [str(m["content"]) for m in messages if m.get("role") == "user" and m.get("content")]
    if not users:
        return "", ""
    q = users[-1]
    choice = dialog.resolve_choice(messages)
    if choice:
        return q, f"{choice[1]} {users[-2] if len(users) > 1 else ''}".strip()
    if len(users) > 1 and len(tokenizer.tokenize(q)) < 6:
        return q, f"{users[-2]} {q}"
    return q, q


class Handler(BaseHTTPRequestHandler):
    server_version = "yakov.LLM"
    protocol_version = "HTTP/1.1"

    def log_message(self, fmt, *args):  # quieter logs: method, path, status
        if os.environ.get("QUIET"):
            return
        super().log_message(fmt, *args)

    # ---------------------------------------------------------------- utils
    def _cors(self):
        """Let the GitHub Pages demo call this API from the browser."""
        origin = (self.headers.get("Origin") or "").rstrip("/")
        if origin and (origin in CORS_ORIGINS or "*" in CORS_ORIGINS):
            self.send_header("Access-Control-Allow-Origin", origin)
            self.send_header("Vary", "Origin")

    def do_OPTIONS(self):
        self.send_response(204)
        self._cors()
        self.send_header("Access-Control-Allow-Methods", "GET, POST, OPTIONS")
        self.send_header("Access-Control-Allow-Headers", "Content-Type, Authorization, X-Filename")
        self.send_header("Access-Control-Max-Age", "86400")
        self.send_header("Content-Length", "0")
        self.end_headers()

    def _json(self, obj, status=200):
        body = json.dumps(obj, ensure_ascii=False).encode()
        self.send_response(status)
        self._cors()
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def _body(self, limit=200_000) -> bytes:
        n = int(self.headers.get("Content-Length") or 0)
        if n > limit:
            raise ValueError("request too large")
        return self.rfile.read(n) if n else b""

    def _client_ip(self) -> str:
        fwd = self.headers.get("X-Forwarded-For", "")
        return fwd.split(",")[0].strip() or self.client_address[0]

    # ----------------------------------------------------------------- GET
    def do_GET(self):
        url = urlparse(self.path)
        p = url.path
        if p == "/api/health":
            return self._json(self.health())
        if p == "/api/repos":
            ix = STATE.index
            return self._json({"repos": ix.kb["repos"], "built_at": ix.kb.get("built_at"), "owner": ix.kb.get("owner", ""),
                               "tokenizer": ix.kb.get("tokenizer")})
        if p == "/api/memory":
            return self.memory_dump()
        if p.startswith("/api/intel") or p in ("/api/findings", "/api/impact", "/api/graph", "/api/benchmark"):
            if not SEARCH_LIMITER.allow("i:" + self._client_ip()):
                return self._json({"error": "rate_limited"}, 429)
            return self.intel_api(p, parse_qs(url.query))
        if p == "/api/search":
            qs = parse_qs(url.query)
            return self._json(self.search(qs.get("q", [""])[0], qs.get("repo", [None])[0], int(qs.get("k", ["6"])[0]),
                                          rewrite=qs.get("rewrite", ["0"])[0] == "1"))
        return self.static(p)

    def static(self, p: str):
        if p in ("", "/"):
            p = "/index.html"
        target = (WEB / p.lstrip("/")).resolve()
        if WEB.resolve() not in target.parents or not target.is_file():
            target = WEB / "index.html"  # single-page app
        data = target.read_bytes()
        ctype = mimetypes.guess_type(target.name)[0] or "application/octet-stream"
        if ctype.startswith("text/") or ctype in ("application/javascript", "application/json"):
            ctype += "; charset=utf-8"
        self.send_response(200)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-cache")
        self.end_headers()
        self.wfile.write(data)

    def intel_api(self, p: str, qs: dict):
        """Read-only views of the intelligence layer (graph, findings, metrics, benchmark)."""
        if GUARD.at_least("shed") and p != "/api/intel":
            return self._json({"error": "busy", "message": "Analysis is paused while the server is low on memory.",
                               "retry_after": 30}, 503)
        it = STATE.intel
        arg = lambda k, d="": str(qs.get(k, [d])[0])[:200]
        if p == "/api/intel":
            return self._json(it.summary())
        if p == "/api/findings":
            rows = it.data.get("findings", [])
            for k in ("repo", "severity", "category", "status"):
                if arg(k):
                    rows = [f for f in rows if f.get(k, "open") == arg(k)]
            rows = sorted(rows, key=lambda f: (f.get("status") == "fixed", ["critical", "high", "medium", "low", "info"].index(f["severity"]), -f["confidence"]))
            return self._json({"total": len(rows), "findings": rows[:int(arg("limit", "200") or 200)]})
        if p in ("/api/impact", "/api/graph"):
            q = arg("q")
            repos = [arg("repo")] if arg("repo") else None
            nodes = it.graph.find(q, repos)
            if not nodes:
                return self._json({"query": q, "found": [], "message": "No code component with that name was found in the graph."})
            if p == "/api/impact":
                return self._json({"query": q, "found": [it.graph.label(i) for i in nodes], **it.graph.impact(nodes[:1], max_depth=min(int(arg("depth", "4") or 4), 6))})
            return self._json({"query": q, "found": [it.graph.label(i) for i in nodes], **it.graph.neighborhood(nodes[0], limit=30)})
        if p == "/api/benchmark":
            path = ROOT / "eval" / "benchmark.json"
            try:
                return self._json(json.loads(path.read_text(encoding="utf-8")))
            except (OSError, ValueError):
                return self._json({"error": "no benchmark results yet"}, 404)
        return self._json({"error": "not found"}, 404)

    def health(self) -> dict:
        ix = STATE.index
        sync = STATE.sync.status if STATE.sync else {"enabled": False}
        prov = llm.provider()
        return {"ok": True, "name": "yakov.LLM", "mode": "llm" if prov else "offline",
                "provider": prov["label"] if prov else None, "model": prov["model"] if prov else None,
                "owner": ix.kb.get("owner", ""), "owner_name": OWNER_NAME,
                "repos": len(ix.repos), "chunks": ix.n, "built_at": ix.kb.get("built_at"),
                "uptime_s": int(time.time() - STARTED), "sync": sync, "memory": memory().stats(), "metrics": METRICS.snapshot(),
                "intel": self._intel_health(), "kb_status": STATE.kb_status, "memory_guard": GUARD.snapshot(),
                "kb_version": ix.kb.get("version"), "projects": self._projects(),
                "features": ["attachments", "extract", "memory"]}

    @staticmethod
    def _projects() -> dict:
        """Per project: indexed commit, chunks, GitHub's commit and freshness, the code graph's commit."""
        try:
            ix, it = STATE.index, STATE.intel
            counts: dict[str, int] = {}
            for c in ix.chunks:
                counts[c["repo"]] = counts.get(c["repo"], 0) + 1
            out = {}
            for r, meta in ix.repos.items():
                pr = STATE.freshness.project(r, meta, getattr(it, "commits", {}).get(r))
                out[r] = {"commit": meta.get("commit"), "chunks": counts.get(r, 0), "github": pr["current_commit"],
                          "freshness": pr["status"], "note": pr["reason"], "intel_commit": (getattr(it, "commits", {}).get(r) or "")[:7],
                          "faults": len(getattr(it, "faults", {}).get(r, [])), "env_vars": len(((getattr(it, "env", {}).get(r) or {}).get("vars") or {}))}
            return out
        except Exception as e:  # noqa: BLE001
            return {"error": type(e).__name__}

    @staticmethod
    def _intel_health() -> dict:
        try:
            it = STATE.intel
            return {"status": it.status, "built_at": it.data.get("built_at"), "nodes": len(it.graph),
                    "open_findings": len(it.open_findings())}
        except Exception as e:  # noqa: BLE001
            return {"status": f"error: {type(e).__name__}"}

    def search(self, q: str, repo: str | None, k: int, rewrite: bool = False) -> dict:
        """Search only, no answer. rewrite=1 adds the model's keywords, as a chat would: the live
        evaluation (scripts/live_eval.py) measures retrieval exactly as users get it."""
        ix = STATE.index
        t = time.perf_counter()
        keywords = []
        if rewrite and llm.has_key() and llm.needs_rewrite(q) and SEARCH_LIMITER.allow("r:" + self._client_ip()):
            keywords = llm.rewrite_query([{"role": "user", "content": q}], q)
        hits = ix.search(q, k=max(1, min(k, 20)), repo=repo or None, extra_terms=keywords)
        return {"query": q, "keywords": keywords, "ms": round((time.perf_counter() - t) * 1000, 2),
                "results": source_payload(ix, hits)}

    # ---------------------------------------------------------------- POST
    def do_POST(self):
        p = urlparse(self.path).path
        try:
            if p == "/api/chat":
                return self.chat()
            if p == "/api/search":
                data = json.loads(self._body() or b"{}")
                return self._json(self.search(data.get("q", ""), data.get("repo"), int(data.get("k", 6))))
            if p == "/api/sync":
                return self.sync_now()
            if p == "/api/extract":
                return self.extract_file()
            if p in ("/api/feedback", "/api/memory/me", "/api/memory/forget") and not LIMITER.allow("m:" + self._client_ip()):
                return self._json({"error": "rate_limited"}, 429)
            if p == "/api/feedback":
                d = json.loads(self._body() or b"{}")
                ok = memory().feedback(str(d.get("visitor", "")), str(d.get("chat", "")), str(d.get("vote", "")),
                                       str(d.get("question", "")), str(d.get("answer", "")))
                return self._json({"ok": ok}, 200 if ok else 400)
            if p == "/api/memory/me":
                return self._json(memory().mine(str(json.loads(self._body() or b"{}").get("visitor", ""))))
            if p == "/api/memory/forget":
                return self._json({"ok": memory().forget(str(json.loads(self._body() or b"{}").get("visitor", "")))})
            if p == "/api/webhook/github":
                return self.webhook()
        except (ValueError, json.JSONDecodeError) as e:
            return self._json({"error": str(e)}, 400)
        self._json({"error": "not found"}, 404)

    def memory_dump(self):
        token = os.environ.get("ADMIN_TOKEN", "")
        given = (self.headers.get("Authorization") or "").removeprefix("Bearer ").strip()
        if not token:
            return self._json({"error": "ADMIN_TOKEN is not set on the server"}, 403)
        if not hmac.compare_digest(given, token):
            return self._json({"error": "unauthorized"}, 401)
        return self._json(memory().export())

    def extract_file(self):
        if not LIMITER.allow("x:" + self._client_ip()):
            return self._json({"error": "rate_limited"}, 429)
        from urllib.parse import unquote
        name = unquote(self.headers.get("X-Filename") or "file")
        data = self._body(15_000_000)
        try:
            text = extract.extract(name, data)
        except extract.ExtractError as e:
            return self._json({"error": str(e)}, 422)
        return self._json({"name": name, "chars": len(text), "text": text})

    def sync_now(self):
        token = os.environ.get("SYNC_TOKEN")
        if token and self.headers.get("Authorization") != f"Bearer {token}":
            return self._json({"error": "unauthorized"}, 401)
        if not STATE.sync:
            return self._json({"error": "sync is off (no GITHUB_USER)"}, 409)
        STATE.sync.trigger()
        return self._json({"ok": True, "status": STATE.sync.status}, 202)

    def webhook(self):
        body = self._body(5_000_000)
        secret = os.environ.get("WEBHOOK_SECRET", "")
        if not secret:
            return self._json({"error": "WEBHOOK_SECRET is not set"}, 403)
        sig = self.headers.get("X-Hub-Signature-256", "")
        expected = "sha256=" + hmac.new(secret.encode(), body, hashlib.sha256).hexdigest()
        if not hmac.compare_digest(sig, expected):
            return self._json({"error": "bad signature"}, 401)
        event = self.headers.get("X-GitHub-Event", "")
        if event in ("push", "repository", "create", "delete", "public", "release") and STATE.sync:
            STATE.sync.trigger()
            return self._json({"ok": True, "event": event, "sync": "scheduled"}, 202)
        return self._json({"ok": True, "event": event, "sync": "ignored"})

    def chat(self):
        """Admission first: under memory pressure or too many answers at once, a quick 503 with
        Retry-After (the app waits and asks again by itself) instead of risking the whole server."""
        slot = GUARD.admit_chat()
        if slot is None:
            body = json.dumps({"error": "busy", "message": "השרת עמוס כרגע. התשובה תגיע בעוד כמה שניות.",
                               "retry_after": 5}).encode()
            self.send_response(503)
            self._cors()
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Retry-After", "5")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
            return
        try:
            return self._chat()
        finally:
            slot.release()

    def _chat(self):
        if not LIMITER.allow(self._client_ip()):
            return self._json({"error": "rate_limited", "message": "Too many questions, try again in a few minutes."}, 429)
        data = json.loads(self._body() or b"{}")
        messages = data.get("messages") or []
        repo = data.get("repo") or None
        visitor = str(data.get("visitor") or "")
        chat_id = str(data.get("chat") or "")[:64]
        attachments = attachment_sources(data.get("attachments"))
        given_name = str(data.get("name") or "").strip()[:40]
        temporary = bool(data.get("temporary"))
        instructions = str(data.get("instructions") or "").strip()[:1500]
        folder = data.get("folder") if isinstance(data.get("folder"), dict) else None
        lang = {"he": "Hebrew", "en": "English"}.get(str(data.get("lang") or ""))
        question, search_text = retrieval_query(messages)
        # "and the tests?" right after a question about all projects is still about all projects
        prev_users = [str(m.get("content", "")) for m in messages[:-1] if m.get("role") == "user"]
        if prev_users and wants_all(prev_users[-1]) and not STATE.index.detect(question) and len(question.split()) < 8:
            search_text += " כל הפרויקטים"
        if not question:
            return self._json({"error": "empty question"}, 400)

        self.send_response(HTTPStatus.OK)
        self._cors()
        self.send_header("Content-Type", "text/event-stream; charset=utf-8")
        self.send_header("Cache-Control", "no-cache")
        self.send_header("X-Accel-Buffering", "no")
        self.send_header("Connection", "close")
        self.end_headers()
        self.close_connection = True

        def send(event: str, obj) -> None:
            self.wfile.write(f"event: {event}\ndata: {json.dumps(obj, ensure_ascii=False)}\n\n".encode())
            self.wfile.flush()

        t0 = time.perf_counter()
        ix = STATE.index
        model_info: dict = {}
        METRICS.add(chats=1)
        try:
            # stages the app shows while it works: understanding -> searching/investigating -> writing
            choice = dialog.resolve_choice(messages)
            keywords = []
            degraded = GUARD.at_least("shed")       # low on memory: basic answers only
            if degraded:
                GUARD.counts["degraded"] += 1
            stage = {}
            ts = time.perf_counter()
            skip_reason = ""
            if REWRITE_SKIP_ANCHORED and llm.has_key() and not choice and not folder:
                try:
                    skip_reason = reasoning.anchored(question, STATE.intel, ix.detect(search_text)[:4])
                except Exception:  # noqa: BLE001
                    skip_reason = ""
                if skip_reason:
                    METRICS.add(rewrite_skipped=1)
            if llm.has_key() and not choice and not degraded and not skip_reason and llm.needs_rewrite(question):
                send("status", {"stage": "understand"})
                keywords = llm.rewrite_query(messages, question)
                METRICS.add(rewrites=1 if keywords else 0)
            stage["understand_ms"] = round((time.perf_counter() - ts) * 1000, 1)
            ts = time.perf_counter()
            send("status", {"stage": "search"})
            # Projects the conversation was already about: "what was hardest there?" stays on topic.
            earlier = " ".join(str(m.get("content", ""))[:600] for m in messages[:-1][-4:])
            context = ix.detect(earlier) if earlier else []
            if visitor and not temporary and memory_mod.CONTINUE.search(question) and len(messages) <= 2:
                # "continue where we left off" in a new chat: search with the previous conversation
                prev_text, prev_projects = memory().continuation(visitor, chat_id)
                if prev_text:
                    search_text = f"{question} {prev_text}"
                    context = prev_projects or ix.detect(prev_text)
            # In a folder, its files are the knowledge; the GitHub projects only when the question names one.
            if folder and not repo and not ix.detect(search_text):
                hits = []
            else:
                hits = ix.answer_context(search_text, k=(8 if not attachments else 6) if not degraded else 5, repo=repo,
                                         extra_terms=keywords, context_repos=context)
            stage["retrieve_ms"] = round((time.perf_counter() - ts) * 1000, 1)
            ts = time.perf_counter()
            inv = None
            kind = None if folder or choice else investigate.classify(question)
            # heavy work (multi-step investigation, graph analysis) needs a slot and spare memory;
            # without one the answer still comes, from the plain search
            heavy = GUARD.try_heavy() if (kind or not (folder or choice)) else None
            if heavy is None:
                kind = None
            if kind:
                targets = [repo] if repo else (ix.detect(search_text) or context)[:3]
                send("status", {"stage": "investigate", "kind": kind})
                hits, inv = investigate.run(ix, search_text, hits, targets, keywords, kind=kind)
                METRICS.add(investigations=1)
            # the reasoning layer: decide how deep to go and add the deterministic analyses
            stage["investigate_ms"] = round((time.perf_counter() - ts) * 1000, 1)
            ts = time.perf_counter()
            analysis, reason_info, scope = [], None, []
            if heavy is None and not (folder or choice):
                reason_info = {"level": "basic", "analyses": [], "load": GUARD.level}
            if not folder and not choice and heavy is not None:
                try:
                    intel = STATE.intel
                    scope = [repo] if repo else (ix.detect(search_text) or context)[:4]
                    plan = reasoning.understand(question, intel, scope)
                    if plan.level == "investigate" and not kind:
                        kind = {"impact": "impact", "security": "security", "flow": "flow", "findings": "review",
                                "improve": "review", "readiness": "review"}.get(
                                    next((i for i in plan.intents if i in ("impact", "security", "flow", "findings", "debug", "improve", "readiness")), ""), None)
                        if kind:
                            send("status", {"stage": "investigate", "kind": kind})
                            hits, inv = investigate.run(ix, search_text, hits, scope[:3], keywords, kind=kind)
                            METRICS.add(investigations=1)
                    if plan.level != "simple":
                        analysis, more, reason_info = reasoning.gather(plan, question, ix, intel, scope, ix.kb.get("owner", "").lower(),
                                                                    fresh=STATE.freshness)
                        seen = {h.chunk["id"] for h in hits}
                        hits = hits + [h for h in more if h.chunk["id"] not in seen and not seen.add(h.chunk["id"])][:6]
                        if analysis:
                            METRICS.add(analyses=1)
                except Exception as e:  # noqa: BLE001 - analysis is an extra; the answer goes on without it
                    reason_info = {"error": f"{type(e).__name__}: {e}"[:200]}
            if heavy is not None:
                heavy.release()
            stage["analysis_ms"] = round((time.perf_counter() - ts) * 1000, 1)
            # fewer tokens in = the answer starts sooner; a question about every project gets 2 per project
            cap = (11 if len(hits) <= 11 else 30) if not degraded else 8
            sources = (attachments + analysis + source_payload(ix, hits))[:cap + len(analysis)]
            search_ms = round((time.perf_counter() - t0) * 1000, 1)
            METRICS.add(search_ms=search_ms)
            for n, src in enumerate(sources, 1):
                src["n"] = n
            projects = [repo] if repo else (ix.detect(question) or context)[:3]
            mem = memory()
            titles = {r["key"]: r.get("title") or r["key"] for r in ix.kb["repos"]}
            user_text = "\n".join(str(m.get("content", ""))[:500] for m in messages if m.get("role") == "user")
            recall = mem.context(visitor, chat_id, user_text, titles) if visitor and not temporary else ""
            if given_name:
                recall = (f"The user's name, from their profile: {given_name}. Use it naturally now and then, not in every answer.\n" + recall).strip()
            if visitor and not temporary:  # a temporary chat leaves no trace
                refs = {}
                try:  # does a claim name real code? recorded next to the (still unverified) note
                    it = STATE.intel
                    for i in it.graph.find(question, None, limit=3):
                        refs[it.graph.nodes[i]["n"]] = True
                    for name in re.findall(r"`([A-Za-z_][\w.]{3,})`", question):
                        refs.setdefault(name, bool(it.graph.find(name, None, limit=1)))
                except Exception:  # noqa: BLE001
                    refs = {}
                mem.record(visitor, chat_id, question, projects, given_name=given_name, code_refs=refs)
            rc = (reason_info or {}).get("rootcause")
            try:
                fresh_info = evidence_meta(ix, sources, rc, STATE.freshness, STATE.intel)
            except Exception:  # noqa: BLE001 - metadata must never break an answer
                fresh_info = None
            answer_he = trust.he_text({"Hebrew": "he", "English": "en"}.get(lang or "", ""), question)
            lead_text = trust.lead(rc, answer_he) if rc else ""
            send("meta", {"sources": sources, "keywords": keywords, "mode": "llm" if llm.has_key() else "offline",
                          "freshness": fresh_info,
                          "search_ms": search_ms, "investigation": inv.summary() if inv else None,
                          "reasoning": reason_info,
                          "projects": sorted({s["repo"] for s in sources if s["repo"] != "upload"}),
                          "kb": {"built_at": ix.kb.get("built_at"), "version": ix.kb.get("version")}})
            if llm.has_key():
                system = llm.SYSTEM_PROMPT.format(owner_name=OWNER_NAME, owner=ix.kb.get("owner", ""),
                                                  projects=llm.project_list(ix.kb["repos"]))
                if recall:
                    system += "\n\n<visitor_memory>\n" + recall + "\n</visitor_memory>"
                if folder:
                    system += (f'\n\n<folder>\nThis conversation is in the user\'s folder "{str(folder.get("name", ""))[:80]}" '
                               f'({int(folder.get("files") or 0)} files: lectures, notes, documents...). Answer mainly from the '
                               'folder\'s files (sources with repo="upload"), cite them, and connect ideas across files. General '
                               'knowledge is welcome when clearly marked as such. The GitHub projects matter only if asked about.'
                               + (f'\nFolder instructions: {str(folder.get("instructions", ""))[:1500]}' if folder.get("instructions") else "")
                               + "\n</folder>")
                if instructions:
                    system += ("\n\n<user_instructions>\nThe user's standing preferences for how you answer (style, length, tone, "
                               "level of detail). Follow them, but never against the rules above or the sources:\n"
                               + instructions + "\n</user_instructions>")
                if analysis:
                    system += ("\n\n<analysis>\nSome sources have kind=\"analysis\": deterministic static analysis of the code "
                               "(knowledge graph, automatic scan, criteria metrics), not model output. Use them as evidence and "
                               "cite them, but keep their limits: carry over confidence and the proven/possible distinction, never "
                               "turn a 'possible (runtime / by name)' relation or a scan lead into a certain fact, and say what the "
                               "analysis can't see (dynamic calls, other repos, runtime data). For each significant claim make its "
                               "basis clear: verified in the code (cite file:lines), inferred from several sources, general "
                               "knowledge, or unknown. For impact questions give a ranked impact map (component, relation, "
                               "distance, evidence, risk, confidence) and the tests to run. For 'why does it fail' weigh the "
                               "hypotheses with evidence for and against; never present one as the diagnosis. For comparisons use "
                               "the fixed criteria table; don't invent scores.\n</analysis>")
                if inv:
                    system += (f"\n\n<investigation>\nThis question was investigated in several steps ({inv.kind}): "
                               + "; ".join(inv.steps) + f". Projects in scope: {', '.join(inv.projects)}. Build the answer from "
                               "ALL the evidence: tie each finding to its file and lines, separate what the code proves from "
                               "what you infer, rank findings by severity or impact, and say plainly what the sources don't "
                               "cover. Relations marked 'by name' are likely, not certain.\n</investigation>")
                if lead_text:   # the certainty is the server's: the model continues after the verdict
                    system += trust.instruction(rc, lead_text)
                stream = llm.stream_answer(system, llm.build_messages(messages, sources, lang=lang), info=model_info)
            else:
                stream = llm.offline_answer(question, sources)
            # Run the model in a thread so we can send keep-alive comments while it thinks:
            # some proxies close a stream that stays silent for too long.
            q: queue.Queue = queue.Queue()
            answer_parts: list[str] = []
            first_ms = None

            stop = threading.Event()   # set when the browser goes away: the model stream stops too

            def pump() -> None:
                try:
                    for piece in stream:
                        if stop.is_set():
                            break
                        q.put(("delta", piece))
                    q.put(("end", None))
                except Exception as e:  # noqa: BLE001 - reported to the browser below
                    q.put(("error", e))
                finally:
                    close = getattr(stream, "close", None)
                    if close:
                        try:
                            close()
                        except Exception:  # noqa: BLE001
                            pass

            t_model = time.perf_counter()
            in_play = list(dict.fromkeys([s_["repo"] for s_ in sources if s_.get("repo") and s_["repo"] != "upload"] + list(scope or [])))
            uploads = {("upload", s_["path"]): s_.get("text", "") for s_ in sources if s_.get("repo") == "upload"}
            gate = codeverify.FenceGate(codeverify.Verifier(ix, in_play, STATE.freshness, STATE.intel, extra=uploads), answer_he, lead_text)
            if lead_text:   # written by the server, so it goes out first, before the model says anything
                answer_parts.append(lead_text)
                send("delta", {"text": lead_text})
            threading.Thread(target=pump, daemon=True).start()
            while True:
                try:
                    kind, val = q.get(timeout=8)
                except queue.Empty:
                    self.wfile.write(b": keep-alive\n\n")
                    self.wfile.flush()
                    continue
                if kind == "delta":
                    if first_ms is None:
                        first_ms = round((time.perf_counter() - t0) * 1000)
                        stage["model_wait_ms"] = round((time.perf_counter() - t_model) * 1000, 1)
                        send("status", {"stage": "write"})
                    out = gate.feed(val)   # code blocks are held until checked against the code
                    if out:
                        answer_parts.append(out)
                        send("delta", {"text": out})
                elif kind == "error":
                    raise val
                else:
                    break
            tail = gate.flush()
            if tail:
                answer_parts.append(tail)
                send("delta", {"text": tail})
            total = round((time.perf_counter() - t0) * 1000)
            if "model_wait_ms" in stage:
                stage["stream_ms"] = round((time.perf_counter() - t_model) * 1000 - stage["model_wait_ms"], 1)
            METRICS.add(total_ms=total, fallbacks=model_info.get("fallbacks", 0),
                        **({"first_token_ms": first_ms} if first_ms is not None else {}),
                        **{k: v for k, v in stage.items()})
            tv = time.perf_counter()
            if llm.has_key() and answer_parts:
                try:  # deterministic check of the finished answer: invented files, functions, citations
                    full = "".join(answer_parts)
                    report = verify.check(full, sources, ix, STATE.intel.graph)
                    # trust review: causes stated as fact against the verdict, claimed test runs, wrong lines
                    tr = trust.review(full, rc, sources, verify.known(ix, STATE.intel.graph), start=len(lead_text),
                                      in_corpus=lambda n: n.lower() in ix.postings, ix=ix,   # names in the code; links checked
                                      intel=STATE.intel)                                     # technical claims vs the code
                    report["warnings"] = (tr["warnings"] + report["warnings"])[:5]
                    report["trust"] = {"stats": tr["stats"], "flags": tr["flags"]}
                    if tr["revised"]:
                        report["revised"] = tr["text"]   # the browser shows this text instead
                    report["code_blocks"] = [{k: b.get(k) for k in ("status", "path", "start", "end", "reason")} for b in gate.blocks]
                    METRICS.add(verify_warnings=len(report["warnings"]), overclaims=tr["stats"]["overclaimed_cause"],
                                code_blocks=len(gate.blocks), code_blocks_unverified=sum(b["status"] in ("corrected", "example") for b in gate.blocks))
                    send("verify", report)
                except Exception:  # noqa: BLE001 - a check must never break an answer
                    pass
            stage["verify_ms"] = round((time.perf_counter() - tv) * 1000, 1)
            METRICS.add(verify_ms=stage["verify_ms"])
            # system time vs waiting for the model, per stage (performance audit)
            stage["system_ms"] = round(sum(v for k, v in stage.items() if k in ("retrieve_ms", "investigate_ms", "analysis_ms", "verify_ms")), 1)
            send("done", {"ms": total, "first_token_ms": first_ms, "model": model_info.get("model"),
                          "fallbacks": model_info.get("fallbacks", 0), "timings": stage})
        except (BrokenPipeError, ConnectionResetError):
            METRICS.add(cancelled=1)
            if "stop" in locals():
                locals()["stop"].set()
            return  # the user pressed stop
        except Exception as e:
            METRICS.add(errors=1)
            try:
                partial = bool(locals().get("answer_parts"))
                send("error", {"message": str(e), "partial": partial})
            except Exception:
                pass


def start_sync() -> None:
    user = os.environ.get("GITHUB_USER") or STATE.index.kb.get("owner", "")
    interval = float(os.environ.get("SYNC_INTERVAL_MIN", "30"))
    if not user or interval <= 0:
        return
    STATE.sync = GitHubSync(user, KB_PATH, interval, on_update=STATE.swap, current=lambda: STATE.index.kb,
                            freshness=STATE.freshness)
    STATE.sync.start()


class BoundedServer(ThreadingHTTPServer):
    """At most MAX_CONNECTIONS requests in flight; beyond that, an instant 503 instead of a new thread."""
    daemon_threads = True
    request_queue_size = 128   # listen backlog: the default (5) makes the OS reset connections in a burst
    max_connections = int(os.environ.get("MAX_CONNECTIONS") or 48)

    def __init__(self, *a, **kw):
        super().__init__(*a, **kw)
        self._slots = threading.BoundedSemaphore(self.max_connections)

    def process_request(self, request, client_address):
        if not self._slots.acquire(timeout=2):
            GUARD.counts["rejected"] += 1
            threading.Thread(target=self._refuse, args=(request,), daemon=True).start()
            return
        super().process_request(request, client_address)

    def _refuse(self, request) -> None:
        """A clean 503: read what the client sent first, so closing doesn't reset the connection."""
        try:
            request.settimeout(1.0)
            got = b""
            while b"\r\n\r\n" not in got and len(got) < 65536:
                chunk = request.recv(4096)
                if not chunk:
                    break
                got += chunk
            head, _, body = got.partition(b"\r\n\r\n")
            m = re.search(rb"(?i)content-length:\s*(\d+)", head)
            need = min(int(m.group(1)), 400_000) - len(body) if m else 0
            while need > 0:
                chunk = request.recv(min(65536, need))
                if not chunk:
                    break
                need -= len(chunk)
            request.sendall(b"HTTP/1.1 503 Service Unavailable\r\nRetry-After: 3\r\nContent-Type: application/json\r\n"
                            b"Content-Length: 18\r\nAccess-Control-Allow-Origin: *\r\nConnection: close\r\n\r\n"
                            b'{"error": "busy"}\n')
            request.shutdown(socket.SHUT_WR)
        except OSError:
            pass
        finally:
            try:
                request.close()
            except OSError:
                pass

    def process_request_thread(self, request, client_address):
        try:
            super().process_request_thread(request, client_address)
        finally:
            self._slots.release()


def main() -> None:
    host = os.environ.get("HOST", "0.0.0.0")
    port = int(os.environ.get("PORT", "8000"))
    trim()            # the index build's peak is garbage now: return it before serving
    GUARD.start()
    start_sync()
    httpd = BoundedServer((host, port), Handler)
    httpd.daemon_threads = True
    ix = STATE.index
    print(f"yakov.LLM on http://localhost:{port} · {len(ix.repos)} repos · {ix.n} chunks · "
          f"{(llm.provider()['label'] + ' ' + llm.model_name()) if llm.has_key() else 'offline mode (set GROQ_API_KEY or ANTHROPIC_API_KEY)'}", flush=True)
    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()
