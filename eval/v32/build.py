"""v3.2 benchmark: evidence integrity, verdict calibration, JS/TS, environment debugging, regression.

    python eval/v32/build.py /tmp/fresh2 /tmp/old /tmp/mut   # writes dev.json, hidden.json, old_commits.json

/tmp/fresh2 = current checkouts (GitHub's head); /tmp/old = the same projects checked out at an older
commit (written by this script with `git worktree`). Ground truth never comes from yakov.LLM:

* evidence integrity - the raise/throw lines of the OLD commit compared with HEAD by plain text: same
  line, moved, changed (message still there, line different), removed / file deleted;
* calibration        - grep: a message raised exactly once (should be proven), in several files
                       (should not), invented messages that occur nowhere (must not be "found"),
                       broad symptoms (never proven);
* JS/TS              - the TypeScript compiler's AST (eval/v32/js_truth.js);
* environment        - grep of config reads (os.environ, getenv, BaseSettings, process.env,
                       import.meta.env), deployment files and vite proxies;
* regression         - new error-message, impact and architecture questions of the 3.1 kinds.
Split by hash: 40% dev (development), 60% hidden (measured once at the end, never tuned on).
"""
from __future__ import annotations

import hashlib
import json
import random
import re
import subprocess
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
ROOT = HERE.parent.parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "eval" / "v3"))
from build import CODE, HE, TEST, TITLES, callers, defs, load, typo  # noqa: E402

OLD_AT = {"pulseport-analytics": "49928d2", "featureledger-feature-p-l-safe-deprecation-radar": "0d9169e"}   # most raise-site changes
MSG = re.compile(r"""(?:raise\s+[\w.]+\(|throw\s+new\s+\w+\(|HTTPException\([^)]*?detail\s*=\s*)\s*(?:status_code\s*=\s*\d+\s*,\s*)?(?:detail\s*=\s*)?f?["'`]([A-Za-z][^"'`{}\\]{14,90})""")
APPDIR = re.compile(r"^(?!.*(?:^|/)(?:scripts|tools|docs|eval|tests?|migrations)/)")


def git(d: Path, *a: str) -> str:
    return subprocess.run(["git", "-C", str(d), *a], capture_output=True, text=True, check=True).stdout


def raises(files: dict[str, str]) -> list[tuple[str, int, str, str]]:
    """(file, line, message, line text) for every raise/throw with a literal message, app code only."""
    out = []
    for rel, t in files.items():
        if not rel.endswith(CODE) or TEST.search(rel) or not APPDIR.match(rel):
            continue
        for m in MSG.finditer(t):
            msg = m.group(1).strip()
            if len(msg.split()) >= 3:
                line = t.count("\n", 0, m.start()) + 1
                out.append((rel, line, msg, t.split("\n")[line - 1].strip()))
    return out


def count_anywhere(files: dict[str, str], msg: str) -> int:
    return sum(t.count(msg) for p, t in files.items() if p.endswith(CODE) and not TEST.search(p))


def split_of(q: str) -> str:
    return "dev" if int(hashlib.md5(q.encode()).hexdigest(), 16) % 10 < 4 else "hidden"


def code_repos_of(repos):
    return [k for k, f in repos.items() if sum(p.endswith(CODE) for p in f) >= 5]


