"""Endurance test: the real server for an hour (or more) under phased load with injected faults.

    python scripts/endurance.py --minutes 60 --src /path/to/checkouts

Isolated: temp copies of the knowledge base and analysis store, temp visitor memory, a fake
Gemini (same provider code path) and local checkouts instead of GitHub - production is never touched.

Phases (fractions of the run): 10 users simple+mixed -> 25 users -> 40 users with deep
investigations -> 10 users -> idle (recovery). Throughout:
  * the model fails on purpose: 429 / 503 on the main model, hangs past the first-token timeout,
    streams cut mid-answer, failing query rewrites;
  * every 6 minutes a real sync re-indexes one project and swaps the live index under load;
  * ~12% of users hang up mid-answer; some send big attachments; some open the dashboard APIs.
Measured every second: RSS, CPU; per request: outcome and latency. Results: eval/endurance.json.
"""
from __future__ import annotations

import argparse
import json
import os
import random
import shutil
import socket
import statistics
import subprocess
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "scripts"))
from load_test import QUESTIONS, chat, free_port, rss  # noqa: E402

DEEP = ["מה יושפע אם אשנה את resolve_choice?", "Where are the security risks in DocMind?",
        "נתח את כל הפרויקטים שלי ותמצא את שלוש הבעיות ההנדסיות החשובות ביותר",
        "למה העלאת מסמך ב-DocMind נכשלת?", "What breaks if I change Index.search?",
        "Which of my projects is closest to production, and why?", "who calls build_messages and what depends on it?",
        # 3.2: evidence checked against newer code, environment debugging, JS/TS error handling
        'I get the error "no Phase 2 connector for" in FeatureLedger. Why?', 'Why does PulsePort fail with "rates must be in (0, 1)"?',
        "FitVision works on my machine but fails after I deploy it. Where should I look?",
        "בפרודקשן ה-frontend של GuardStream פונה לכתובת API לא נכונה. למה?",
        "Which async calls in DocMind can fail without a try/catch around them?",
        'למה WiFi-Doctor נכשל עם "Unknown chos mode"?']
FAULTS = {"429": 0.06, "503": 0.03, "hang": 0.015, "cut": 0.02, "rewrite_500": 0.05}
STATS = {k: 0 for k in FAULTS} | {"streams": 0}


class FaultyGemini(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, *a):
        pass

    def _err(self, code):
        body = json.dumps({"error": {"code": code, "message": "injected"}}).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_POST(self):
        body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        primary = body.get("model") == "gemini-flash-latest"
        r = random.random()
        if not body.get("stream"):
            if r < FAULTS["rewrite_500"]:
                STATS["rewrite_500"] += 1
                return self._err(500)
            out = json.dumps({"choices": [{"message": {"content": '["search", "index", "handler"]'}}]}).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(out)))
            self.end_headers()
            self.wfile.write(out)
            return
        if primary and r < FAULTS["429"]:
            STATS["429"] += 1
            return self._err(429)
        if primary and r < FAULTS["429"] + FAULTS["503"]:
            STATS["503"] += 1
            return self._err(503)
        if primary and r < FAULTS["429"] + FAULTS["503"] + FAULTS["hang"]:
            STATS["hang"] += 1
            time.sleep(25)   # past the 18 s first-token timeout: the server must fall back
            return self._err(504)
        STATS["streams"] += 1
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream")
        self.send_header("Connection", "close")
        self.end_headers()
        self.close_connection = True
        cut = random.random() < FAULTS["cut"]
        try:
            for i in range(40):
                time.sleep(random.uniform(0.02, 0.08))
                if cut and i == 12:
                    STATS["cut"] += 1
                    return            # the model's stream dies mid-answer
                ev = {"choices": [{"delta": {"content": f"part {i} [1]. "}}]}
                self.wfile.write(f"data: {json.dumps(ev)}\n\n".encode())
                self.wfile.flush()
            self.wfile.write(b"data: [DONE]\n\n")
        except OSError:
            pass


