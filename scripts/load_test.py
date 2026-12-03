"""Load and endurance test: many users at once for a long time, measuring the server's memory.

    python scripts/load_test.py --users 24 --seconds 180

Starts the real server against a fake model that streams slowly (like a busy free tier), then
runs N simulated users for the given time. Each user picks questions of every kind: simple,
impact analysis, all projects, investigations, big attachments, follow-ups, and some users
hang up mid-answer. The server's resident memory is sampled every 0.25 s.

Pass criteria (exit code 1 otherwise):
  * peak memory stays under the guard's WARN level (55% of the 512 MB limit);
  * no request fails except controlled 503s (busy) - never a dropped connection or a 5xx crash;
  * no leak: memory in the last third of the run is not more than LEAK_MB above the middle third;
  * the server still answers /api/health at the end.
"""
from __future__ import annotations

import argparse
import json
import os
import random
import socket
import statistics
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
LEAK_MB = 25

QUESTIONS = [
    "How does the Bomberman enemy chase the player?",
    "מה יושפע אם אשנה את resolve_choice?",
    "What breaks if I change Index.search?",
    "Which of my projects is closest to production, and why?",
    "נתח את כל הפרויקטים שלי ותמצא את שלוש הבעיות ההנדסיות החשובות ביותר",
    "מבנה נתונים של כל הפרויקטים",
    "Where are the security risks in DocMind?",
    "למה העלאת מסמך ב-DocMind נכשלת?",
    "השווה בין bomberman ל-the map lies",
    "איך מריצים את FitVision מקומית?",
    "Which components could be reused across my projects?",
    "who calls parseSSE",
    'I get the error "refusing to write an invalid intel store" in yakov.LLM. Why?',
    "Why would data not be saved in DocMind?",
    "How does the FitVision web app boot in the browser?",
    "למה FitVision עובד אצלי מקומית ונכשל בפרודקשן?",
]


class SlowModel(BaseHTTPRequestHandler):
    """Anthropic-style API that streams ~40 pieces over ~2 s, like a real model under load."""

    def log_message(self, *a):
        pass

    def do_POST(self):
        body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        if not body.get("stream"):
            out = json.dumps({"content": [{"type": "text", "text": '["search", "index"]'}]}).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(out)))
            self.end_headers()
            self.wfile.write(out)
            return
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream")
        self.end_headers()
        try:
            self.wfile.write(b'event: message_start\ndata: {"type": "message_start"}\n\n')
            for i in range(40):
                time.sleep(random.uniform(0.02, 0.08))
                e = {"type": "content_block_delta", "delta": {"type": "text_delta", "text": f"part {i} of the answer [1]. "}}
                self.wfile.write(f"event: content_block_delta\ndata: {json.dumps(e)}\n\n".encode())
                self.wfile.flush()
            self.wfile.write(b'event: message_stop\ndata: {"type": "message_stop"}\n\n')
        except OSError:
            pass


def free_port() -> int:
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    p = s.getsockname()[1]
    s.close()
    return p


def rss(pid: int) -> float:
    try:
        with open(f"/proc/{pid}/status") as f:
            for line in f:
                if line.startswith("VmRSS:"):
                    return int(line.split()[1]) / 1024
    except OSError:
        return 0.0
    return 0.0


