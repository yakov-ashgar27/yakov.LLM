"""Engineering intelligence store: the knowledge graph, scan findings and project metrics.

Kept in data/intel.json next to the knowledge base. Updated per project (only projects that
changed are re-analysed), written atomically with a backup of the previous good version, and
validated on load: a broken file falls back to the backup instead of taking the server down.
"""
from __future__ import annotations

import json
import os
import shutil
import threading
import time
from pathlib import Path

from . import envmap, faults as F, graph as G, scan

VERSION = 1


def analyse(repo: str, title: str, files: dict[str, str], meta: dict, deps: dict | None) -> dict:
    """Everything the intelligence layer knows about one project (pure function of its files)."""
    g = G.build(repo, title, files, deps)
    try:  # where the code can fail + how the project is built (root-cause and architecture questions)
        g.update(F.extract(files))
    except Exception:  # noqa: BLE001 - an extra layer: indexing goes on without it
        g.update({"faults": [], "arch": {"layers": {}, "tables": {}}})
    try:   # configuration: where each value is read and set (environment debugging)
        g["env"] = envmap.build(files)
    except Exception:  # noqa: BLE001
        g["env"] = {}
    g["commit"] = meta.get("commit_full") or meta.get("commit") or ""   # which code the graph and faults describe
    findings, metrics = scan.scan_repo(repo, files, g, meta)
    metrics["readiness"] = scan.readiness(metrics)
    return {"graph": g, "findings": findings, "metrics": metrics,
            "deps": sorted({d for ds in (deps or {}).values() for d in ds})[:80]}


def _valid(d: dict) -> bool:
    return isinstance(d, dict) and d.get("version") == VERSION and isinstance(d.get("repos"), dict) \
        and isinstance(d.get("findings"), list) and all("nodes" in g and "edges" in g for g in d["repos"].values())


def load(path: str | Path) -> tuple[dict, str]:
    """(data, status). Falls back to the backup when the main file is missing or corrupt."""
    path = Path(path)
    for p, status in ((path, "ok"), (path.with_suffix(".bak.json"), "restored from backup")):
        try:
            d = json.loads(p.read_text(encoding="utf-8"))
            if _valid(d):
                return d, status
        except (OSError, ValueError):
            continue
    return empty(), "missing" if not path.exists() else "corrupt (no valid backup)"


def empty() -> dict:
    return {"version": VERSION, "built_at": None, "repos": {}, "metrics": {}, "deps": {}, "findings": [],
            "changes": [], "cross": {}, "recurring": []}


_write_lock = threading.Lock()


def update(path: str | Path, analysed: dict[str, dict], removed: list[str], keep: set[str] | None = None) -> dict:
    """Merge freshly analysed projects into the store. Projects not in `analysed` keep their data."""
    path = Path(path)
    with _write_lock:
        old, _ = load(path)
        data = {**empty(), **old}
        now = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
        new_findings = []
        changes = list(old.get("changes", []))
        for repo, a in analysed.items():
            prev = old["repos"].get(repo)
            if prev:  # what changed in the project's structure since the last analysis
                def syms(g):
                    return {n["id"] for n in g["nodes"] if n["t"] in ("function", "method", "class", "component", "hook", "route", "table")}
                before, after = syms(prev), syms(a["graph"])
                added, gone = sorted(after - before), sorted(before - after)
                if added or gone:
                    changes.append({"at": now, "repo": repo, "added": len(added), "removed": len(gone),
                                    "added_sample": [x.split("::")[-1].split(":")[-1] for x in added[:8]],
                                    "removed_sample": [x.split("::")[-1].split(":")[-1] for x in gone[:8]]})
            data["repos"][repo] = a["graph"]
            data["metrics"][repo] = a["metrics"]
            data["deps"][repo] = a["deps"]
            new_findings.extend(a["findings"])
        for repo in removed:
            data["repos"].pop(repo, None)
            data["metrics"].pop(repo, None)
            data["deps"].pop(repo, None)
        if keep is not None:  # drop projects that no longer exist in the knowledge base
            for repo in list(data["repos"]):
                if repo not in keep:
                    data["repos"].pop(repo, None)
                    data["metrics"].pop(repo, None)
                    data["deps"].pop(repo, None)
        scanned = set(analysed) | set(removed)
        merged = scan.merge(old.get("findings", []), new_findings, scanned, now)
        data["findings"] = [f for f in merged if f["repo"] in data["repos"] or f.get("status") == "fixed"]
        data["changes"] = changes[-60:]
        data["cross"] = scan.cross_project(data["repos"], data["metrics"], data["deps"])
        data["recurring"] = scan.recurring(data["findings"])
        data["built_at"] = now
        data["version"] = VERSION
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_suffix(".tmp")
        if not _valid(data):
            raise ValueError("refusing to write an invalid intel store")
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(data, f, ensure_ascii=False, separators=(",", ":"))
        if tmp.stat().st_size < 50:
            tmp.unlink(missing_ok=True)
            raise ValueError("refusing to write an invalid intel store")
        if path.exists():
            shutil.copyfile(path, path.with_suffix(".bak.json"))  # the previous good version
        os.replace(tmp, path)
        return data