def cpu_seconds(pid: int) -> float:
    try:
        f = open(f"/proc/{pid}/stat").read().rsplit(")", 1)[1].split()
        return (int(f[11]) + int(f[12])) / os.sysconf("SC_CLK_TCK")
    except (OSError, IndexError):
        return 0.0


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--minutes", type=float, default=60)
    ap.add_argument("--src", default="/tmp/fresh2")
    ap.add_argument("--evidence-src", default="", help="checkouts that play GitHub's newer code for evidence checks")
    args = ap.parse_args()
    total = args.minutes * 60
    phases = [(0.0, 10, "10 users"), (0.17, 25, "25 users"), (0.42, 40, "40 users + deep"), (0.75, 10, "10 users again"), (0.92, 0, "idle / recovery")]

    tmp = Path(tempfile.mkdtemp(prefix="yakov-endurance-"))
    for f in ("kb.json", "intel.json"):
        shutil.copyfile(ROOT / "data" / f, tmp / f)
    model = ThreadingHTTPServer(("127.0.0.1", 0), FaultyGemini)
    model.daemon_threads = True
    threading.Thread(target=model.serve_forever, daemon=True).start()
    port = free_port()
    env = {**os.environ, "PORT": str(port), "HOST": "127.0.0.1", "KB_PATH": str(tmp / "kb.json"),
           "MEMORY_PATH": str(tmp / "memory.json"), "GITHUB_USER": "yakov-ashgar27", "SYNC_INTERVAL_MIN": "100000",
           "RATE_LIMIT": "1000000", "GEMINI_API_KEY": "fake", "ANTHROPIC_API_KEY": "", "GROQ_API_KEY": "",
           "FAKE_MODEL_URL": f"http://127.0.0.1:{model.server_address[1]}", "SRC_DIR": args.src,
           **({"EVIDENCE_SRC": args.evidence_src} if args.evidence_src else {})}
    log = open(tmp / "server.log", "w")
    srv = subprocess.Popen([sys.executable, str(ROOT / "scripts" / "_isolated_server.py")], cwd=ROOT, env=env, stdout=log, stderr=log)
    url = f"http://127.0.0.1:{port}"
    for _ in range(240):
        try:
            urllib.request.urlopen(url + "/api/health", timeout=2)
            break
        except Exception:  # noqa: BLE001
            time.sleep(0.5)
    t0 = time.time()
    samples: list[dict] = []
    stop = threading.Event()

    def sampler():
        last_cpu, last_t = cpu_seconds(srv.pid), time.time()
        while not stop.is_set():
            time.sleep(1)
            c, t = cpu_seconds(srv.pid), time.time()
            samples.append({"t": t - t0, "mb": rss(srv.pid), "cpu": 100 * (c - last_cpu) / max(t - last_t, 1e-6)})
            last_cpu, last_t = c, t
    threading.Thread(target=sampler, daemon=True).start()

    results: list[dict] = []
    lock = threading.Lock()
    swaps: list[dict] = []

    def target_users(el):
        n = 0
        for start, users, _ in phases:
            if el >= start * total:
                n = users
        return n

    def phase_name(el):
        name = phases[0][2]
        for start, _, nm in phases:
            if el >= start * total:
                name = nm
        return name

    def user(n):
        rnd = random.Random(1000 + n)
        while True:
            el = time.time() - t0
            if el >= total:
                return
            if n >= target_users(el):
                time.sleep(1)
                continue
            deep = phase_name(el).startswith("40") and rnd.random() < 0.5
            q = rnd.choice(DEEP if deep else QUESTIONS)
            status, dur = chat(url, q, n, hang_up=rnd.random() < 0.12, attach=rnd.random() < 0.15)
            with lock:
                results.append({"t": el, "phase": phase_name(el), "status": status, "s": dur, "deep": deep})
            time.sleep(2 if status == "http_503" else rnd.uniform(0.3, 2.0))
            if rnd.random() < 0.06:
                for p in ("/api/intel", "/api/findings?limit=300", "/api/impact?q=resolve_choice"):
                    try:
                        urllib.request.urlopen(url + p, timeout=30).read()
                    except Exception:  # noqa: BLE001
                        pass

    def syncer():
        while True:
            time.sleep(float(os.environ.get('SYNC_EVERY', '360')))
            if time.time() - t0 > total * 0.92:
                return
            try:
                urllib.request.urlopen(urllib.request.Request(url + "/api/sync", data=b"{}", method="POST"), timeout=30).read()
            except Exception as e:  # noqa: BLE001
                swaps.append({"t": time.time() - t0, "error": str(e)})
                continue
            time.sleep(60)
            try:
                h = json.load(urllib.request.urlopen(url + "/api/health", timeout=30))
                swaps.append({"t": round(time.time() - t0), "result": h["sync"].get("last_result"), "error": h["sync"].get("last_error"),
                              "chunks": h["chunks"]})
            except Exception as e:  # noqa: BLE001
                swaps.append({"t": time.time() - t0, "error": str(e)})

    threads = [threading.Thread(target=user, args=(i,), daemon=True) for i in range(40)]
    threads.append(threading.Thread(target=syncer, daemon=True))
    for t in threads:
        t.start()
    while time.time() - t0 < total:
        time.sleep(5)
    time.sleep(30)
    stop.set()
    try:
        health = json.load(urllib.request.urlopen(url + "/api/health", timeout=30))
        alive = True
    except Exception:  # noqa: BLE001
        health, alive = {}, False
    srv.terminate()
    model.shutdown()

    def pct(xs, q):
        xs = sorted(xs)
        return round(xs[min(len(xs) - 1, int(q * len(xs)))], 2) if xs else None

    per_phase = []
    for start, users, name in phases:
        rs = [r for r in results if r["phase"] == name]
        ss = [s for s in samples if phase_name(s["t"]) == name]
        outs: dict[str, int] = {}
        for r in rs:
            outs[r["status"]] = outs.get(r["status"], 0) + 1
        per_phase.append({"phase": name, "requests": len(rs), "outcomes": outs,
                          "latency_p50": pct([r["s"] for r in rs if r["status"] == "ok"], 0.5),
                          "latency_p95": pct([r["s"] for r in rs if r["status"] == "ok"], 0.95),
                          "rss_mean": round(statistics.mean([s["mb"] for s in ss]), 1) if ss else None,
                          "rss_peak": round(max([s["mb"] for s in ss]), 1) if ss else None,
                          "cpu_mean": round(statistics.mean([s["cpu"] for s in ss]), 1) if ss else None})
    mbs = [s["mb"] for s in samples if s["mb"]]
    warm = [s for s in samples if s["t"] > 120 and phase_name(s["t"]) != "idle / recovery"]
    slope = None
    if len(warm) > 10:  # least-squares MB per hour after warm-up
        xs, ys = [s["t"] for s in warm], [s["mb"] for s in warm]
        mx, my = statistics.mean(xs), statistics.mean(ys)
        slope = round(sum((x - mx) * (y - my) for x, y in zip(xs, ys)) / sum((x - mx) ** 2 for x in xs) * 3600, 1)
    bad = {}
    for r in results:
        if r["status"] not in ("ok", "hung_up", "http_503"):
            bad[r["status"]] = bad.get(r["status"], 0) + 1
    g = health.get("memory_guard", {})
    report = {"minutes": args.minutes, "requests": len(results), "uncontrolled_failures": bad,
              "memory_mb": {"start": round(mbs[0], 1) if mbs else None, "mean": round(statistics.mean(mbs), 1) if mbs else None,
                            "peak": round(max(mbs), 1) if mbs else None, "end_idle": round([m for m in mbs if m][-1], 1) if any(mbs) else None,
                            "trend_mb_per_hour_under_load": slope, "warn": g.get("warn_mb"), "limit": 512},
              "cpu_mean_pct": round(statistics.mean([s["cpu"] for s in samples]), 1) if samples else None,
              "phases": per_phase, "faults_injected": STATS, "syncs_under_load": swaps,
              "guard": {k: g.get(k) for k in ("level", "peak_mb", "trims", "deferred", "degraded", "rejected", "busy", "level_changes")},
              "server_metrics": {k: health.get("metrics", {}).get(k) for k in ("chats", "errors", "cancelled", "fallbacks", "investigations", "analyses")},
              "alive_at_end": alive, "measured_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())}
    fails = []
    if not alive:
        fails.append("server down at the end")
    if bad:
        fails.append(f"uncontrolled failures {bad}")
    if mbs and max(mbs) >= (g.get("warn_mb") or 282):
        fails.append("memory reached WARN")
    if slope is not None and slope > 15:
        fails.append(f"memory grows {slope} MB/h")
    report["pass"], report["failures"] = not fails, fails
    (ROOT / "eval" / "endurance.json").write_text(json.dumps(report, ensure_ascii=False, indent=1))
    print(json.dumps(report, ensure_ascii=False, indent=1))
    shutil.rmtree(tmp, ignore_errors=True)
    return 0 if not fails else 1


if __name__ == "__main__":
    sys.exit(main())