def chat(url: str, q: str, user: int, hang_up: bool, attach: bool) -> tuple[str, float]:
    payload = {"messages": [{"role": "user", "content": q}], "visitor": f"load-{user}", "chat": f"c{user}-{random.randint(0, 3)}"}
    if attach:  # a big attachment, as the browser sends it (already cut into excerpts)
        payload["attachments"] = [{"name": f"notes{i}.md", "start": 1, "end": 80, "text": ("lecture notes " * 300)[:3500]}
                                  for i in range(10)]
    req = urllib.request.Request(url + "/api/chat", data=json.dumps(payload).encode(), headers={"Content-Type": "application/json"})
    t0 = time.time()
    try:
        with urllib.request.urlopen(req, timeout=90) as r:
            if hang_up:
                r.read(300)       # read the start, then drop the connection like a closed tab
                return "hung_up", time.time() - t0
            text = r.read().decode("utf-8", "replace")
            return ("ok" if "event: done" in text else "incomplete"), time.time() - t0
    except urllib.error.HTTPError as e:
        return f"http_{e.code}", time.time() - t0
    except Exception as e:  # noqa: BLE001
        return f"error_{type(e).__name__}", time.time() - t0


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--users", type=int, default=24)
    ap.add_argument("--seconds", type=int, default=180)
    args = ap.parse_args()

    model = ThreadingHTTPServer(("127.0.0.1", 0), SlowModel)
    threading.Thread(target=model.serve_forever, daemon=True).start()
    port = free_port()
    env = {**os.environ, "PORT": str(port), "HOST": "127.0.0.1", "SYNC_INTERVAL_MIN": "0", "RATE_LIMIT": "100000",
           "ANTHROPIC_API_KEY": "load-test", "ANTHROPIC_BASE_URL": f"http://127.0.0.1:{model.server_address[1]}",
           "GEMINI_API_KEY": "", "GROQ_API_KEY": "", "MEMORY_PATH": str(Path("/tmp") / f"load-mem-{port}.json")}
    srv = subprocess.Popen([sys.executable, "-m", "yakovllm"], cwd=ROOT, env=env, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    url = f"http://127.0.0.1:{port}"
    for _ in range(120):
        try:
            urllib.request.urlopen(url + "/api/health", timeout=2)
            break
        except Exception:  # noqa: BLE001
            time.sleep(0.5)
    start_mb = rss(srv.pid)
    samples: list[tuple[float, float]] = []
    stop = threading.Event()

    def sampler():
        t0 = time.time()
        while not stop.is_set():
            samples.append((time.time() - t0, rss(srv.pid)))
            time.sleep(0.25)
    threading.Thread(target=sampler, daemon=True).start()

    results: list[tuple[str, float]] = []
    lock = threading.Lock()
    end = time.time() + args.seconds

    def user(n: int):
        rnd = random.Random(n)
        while time.time() < end:
            r = chat(url, rnd.choice(QUESTIONS), n, hang_up=rnd.random() < 0.12, attach=rnd.random() < 0.2)
            with lock:
                results.append(r)
            if r[0].startswith("http_503"):
                time.sleep(2)  # what the app does: wait, then ask again
            time.sleep(rnd.uniform(0.2, 1.5))
            if rnd.random() < 0.1:  # someone opens the dashboard
                for p in ("/api/intel", "/api/findings?limit=200", "/api/impact?q=resolve_choice"):
                    try:
                        urllib.request.urlopen(url + p, timeout=20).read()
                    except Exception:  # noqa: BLE001
                        pass

    threads = [threading.Thread(target=user, args=(i,)) for i in range(args.users)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    time.sleep(2)
    stop.set()
    try:
        health = json.load(urllib.request.urlopen(url + "/api/health", timeout=10))
        alive = True
    except Exception:  # noqa: BLE001
        health, alive = {}, False
    srv.terminate()
    model.shutdown()

    mbs = [m for _, m in samples if m]
    peak = max(mbs) if mbs else 0
    third = max(1, len(mbs) // 3)
    mid, last = statistics.mean(mbs[third:2 * third]), statistics.mean(mbs[2 * third:])
    counts: dict[str, int] = {}
    for status, _ in results:
        counts[status] = counts.get(status, 0) + 1
    lat = sorted(d for s, d in results if s == "ok")
    g = health.get("memory_guard", {})
    warn = g.get("warn_mb") or 512 * 0.55
    bad = {k: v for k, v in counts.items() if k not in ("ok", "hung_up", "http_503")}
    report = {"users": args.users, "seconds": args.seconds, "requests": len(results), "outcomes": counts,
              "memory_mb": {"start": round(start_mb), "peak": round(peak), "mean_middle_third": round(mid),
                            "mean_last_third": round(last), "warn_threshold": warn, "limit": 512},
              "latency_s": {"p50": round(lat[len(lat) // 2], 2) if lat else None,
                            "p95": round(lat[int(len(lat) * 0.95)], 2) if lat else None},
              "guard": {k: g.get(k) for k in ("level", "peak_mb", "trims", "deferred", "degraded", "rejected", "busy")},
              "alive_at_end": alive}
    print(json.dumps(report, ensure_ascii=False, indent=1))
    fails = []
    if peak >= warn:
        fails.append(f"peak {peak:.0f} MB reached the WARN level {warn} MB")
    if bad:
        fails.append(f"uncontrolled failures: {bad}")
    if last - mid > LEAK_MB:
        fails.append(f"memory kept growing: {mid:.0f} -> {last:.0f} MB")
    if not alive:
        fails.append("server did not answer /api/health at the end")
    print("PASS" if not fails else "FAIL: " + "; ".join(fails))
    out = ROOT / "eval" / "load_test.json"
    out.write_text(json.dumps({**report, "pass": not fails, "failures": fails,
                               "measured_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())}, ensure_ascii=False, indent=1))
    return 1 if fails else 0


if __name__ == "__main__":
    sys.exit(main())