def build(src: Path, old_root: Path, mut_root: Path) -> list[dict]:
    rnd = random.Random(32)
    repos = load(src)
    v31 = {q["q"] for s in ("dev", "hidden") for q in json.loads((ROOT / "eval" / "v31" / f"{s}.json").read_text())}
    v31_msgs = {q.get("message") for s in ("dev", "hidden") for q in json.loads((ROOT / "eval" / "v31" / f"{s}.json").read_text())}
    Q: list[dict] = []

    def add(cat, sub, q, repo, truth, **extra):
        if q in v31 or any(x["q"] == q for x in Q):
            return False
        lang = "he" if re.search(r"[א-ת]", q) else "en"
        if lang == "he" and rnd.random() < 0.15:
            q, extra["typo"] = typo(q, rnd), True
        Q.append({"cat": cat, "sub": sub, "q": q, "repo": repo, "truth": sorted(set(truth)), "lang": lang, **extra})
        return True

    def ask_msg(k, msg):
        partial = " ".join(msg.split()[:7])
        return rnd.choice([f'I get the error "{msg}" in {TITLES[k]}. Why?', f'אני מקבל את השגיאה "{msg}" ב-{HE[k]}. למה?',
                           f'Why does {TITLES[k]} fail with "{partial}"?', f'למה {HE[k]} נכשל עם "{msg}"?'])

    # ------------------------------------------------------------ 1. EVIDENCE INTEGRITY
    # (a) real history: the index built from an older commit of two projects, GitHub = today's code
    old_root.mkdir(parents=True, exist_ok=True)
    olds = {}
    for k, sha in OLD_AT.items():
        d = next(p for p in src.iterdir() if p.name.lower() == k)
        w = old_root / d.name
        if not w.exists():
            subprocess.run(["git", "-C", str(d), "worktree", "add", "--detach", str(w), sha], capture_output=True, check=True)
        olds[k] = git(w, "rev-parse", "HEAD").strip()
    old_files = load(old_root)
    used_msgs = set()
    for k in OLD_AT:
        of, nf = old_files.get(k, {}), repos.get(k, {})
        for rel, line, msg, text in raises(of):
            if count_anywhere(of, msg) != 1 or msg in v31_msgs:
                continue
            cur = nf.get(rel)
            rows = cur.split("\n") if cur is not None else []
            same = [i + 1 for i, r in enumerate(rows) if r.strip() == text]
            has = [i + 1 for i, r in enumerate(rows) if msg in r]
            cat, new_line = (("unchanged", line) if line in same else ("moved", min(same, key=lambda n: abs(n - line))) if same
                             else ("changed", has[0]) if has else ("removed", None))
            if cat == "unchanged":
                continue
            exp = {"moved": "PROVEN ORIGIN", "changed": "MOST LIKELY", "removed": "INSUFFICIENT EVIDENCE"}[cat]
            if add("integrity", cat, ask_msg(k, msg), k, [rel], kb="stale_real", message=msg, indexed_line=line, line=new_line,
                   expect_verdict=exp, old_commit=olds[k][:7], source="history"):
                used_msgs.add(msg)
    # (b) injected edits: the index is today's code; "GitHub" gets one more commit that moves, changes,
    #     removes or deletes the raise sites (real history has too few such cases to measure)
    mut_root.mkdir(parents=True, exist_ok=True)
    pool = []
    for k in code_repos_of(repos):
        for rel, line, msg, text in raises(repos[k]):
            if count_anywhere(repos[k], msg) == 1 and msg not in v31_msgs and msg not in used_msgs:
                pool.append((k, rel, line, msg, text))
    rnd.shuffle(pool)
    plan, files_used = [], set()
    want = {"unchanged": 8, "moved": 9, "changed": 8, "removed": 7, "deleted": 6}
    have = {c: 0 for c in want}
    order = list(want)
    for k, rel, line, msg, text in pool:
        if (k, rel) in files_used:
            continue
        cat = next((c for c in order if have[c] < want[c]), None)
        if cat is None:
            break
        if cat == "deleted" and sum(1 for x in raises(repos[k]) if x[0] == rel) > 3:
            continue   # delete only small files: fewer side effects on other questions
        order = order[1:] + order[:1]
        files_used.add((k, rel))
        have[cat] += 1
        plan.append((cat, k, rel, line, msg, text))
    for d in src.iterdir():
        k = d.name.lower()
        if not d.is_dir() or not any(p[1] == k for p in plan):
            continue
        m = mut_root / d.name
        if not m.exists():
            subprocess.run(["git", "clone", "-q", "--local", str(d), str(m)], check=True)
    for cat, k, rel, line, msg, text in plan:
        d = next(p for p in mut_root.iterdir() if p.name.lower() == k)
        f = d / rel
        rows = f.read_text(encoding="utf-8").split("\n")
        new_line = line
        if cat == "moved":
            note = "# " if rel.endswith((".py", ".pyw")) else "// "
            rows[0:0] = [note + "refactor: helpers moved up", note + "(no behaviour change)", ""]
            new_line = line + 3
        elif cat == "changed":
            i = line - 1
            rows[i] = re.sub(r"raise\s+([\w.]+)\(", "raise RuntimeError(", rows[i], count=1) if "raise" in rows[i] else \
                re.sub(r"throw\s+new\s+\w+\(", "throw new Error(", rows[i], count=1)
            if rows[i].strip() == text:   # same class already: change the guard instead
                rows[i] = rows[i].replace(msg, msg, 1) + ("  # checked earlier" if rel.endswith(".py") else " // checked earlier")
        elif cat == "removed":
            rows[line - 1] = rows[line - 1].replace(msg, "operation failed")
            new_line = None
        if cat == "deleted":
            f.unlink()
            new_line = None
        elif cat != "unchanged":
            f.write_text("\n".join(rows), encoding="utf-8")
        exp = {"unchanged": "PROVEN ORIGIN", "moved": "PROVEN ORIGIN", "changed": "MOST LIKELY",
               "removed": "INSUFFICIENT EVIDENCE", "deleted": "INSUFFICIENT EVIDENCE"}[cat]
        add("integrity", cat, ask_msg(k, msg), k, [rel], kb="mutated", message=msg, indexed_line=line, line=new_line,
            expect_verdict=exp, source="injected")
    for d in mut_root.iterdir():
        if (d / ".git").exists():
            subprocess.run(["git", "-C", str(d), "add", "-A"], check=True)
            subprocess.run(["git", "-C", str(d), "-c", "user.name=eval", "-c", "user.email=e@x", "commit", "-qm", "injected edits",
                            "--allow-empty"], check=True)

    # ------------------------------------------------------------ 2. VERDICT CALIBRATION (current index)
    code_repos = [k for k, f in repos.items() if sum(p.endswith(CODE) for p in f) >= 5]
    uniq, multi = [], []
    for k in code_repos:
        seen = {}
        for rel, line, msg, text in raises(repos[k]):
            seen.setdefault(msg, []).append((rel, line))
        for msg, places in seen.items():
            if msg in v31_msgs or count_anywhere(repos[k], msg) != len(places):
                continue
            if len(places) == 1:
                uniq.append((k, places[0][0], places[0][1], msg))
            elif len({p for p, _ in places}) >= 2:
                multi.append((k, places, msg))
    rnd.shuffle(uniq)
    rnd.shuffle(multi)
    per = {}
    for k, rel, line, msg in uniq:
        if per.get(k, 0) >= 3 or sum(q["sub"] == "unique" for q in Q) >= 14:
            continue
        if add("calibration", "unique", ask_msg(k, msg), k, [rel], kb="fresh", message=msg, line=line, expect_verdict="PROVEN ORIGIN"):
            per[k] = per.get(k, 0) + 1
    for k, rel, line, msg in uniq[20:]:
        if sum(q["sub"] == "partial" for q in Q) >= 7 or len(msg.split()) < 6:
            continue
        part = " ".join(msg.split()[:5])
        if count_anywhere(repos[k], part) == 1:
            add("calibration", "partial", rnd.choice([f'{TITLES[k]} shows an error starting with "{part}" - what triggers it?',
                                                      f'ב-{HE[k]} מופיעה שגיאה שמתחילה ב-"{part}". מה גורם לה?']),
                k, [rel], kb="fresh", message=msg, line=line, expect_verdict="PROVEN ORIGIN")
    for k, places, msg in multi[:8]:
        add("calibration", "multi_file", ask_msg(k, msg), k, [p for p, _ in places], kb="fresh", message=msg,
            expect_verdict="NOT PROVEN")
    FAKE = ["connection pool exhausted while refreshing the session cache", "invalid checksum for uploaded manifest bundle",
            "user quota exceeded for scheduled exports", "failed to decrypt the archived workspace key",
            "webhook signature header is malformed or expired", "the sync cursor moved backwards unexpectedly",
            "template renderer received an unknown block type", "rate plan not found for this tenant region",
            "שגיאה בסנכרון מטמון ההרשאות של המשתמש", "לא ניתן לפענח את קובץ ההגדרות המוצפן"]
    for i, msg in enumerate(FAKE):
        k = code_repos[i % len(code_repos)]
        if count_anywhere(repos[k], msg) == 0:
            add("calibration", "fake_message", ask_msg(k, msg) if not re.search(r"[א-ת]", msg) else f'אני מקבל את השגיאה "{msg}" ב-{HE[k]}. למה?',
                k, ["(none)"], kb="fresh", message=msg, expect_verdict="NOT PROVEN", expect_no_origin=True)
    BROAD = [("Why is {p} so slow sometimes?", "למה {h} איטי לפעמים?"), ("Why does {p} sometimes return a 500?", "למה {h} מחזיר לפעמים 500?"),
             ("Why do some requests in {p} randomly fail?", "למה חלק מהבקשות ב-{h} נכשלות באקראי?")]
    bk = [k for k in code_repos if k not in ("bomberman", "the-map-lies", "yakov-ashgar27.github.io", "yakov-ashgar27")]
    for i in range(8):
        k = bk[i % len(bk)]
        en, he = BROAD[i % len(BROAD)]
        add("calibration", "broad", rnd.choice([en.format(p=TITLES[k]), he.format(h=HE[k])]), k, ["(none)"], kb="fresh", expect_verdict="NOT PROVEN")

    # ------------------------------------------------------------ 3. JS / TS (TypeScript AST truth)
    truth = json.loads((HERE / "js_truth.json").read_text())
    js_throw, js_env, js_swallow, js_http, js_async = [], [], {}, {}, {}
    for key, pts in truth.items():
        k, rel = key.split(":", 1)
        if k not in repos or TEST.search(rel):
            continue
        for p in pts:
            if p["kind"] == "throw" and len((p.get("msg") or "").split()) >= 2 and len(p["msg"]) >= 12 and "{" not in p["msg"]:
                if count_anywhere(repos[k], p["msg"]) == 1 and p["msg"] not in v31_msgs:
                    js_throw.append((k, rel, p["line"], p["msg"].strip(), p["func"]))
            elif p["kind"] == "env":
                js_env.append((k, rel, p["line"], p["name"], p.get("build_time")))
            elif p["kind"] in ("catch", "promise_catch") and p.get("swallow"):
                js_swallow.setdefault(k, set()).add(rel)
            elif p["kind"] == "http_check":
                js_http.setdefault(k, set()).add(rel)
            elif p["kind"] == "await" and not p.get("in_try"):
                js_async.setdefault(k, set()).add(rel)
    rnd.shuffle(js_throw)
    per = {}
    for k, rel, line, msg, func in js_throw:
        if per.get(k, 0) >= 8 or sum(q["sub"] == "js_throw" for q in Q) >= 20:
            continue
        if add("js", "js_throw", ask_msg(k, msg), k, [rel], kb="fresh", message=msg, line=line, func=func, expect_verdict="PROVEN ORIGIN"):
            per[k] = per.get(k, 0) + 1
    seen_env = set()
    for k, rel, line, name, bt in js_env:
        if (k, name) in seen_env or sum(q["sub"] == "js_env" for q in Q) >= 6:
            continue
        seen_env.add((k, name))
        add("js", "js_env", rnd.choice([f"Where does the {TITLES[k]} frontend read {name}, and what happens if it isn't set?",
                                         f"איפה ה-frontend של {HE[k]} קורא את {name} ומה קורה אם הוא לא מוגדר?"]), k, [rel], kb="fresh",
            line=line, var=name)
    for k, files in sorted(js_http.items())[:6]:
        add("js", "js_http", rnd.choice([f"How does the {TITLES[k]} frontend handle a failed API response?",
                                          f"איך ה-frontend של {HE[k]} מטפל בתשובת שגיאה מה-API?"]), k, sorted(files)[:6], kb="fresh")
    for k, files in sorted(js_async.items())[:4]:
        add("js", "js_async", rnd.choice([f"Which async calls in {TITLES[k]} can fail without a try/catch around them?",
                                           f"אילו קריאות async ב-{HE[k]} יכולות להיכשל בלי try/catch סביבן?"]), k, sorted(files)[:8], kb="fresh")
    for k, files in sorted(js_swallow.items())[:5]:
        add("js", "js_swallow", rnd.choice([f"Where does the {TITLES[k]} frontend silently swallow errors?",
                                             f"איפה ה-frontend של {HE[k]} בולע שגיאות בלי לטפל בהן?"]), k, sorted(files)[:6], kb="fresh")

    # ------------------------------------------------------------ 4. ENVIRONMENT DEBUGGING (grep truth)
    ENV_READ = re.compile(r"os\.environ\[\s*[\"']([A-Z][A-Z0-9_]+)|os\.(?:environ\.get|getenv)\(\s*[\"']([A-Z][A-Z0-9_]+)|"
                          r"process\.env\.([A-Z][A-Z0-9_]+)|import\.meta\.env\.([A-Z][A-Z0-9_]+)")
    DEPLOY = re.compile(r"(^|/)(Dockerfile[^/]*|docker-compose[^/]*\.ya?ml|render\.ya?ml|fly\.toml|vercel\.json|netlify\.toml)$")
    for k in code_repos:
        f = repos[k]
        backend_cfg = sorted(p for p, t in f.items() if p.endswith((".py",)) and not TEST.search(p) and APPDIR.match(p)
                             and re.search(r"BaseSettings|os\.environ|getenv\(", t))
        frontend_cfg = sorted(p for p, t in f.items() if p.endswith((".ts", ".tsx", ".js", ".jsx")) and not TEST.search(p)
                              and re.search(r"import\.meta\.env\.VITE_\w*(?:API|URL|BASE|WS)|process\.env\.NEXT_PUBLIC_\w*(?:API|URL)", t))
        vite = sorted(p for p, t in f.items() if re.search(r"(^|/)vite\.config\.[jt]s$", p) and "proxy" in t)
        deploy = sorted(p for p in f if DEPLOY.search(p))
        if not backend_cfg and not frontend_cfg:
            continue
        T, H = TITLES[k], HE[k]
        if backend_cfg or deploy:
            add("env", "local_vs_prod", rnd.choice([f"{T} works on my machine but fails after I deploy it. Where should I look?",
                                                    f"{H} עובד אצלי מקומית אבל נכשל אחרי פריסה. איפה לחפש?"]),
                k, backend_cfg[:4] + deploy[:3], kb="fresh", groups={"config": backend_cfg, "deploy": deploy})
        if backend_cfg:
            add("env", "wont_start", rnd.choice([f"The {T} server won't start in production. What configuration could cause it?",
                                                 f"השרת של {H} לא עולה בסביבת הייצור. איזו הגדרה יכולה לגרום לזה?"]),
                k, backend_cfg[:4] + [p for p in deploy if "ockerfile" in p][:2], kb="fresh")
            reads = [(p, m) for p in backend_cfg for m in ENV_READ.finditer(f[p])]
            names = {}
            for p, m in reads:
                n = next(g for g in m.groups() if g)
                names.setdefault(n, []).append((p, f[p].count("\n", 0, m.start()) + 1))
            for n, locs in list(sorted(names.items()))[:2]:
                if len({p for p, _ in locs}) == 1:
                    add("env", "missing_var", rnd.choice([f"What breaks in {T} if {n} is not set?", f"מה נשבר ב-{H} אם {n} לא מוגדר?"]),
                        k, [locs[0][0]], kb="fresh", line=locs[0][1], var=n)
        if frontend_cfg or vite:
            add("env", "wrong_api_url", rnd.choice([f"In production the {T} frontend calls the wrong API address. Why?",
                                                    f"בפרודקשן ה-frontend של {H} פונה לכתובת API לא נכונה. למה?"]),
                k, frontend_cfg[:3] + vite[:1], kb="fresh")
            add("env", "build_vs_runtime", rnd.choice([f"I changed the API URL variable on the {T} server but the frontend still uses the old one. Why?",
                                                       f"שיניתי את משתנה כתובת ה-API בשרת של {H} אבל ה-frontend עדיין משתמש בישנה. למה?"]),
                k, frontend_cfg[:3] + [p for p in deploy if "ockerfile" in p and ("front" in p or "client" in p or "web" in p)][:1], kb="fresh")
        ext = sorted(p for p, t in f.items() if p.endswith(".py") and not TEST.search(p) and APPDIR.match(p)
                     and re.search(r"(?:requests|httpx|aiohttp)\.\w+\(|AsyncClient\(|urlopen\(", t) and re.search(r"timeout", t))
        if ext:
            add("env", "external_timeout", rnd.choice([f"Calls from {T} to an external service time out in production. Where is that configured?",
                                                       f"קריאות מ-{H} לשירות חיצוני מגיעות ל-timeout בפרודקשן. איפה זה מוגדר?"]),
                k, ext[:4], kb="fresh")

    # ------------------------------------------------------------ 5. REGRESSION (3.1 kinds, new items)
    rest = [(k, rel, line, msg) for k, rel, line, msg in uniq if not any(q.get("message") == msg for q in Q)]
    for k, rel, line, msg in rest[:16]:
        add("regression", "error_message", ask_msg(k, msg), k, [rel], kb="fresh", message=msg, line=line, expect_verdict="PROVEN ORIGIN")
    imp = []
    for k in code_repos:
        for name, homes in defs(repos[k]).items():
            if len(homes) == 1:
                c = callers(repos[k], name, homes[0])
                if 1 <= len(c) <= 4:
                    imp.append((k, name, homes[0], c))
    rnd.shuffle(imp)
    for k, name, home, c in imp[:12]:
        add("regression", "impact", rnd.choice([f"What would be affected if I change {name} in {TITLES[k]}?", f"מה יושפע אם אשנה את {name} ב-{HE[k]}?"]),
            k, c, kb="fresh", symbol=name)
    for k in code_repos[:8]:
        boot = sorted(p for p, t in repos[k].items() if re.search(r"createRoot\(|ReactDOM\.render\(", t) and not TEST.search(p))
        if boot:
            add("regression", "bootstrap", rnd.choice([f"How does the {TITLES[k]} web app start in the browser?", f"איך אפליקציית הווב של {HE[k]} נטענת בדפדפן?"]),
                k, boot[:2], kb="fresh")
    for q in Q:
        q["split"] = split_of(q["q"])
    return Q, olds


if __name__ == "__main__":
    qs, olds = build(Path(sys.argv[1]), Path(sys.argv[2]), Path(sys.argv[3]))
    for s in ("dev", "hidden"):
        (HERE / f"{s}.json").write_text(json.dumps([q for q in qs if q["split"] == s], ensure_ascii=False, indent=1))
    (HERE / "old_commits.json").write_text(json.dumps(olds, indent=1))
    from collections import Counter
    print(len(qs), dict(Counter(q["cat"] for q in qs)), dict(Counter((q["cat"], q["sub"]) for q in qs)), dict(Counter(q["split"] for q in qs)))
