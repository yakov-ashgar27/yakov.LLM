"""No leaks between conversations or visitors, under concurrency.

    python scripts/isolation_test.py

Starts the real server (isolated: temp knowledge base and memory, a recording fake model) and:
1. 8 visitors, each with a secret name and a secret project codename, talk at the same time
   (several requests of the same visitor in parallel too);
2. one more visitor shares a secret only in a temporary chat;
3. everyone asks follow-ups ("what's my name? what did I ask before?"), concurrently.
Every request the model receives is checked: its system prompt and messages may contain the
secrets of the visitor who sent it and of nobody else, and never a temporary chat's secret.
Writes eval/v32/isolation.json; exit code 1 on any leak.
"""
from __future__ import annotations

import json
import os
import random
import shutil
import socket
import subprocess
import sys
import tempfile
import threading
import time
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
SEEN: list[dict] = []
LOCK = threading.Lock()


class Recorder(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, *a):
        pass

    def do_POST(self):
        body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        with LOCK:
            SEEN.append(body)
        if not body.get("stream"):
            out = json.dumps({"choices": [{"message": {"content": "[]"}}]}).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(out)))
            self.end_headers()
            self.wfile.write(out)
            return
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream")
        self.send_header("Connection", "close")
        self.end_headers()
        self.close_connection = True
        time.sleep(random.uniform(0.05, 0.3))
        self.wfile.write(b'data: {"choices": [{"delta": {"content": "ok [1]."}}]}\n\ndata: [DONE]\n\n')


def free_port() -> int:
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    p = s.getsockname()[1]
    s.close()
    return p


def chat(url, visitor, chat_id, text, name=None, temporary=False, history=None):
    msgs = (history or []) + [{"role": "user", "content": text}]
    body = {"messages": msgs, "visitor": visitor, "chat": chat_id, "temporary": temporary}
    if name:
        body["name"] = name
    req = urllib.request.Request(url + "/api/chat", data=json.dumps(body).encode(), headers={"Content-Type": "application/json"})
    with urllib.request.urlopen(req, timeout=120) as r:
        return r.read().decode("utf-8", "replace")


def main() -> int:
    tmp = Path(tempfile.mkdtemp(prefix="yakov-isolation-"))
    for f in ("kb.json", "intel.json"):
        shutil.copyfile(ROOT / "data" / f, tmp / f)
    model = ThreadingHTTPServer(("127.0.0.1", 0), Recorder)
    model.daemon_threads = True
    threading.Thread(target=model.serve_forever, daemon=True).start()
    port = free_port()
    env = {**os.environ, "PORT": str(port), "HOST": "127.0.0.1", "KB_PATH": str(tmp / "kb.json"), "MEMORY_PATH": str(tmp / "memory.json"),
           "SYNC_INTERVAL_MIN": "0", "RATE_LIMIT": "1000000", "GEMINI_API_KEY": "fake", "ANTHROPIC_API_KEY": "", "GROQ_API_KEY": "",
           "FAKE_MODEL_URL": f"http://127.0.0.1:{model.server_address[1]}", "SRC_DIR": "/tmp/fresh2"}
    log = open(tmp / "server.log", "w")
    srv = subprocess.Popen([sys.executable, str(ROOT / "scripts" / "_isolated_server.py")], cwd=ROOT, env=env, stdout=log, stderr=log)
    url = f"http://127.0.0.1:{port}"
    for _ in range(240):
        try:
            urllib.request.urlopen(url + "/api/health", timeout=2)
            break
        except OSError:
            time.sleep(0.5)
    rnd = random.Random(7)
    visitors = {f"visitor{i:02d}x{rnd.randrange(10**6)}": {"name": f"Zorbel{i}q{rnd.randrange(10**5)}",
                                                           "code": f"CODENAME-{rnd.randrange(10**8)}"} for i in range(8)}
    temp_v, temp_secret = "visitorTEMPx1", f"TEMPSECRET-{rnd.randrange(10**8)}"
    errors = []

    def phase1(v):
        s = visitors[v]
        try:
            with ThreadPoolExecutor(4) as ex:   # the same visitor, several requests at once
                list(ex.map(lambda i: chat(url, v, f"{v}-c{i}", f"My project codename is {s['code']}. How does Bomberman's enemy AI work? #{i}",
                                           name=s["name"]), range(4)))
        except Exception as e:  # noqa: BLE001
            errors.append(f"{v}: {e}")

    with ThreadPoolExecutor(9) as ex:
        list(ex.map(phase1, visitors))
        ex.submit(chat, url, temp_v, "tmp1", f"secret for this temporary chat only: {temp_secret}. Summarize DocMind.", None, True).result()
    n_before = len(SEEN)

    def phase2(v):
        s = visitors.get(v, {"name": None})
        try:
            for i in range(3):
                chat(url, v, f"{v}-later{i}", f"[req:{v}:{i}] What is my name, and what did I ask you before?", name=s["name"])
        except Exception as e:  # noqa: BLE001
            errors.append(f"{v}: {e}")

    with ThreadPoolExecutor(10) as ex:
        list(ex.map(phase2, list(visitors) + [temp_v]))
    srv.terminate()

    leaks, checked = [], 0
    for body in SEEN:
        if not body.get("stream"):
            continue
        blob = json.dumps(body, ensure_ascii=False)
        owner = next((v for v in visitors if v in json.dumps(body.get("messages", [])[-1:], ensure_ascii=False)
                      or visitors[v]["code"] in json.dumps(body.get("messages", [])[-1:], ensure_ascii=False)), None)
        if owner is None and temp_v in blob:
            owner = temp_v
        checked += 1
        for v, s in visitors.items():
            if v != owner and (s["name"] in blob or s["code"] in blob):
                leaks.append({"request_of": owner, "contains_secret_of": v})
        if temp_secret in blob and "temporary chat only" not in json.dumps(body.get("messages", [])[-1:], ensure_ascii=False):
            leaks.append({"request_of": owner, "contains": "temporary chat secret"})
    recalled = sum(1 for body in SEEN[n_before:] if body.get("stream") and any(
        s["name"] in json.dumps(body, ensure_ascii=False) for s in visitors.values()))
    report = {"visitors": len(visitors) + 1, "model_requests_checked": checked, "leaks": leaks, "errors": errors,
              "own_memory_recalled_in_followups": recalled, "ok": not leaks and not errors}
    (ROOT / "eval" / "v32" / "isolation.json").write_text(json.dumps(report, indent=1))
    print(json.dumps(report, indent=1))
    return 0 if report["ok"] else 1


if __name__ == "__main__":
    sys.exit(main())
