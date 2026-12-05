"""A local HTTPS (CONNECT) proxy that counts and caps the requests a server makes to the model provider.

    LLM_BUDGET=150 python scripts/llm_budget_proxy.py PORT COUNT_FILE

Used by the isolated A/B evaluation: each server runs with HTTPS_PROXY pointing here, so every call
to the model - answers, keyword rewrites, retries, fallbacks - is counted, whatever version of the
code makes it. Past the budget the proxy refuses the connection: the server gets a network error and
the run stops instead of spending more quota. Other hosts (GitHub, for freshness checks) pass through
uncounted. The proxy only sees host names (TLS is end to end): never the key, never the content.
"""
from __future__ import annotations

import json
import os
import select
import socket
import sys
import threading
from socketserver import StreamRequestHandler, ThreadingTCPServer

HOST = os.environ.get("LLM_HOST", "generativelanguage.googleapis.com")
BUDGET = int(os.environ.get("LLM_BUDGET", "150"))
LOCK = threading.Lock()
STATE = {"llm_requests": 0, "refused": 0, "other": 0, "budget": BUDGET}


def save(path: str) -> None:
    tmp = path + ".tmp"
    with open(tmp, "w") as f:
        json.dump(STATE, f)
    os.replace(tmp, path)


class Handler(StreamRequestHandler):
    def handle(self) -> None:
        line = self.rfile.readline(4096).decode("latin-1").split()
        while self.rfile.readline(4096) not in (b"\r\n", b"\n", b""):
            pass
        if len(line) < 2 or line[0] != "CONNECT":
            self.wfile.write(b"HTTP/1.1 405 Method Not Allowed\r\n\r\n")
            return
        host, _, port = line[1].rpartition(":")
        with LOCK:
            if host == HOST:
                if STATE["llm_requests"] >= BUDGET:
                    STATE["refused"] += 1
                    save(self.server.count_file)
                    self.wfile.write(b"HTTP/1.1 403 LLM budget exhausted\r\n\r\n")
                    return
                STATE["llm_requests"] += 1
            else:
                STATE["other"] += 1
            save(self.server.count_file)
        try:
            up = socket.create_connection((host, int(port)), timeout=30)
        except OSError:
            self.wfile.write(b"HTTP/1.1 502 Bad Gateway\r\n\r\n")
            return
        self.wfile.write(b"HTTP/1.1 200 Connection Established\r\n\r\n")
        self.wfile.flush()
        a, b = self.connection, up
        try:
            while True:
                r, _, _ = select.select([a, b], [], [], 300)
                if not r:
                    break
                for s in r:
                    data = s.recv(65536)
                    if not data:
                        return
                    (b if s is a else a).sendall(data)
        except OSError:
            pass
        finally:
            up.close()


class Server(ThreadingTCPServer):
    daemon_threads = True
    allow_reuse_address = True


if __name__ == "__main__":
    port, count_file = int(sys.argv[1]), sys.argv[2]
    srv = Server(("127.0.0.1", port), Handler)
    srv.count_file = count_file
    save(count_file)
    srv.serve_forever()
