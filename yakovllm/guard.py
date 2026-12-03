"""Memory and load guard: keep the server far from Render's 512 MB limit, whatever the load.

Levels (MB of resident memory, defaults for a 512 MB box; MEMORY_LIMIT_MB scales them):

    normal   < WARN (55%, ~280 MB)   everything on
    warn     >= WARN                 heavy work deferred: no multi-step investigation, no graph analysis,
                                     no GitHub sync; memory is returned to the OS
    shed     >= SHED (68%, ~350 MB)  basic answers only: no query rewrite, fewer sources, analysis
                                     endpoints answer 503 with Retry-After
    critical >= CRITICAL (80%, ~410 MB)  new chats are refused with 503 + Retry-After (the app retries
                                     by itself); answers already streaming finish

A monitor thread samples memory every 2 s, keeps the peak, and when memory rises it runs the
garbage collector and gives freed heap back to the OS (malloc_trim): Python otherwise keeps the
high-water mark of every index build. Concurrency is bounded at three levels: connections,
chats streaming at once, and heavy analyses at once.
"""
from __future__ import annotations

import ctypes
import gc
import os
import threading
import time

LEVELS = ["normal", "warn", "shed", "critical"]


def _libc():
    try:
        return ctypes.CDLL("libc.so.6")
    except OSError:  # not glibc (macOS, Windows): trimming is skipped
        return None


_LIBC = _libc()


def rss_mb() -> float:
    try:
        with open("/proc/self/status") as f:
            for line in f:
                if line.startswith("VmRSS:"):
                    return int(line.split()[1]) / 1024
    except OSError:
        pass
    try:  # macOS / BSD fallback (peak, not current; good enough off Linux)
        import resource
        r = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss
        return r / 1024 / (1024 if os.uname().sysname == "Darwin" else 1)
    except Exception:  # noqa: BLE001
        return 0.0


def cgroup_mb() -> float | None:
    """Memory the container is charged for (includes child processes such as git), if visible."""
    for path in ("/sys/fs/cgroup/memory.current", "/sys/fs/cgroup/memory/memory.usage_in_bytes"):
        try:
            with open(path) as f:
                return int(f.read().strip()) / 1024 / 1024
        except (OSError, ValueError):
            continue
    return None


def trim() -> None:
    """Collect garbage and hand freed heap pages back to the OS."""
    gc.collect()
    if _LIBC is not None:
        try:
            _LIBC.malloc_trim(0)
        except Exception:  # noqa: BLE001
            pass


class Guard:
    def __init__(self, limit_mb: float | None = None, interval: float = 2.0):
        self.limit = float(limit_mb or os.environ.get("MEMORY_LIMIT_MB") or 512)
        self.warn = float(os.environ.get("MEMORY_WARN_MB") or self.limit * 0.55)
        self.shed = float(os.environ.get("MEMORY_SHED_MB") or self.limit * 0.68)
        self.critical = float(os.environ.get("MEMORY_CRITICAL_MB") or self.limit * 0.80)
        self.interval = interval
        self.lock = threading.Lock()
        self.current = rss_mb()
        self.peak = self.current
        self.level = self._level(self.current)
        self.counts = {"trims": 0, "deferred": 0, "degraded": 0, "rejected": 0, "level_changes": 0, "busy": 0}
        self.history: list[tuple[int, int]] = []        # (unix time, MB) every ~30 s, last 2 hours
        self._last_trim_at = self.current
        self._last_trim_t = time.time()
        self.chats = threading.BoundedSemaphore(int(os.environ.get("MAX_CHATS") or 10))
        self.heavy = threading.BoundedSemaphore(int(os.environ.get("MAX_HEAVY") or 2))
        self.active_chats = 0
        self._thread: threading.Thread | None = None
        self.override: float | None = None              # tests: pretend memory is at this level

    # ------------------------------------------------------------------ sampling
    def _level(self, mb: float) -> str:
        return "critical" if mb >= self.critical else "shed" if mb >= self.shed else "warn" if mb >= self.warn else "normal"

    def sample(self) -> str:
        mb = self.override if self.override is not None else rss_mb()
        with self.lock:
            self.current = mb
            self.peak = max(self.peak, mb)
            new = self._level(mb)
            if new != self.level:
                self.counts["level_changes"] += 1
                print(f"memory {mb:.0f} MB: {self.level} -> {new}", flush=True)
                self.level = new
            now = int(time.time())
            if not self.history or now - self.history[-1][0] >= 30:
                self.history = (self.history + [(now, int(mb))])[-240:]
        # memory went up noticeably, we're above normal, or a minute passed: give the heap back
        if self.override is None and (mb - self._last_trim_at > 25 or new != "normal" or time.time() - self._last_trim_t > 60):
            trim()
            self.counts["trims"] += 1
            self._last_trim_at = rss_mb()
            self._last_trim_t = time.time()
        return self.level

    def start(self) -> None:
        if self._thread:
            return

        def loop():
            while True:
                try:
                    self.sample()
                except Exception:  # noqa: BLE001 - the monitor must never die
                    pass
                time.sleep(self.interval)
        self._thread = threading.Thread(target=loop, name="memory-guard", daemon=True)
        self._thread.start()

    # ------------------------------------------------------------------ decisions
    def at_least(self, level: str) -> bool:
        return LEVELS.index(self.level) >= LEVELS.index(level)

    def allow_heavy(self) -> bool:
        """Investigations, graph analysis, sync: only with memory to spare."""
        return not self.at_least("warn")

    def try_heavy(self):
        """A context manager slot for one heavy analysis, or None when busy / low on memory."""
        if not self.allow_heavy():
            self.counts["deferred"] += 1
            return None
        if not self.heavy.acquire(blocking=False):
            self.counts["busy"] += 1
            return None
        return _Release(self.heavy)

    def admit_chat(self, wait: float = 15.0):
        """A slot for one streaming chat, or None (critical memory, or too many at once for `wait` s)."""
        if self.at_least("critical"):
            self.counts["rejected"] += 1
            return None
        if not self.chats.acquire(timeout=wait):
            self.counts["rejected"] += 1
            return None
        with self.lock:
            self.active_chats += 1

        def done():
            with self.lock:
                self.active_chats -= 1
        return _Release(self.chats, done)

    def snapshot(self) -> dict:
        with self.lock:
            return {"rss_mb": round(self.current, 1), "peak_mb": round(self.peak, 1), "level": self.level,
                    "limit_mb": self.limit, "warn_mb": round(self.warn), "shed_mb": round(self.shed),
                    "critical_mb": round(self.critical), "cgroup_mb": (round(cgroup_mb(), 1) if cgroup_mb() else None),
                    "active_chats": self.active_chats, **self.counts,
                    "history": self.history[-48:]}


class _Release:
    def __init__(self, sem, after=None):
        self.sem, self.after, self.done = sem, after, False

    def release(self):
        if not self.done:
            self.done = True
            self.sem.release()
            if self.after:
                self.after()

    def __enter__(self):
        return self

    def __exit__(self, *a):
        self.release()


GUARD = Guard()