class Intel:
    """Read side used by the server: graph queries, findings, metrics."""

    def __init__(self, data: dict, status: str = "ok"):
        self.status = status
        self.graph = G.Graph(data)
        self.faults = {r: g.get("faults", []) for r, g in (data.get("repos") or {}).items()}
        self.arch = {r: g.get("arch", {"layers": {}, "tables": {}}) for r, g in (data.get("repos") or {}).items()}
        self.commits = {r: g.get("commit", "") for r, g in (data.get("repos") or {}).items()}
        self.env = {r: g.get("env") or {} for r, g in (data.get("repos") or {}).items()}
        # the raw per-project graphs now live inside self.graph: don't keep a second copy
        self.data = {k: v for k, v in data.items() if k != "repos"}

    @classmethod
    def load(cls, path: str | Path) -> "Intel":
        d, status = load(path)
        return cls(d, status)

    def open_findings(self, repos: list[str] | None = None) -> list[dict]:
        return [f for f in self.data.get("findings", []) if f.get("status") != "fixed" and (not repos or f["repo"] in repos)]

    def summary(self) -> dict:
        fs = self.data.get("findings", [])
        open_ = [f for f in fs if f.get("status") != "fixed"]
        from collections import Counter
        return {"status": self.status, "built_at": self.data.get("built_at"), "graph": self.graph.stats(),
                "findings": {"open": len(open_), "fixed": len(fs) - len(open_),
                             "by_severity": dict(Counter(f["severity"] for f in open_)),
                             "by_category": dict(Counter(f["category"] for f in open_))},
                "projects": {k: {**m, "readiness": m.get("readiness")} for k, m in self.data.get("metrics", {}).items()},
                "changes": self.data.get("changes", [])[-15:][::-1],
                "recurring": self.data.get("recurring", [])[:12],
                "cross": {"shared_dependencies": self.data.get("cross", {}).get("shared_dependencies", [])[:15],
                          "duplicates_across_projects": self.data.get("cross", {}).get("duplicates_across_projects", [])[:10]}}

    def compare_text(self, repos: list[str] | None = None) -> str:
        """Same criteria for every project: a table the model can cite (no invented scores)."""
        ms = self.data.get("metrics", {})
        keys = [k for k in ms if not repos or k in repos]
        if not keys:
            return ""
        cols = ["readiness", "tests", "endpoints tested", "functions tested", "avg complexity", "docstrings",
                "CI", "Docker", "open findings (high/med/low)"]
        lines = ["# Project comparison by fixed criteria (automatic analysis of the code)",
                 "Readiness = sum of met criteria: " + "; ".join(f"{c} ({p})" for c, p, _ in scan.READINESS) + ".",
                 "| project | " + " | ".join(cols) + " |", "|" + "---|" * (len(cols) + 1)]
        for k in sorted(keys, key=lambda k: -(ms[k].get("readiness") or {}).get("score", 0)):
            m = ms[k]
            fnd = m.get("findings", {})
            pct = lambda v: "—" if v is None else f"{v}%"
            lines.append(f"| {k} | {(m.get('readiness') or {}).get('score', '?')}/100 | {m['test_files']} files | "
                         f"{pct(m.get('routes_tested_pct'))} of {m['routes']} | {pct(m.get('symbols_tested_pct'))} | "
                         f"{m.get('avg_complexity') or '—'} | {pct(m.get('docstring_pct'))} | {'yes' if m['has_ci'] else 'no'} | "
                         f"{'yes' if m['has_docker'] else 'no'} | {fnd.get('critical', 0) + fnd.get('high', 0)}/{fnd.get('medium', 0)}/{fnd.get('low', 0)} |")
        rec = self.data.get("recurring", [])
        if rec and not repos or (repos and len(repos) > 1):
            lines.append("Problems that recur in several projects: " +
                         "; ".join(f"{r['rule']} in {r['count']} ({', '.join(r['projects'][:6])})" for r in rec[:8]))
        cross = self.data.get("cross", {})
        if cross.get("shared_dependencies"):
            lines.append("Shared dependencies: " + ", ".join(f"{d['dependency']} ({d['projects']})" for d in cross["shared_dependencies"][:15]))
        if cross.get("duplicates_across_projects"):
            lines.append("Same code in several projects (reuse candidates): " + "; ".join(
                " = ".join(f"{x['repo']}:{x['path']}:{x['line']} {x['name']}" for x in d[:3]) for d in cross["duplicates_across_projects"][:6]))
        return "\n".join(lines)
