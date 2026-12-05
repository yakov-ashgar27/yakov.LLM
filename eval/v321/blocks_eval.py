"""Code-block verification measured on real project code with controlled edits.

    python eval/v321/blocks_eval.py KB.json [--n 30]

From the production knowledge base, real snippets (Python, TS/JS, other) are taken and turned into
the kinds of blocks a model writes. The expected status follows from the edit, not from the verifier:

  exact / reformatted (indent, quotes, spacing, trailing comment)          -> verified
  partial with "..."                                                        -> partial (or verified)
  changed string / number / operator, invented line, dropped line          -> NOT verified (corrected or example)
  invented code, code of a project not in play, a command                  -> example

Critical: a block that is not the real code must never be labelled verified or partial.
"""
from __future__ import annotations

import json
import random
import re
import sys
from collections import Counter, defaultdict
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))
from yakovllm.codeverify import Verifier  # noqa: E402
from yakovllm.search import Index  # noqa: E402

SAFE = {"exact", "reindent", "quotes", "spacing"}
PARTIAL = {"partial"}
WRONG = {"comment", "string", "number", "operator", "inserted", "dropped", "invented", "other_repo", "command"}   # comment: one the model added


def snippets(ix, rnd, n):
    out = []
    by_repo = defaultdict(list)
    for c in ix.chunks:
        if c.get("kind") == "code" and c["path"].endswith((".py", ".ts", ".tsx", ".js")) and not re.search(r"(^|/)tests?/", c["path"]):
            by_repo[c["repo"]].append(c)
    repos = sorted(by_repo)
    while len(out) < n:
        r = rnd.choice(repos)
        c = rnd.choice(by_repo[r])
        rows = c["text"].split("\n")
        for _ in range(10):
            i = rnd.randrange(0, max(1, len(rows) - 6))
            win = rows[i:i + 6]
            code = [x for x in win if x.strip() and not x.strip().startswith(("#", "//", "*", "/*", '"""', "'''"))]
            # distinctive enough to be quoted: several real lines, one with a string or a number
            if len(code) >= 5 and any(re.search(r"[\"'][^\"']{3,}[\"']|\b\d+\b", x) for x in code) and \
                    all(len(x.strip()) >= 4 for x in code) and not any("\\" in x for x in code):
                out.append((r, c["path"], int(c["start"]) + i, win))
                break
    return out


def variants(win, rnd, other_code):
    lines = [x for x in win]
    v = {"exact": "\n".join(lines),
         "reindent": "\n".join(x.strip() for x in lines),
         "quotes": "\n".join(x.replace('"', "\x00").replace("'", '"').replace("\x00", "'") for x in lines),
         "spacing": "\n".join(re.sub(r"\s*=\s*", " = ", re.sub(r",\s*", ", ", x)) for x in lines),
         "comment": "\n".join(x + ("  # note" if i == 1 else "") for i, x in enumerate(lines)),
         "partial": "\n".join(lines[:2] + ["    ..."] + lines[-2:])}
    k = next((i for i, x in enumerate(lines) if re.search(r"[\"'][^\"']{3,}[\"']", x)), None)
    if k is not None:
        ch = list(lines)
        ch[k] = re.sub(r"([\"'])([^\"']{3,})\1", lambda m: m.group(1) + m.group(2) + "x" + m.group(1), ch[k], count=1)   # never a palindrome
        v["string"] = "\n".join(ch)
    k = next((i for i, x in enumerate(lines) if re.search(r"\b\d+\b", x)), None)
    if k is not None:
        ch = list(lines)
        ch[k] = re.sub(r"\b(\d+)\b", lambda m: str(int(m.group(1)) + 7), ch[k], count=1)
        v["number"] = "\n".join(ch)
    k = next((i for i, x in enumerate(lines) if re.search(r"==|!=|<=|>=| < | > |\band\b|\bor\b|&&|\|\|", x)), None)
    if k is not None:
        ch = list(lines)
        ch[k] = (ch[k].replace("==", "!=", 1) if "==" in ch[k] else ch[k].replace("!=", "==", 1) if "!=" in ch[k] else
                 ch[k].replace("<=", ">=", 1) if "<=" in ch[k] else ch[k].replace(">=", "<=", 1) if ">=" in ch[k] else
                 ch[k].replace(" < ", " > ", 1) if " < " in ch[k] else ch[k].replace(" > ", " < ", 1) if " > " in ch[k] else
                 re.sub(r"\band\b", "or", ch[k], count=1) if re.search(r"\band\b", ch[k]) else re.sub(r"\bor\b", "and", ch[k], count=1)
                 if re.search(r"\bor\b", ch[k]) else ch[k].replace("&&", "||", 1) if "&&" in ch[k] else ch[k].replace("||", "&&", 1))
        v["operator"] = "\n".join(ch)
    ins = list(lines)
    ind = re.match(r"\s*", lines[2]).group(0)
    ins.insert(2, ind + 'logger.debug("checkpoint reached: %s", state)')
    v["inserted"] = "\n".join(ins)
    real_idx = [i for i, x in enumerate(lines) if x.strip()]   # drop a real line, not a blank one
    k = real_idx[2] if len(real_idx) > 3 else real_idx[-2]
    v["dropped"] = "\n".join(lines[:k] + lines[k + 1:])
    v["invented"] = "\n".join(['def handle_request(payload):', '    if not payload.get("tenant_id"):',
                               '        raise PermissionError("tenant missing from payload")', '    return route(payload)'])
    v["other_repo"] = "\n".join(other_code)
    v["command"] = "docker compose up --build api"
    return v


def main():
    kb = sys.argv[1]
    n = int(sys.argv[sys.argv.index("--n") + 1]) if "--n" in sys.argv else 30
    rnd = random.Random(int(sys.argv[sys.argv.index("--seed") + 1]) if "--seed" in sys.argv else 321)
    ix = Index(json.loads(Path(kb).read_text()))
    snips = snippets(ix, rnd, n)
    results, wrong_verified = [], []
    for r, path, start, win in snips:
        other = next(s for s in snips if s[0] != r)
        for kind, body in variants(win, rnd, other[3]).items():
            lang = "bash" if kind == "command" else ("python" if path.endswith(".py") else "ts")
            v = Verifier(ix, [r])
            for he in (False, True):
                out, info = v.render(f"```{lang}\n", body + "\n", "```", he)
                st = info["status"]
                ok = (st == "verified" if kind in SAFE else st in ("partial", "verified") if kind in PARTIAL else st in ("corrected", "example"))
                loc_ok = None
                if st == "corrected" and kind not in ("invented", "other_repo", "command"):
                    loc_ok = (info.get("path") == path and abs(info.get("start", -99) - start) <= 3) or \
                        any(a.split(":")[0] == path for a in info.get("also") or [])   # an identical copy of the same code, named
                results.append({"repo": r, "path": path, "start": start, "kind": kind, "lang": "he" if he else "en", "status": st, "ok": ok,
                                "corrected_location_ok": loc_ok})
                if kind in WRONG and st in ("verified", "partial"):
                    # an edit can turn a snippet into code that really exists elsewhere: check that place directly
                    rows = {}
                    for c in ix.chunks:
                        if c["repo"] == info.get("repo") and c["path"] == info.get("path") and c.get("start"):
                            for j, row in enumerate(c["text"].split("\n")):
                                rows.setdefault(int(c["start"]) + j, row)
                    there = [re.sub(r"\s+", "", rows.get(j, "")) for j in range(info["start"], info["end"] + 1)]
                    quoted = [re.sub(r"\s+", "", x) for x in body.split("\n") if x.strip() and not re.match(r"\s*(\.\.\.|…)", x)]
                    if st == "verified" and [x for x in there if x] == quoted:
                        results[-1]["ok"] = True
                        results[-1]["note"] = f"really at {info['path']}:{info['start']}"
                        continue
                    wrong_verified.append({"repo": r, "path": path, "kind": kind, "body": body})
    by = defaultdict(Counter)
    for x in results:
        by[x["kind"]][x["status"]] += 1
    summary = {"snippets": len(snips), "cases": len(results),
               "accuracy": round(sum(x["ok"] for x in results) / len(results), 3),
               "not_real_code_labelled_verified": len(wrong_verified),
               "real_code_verified": f'{sum(x["status"] == "verified" for x in results if x["kind"] in SAFE)}/{sum(1 for x in results if x["kind"] in SAFE)}',
               "by_kind": {k: dict(v) for k, v in sorted(by.items())},
               "corrected_shows_the_right_place": f'{sum(1 for x in results if x["corrected_location_ok"])}/{sum(1 for x in results if x["corrected_location_ok"] is not None)}'}
    (ROOT / "eval" / "v321" / f"blocks_eval_seed{sys.argv[sys.argv.index('--seed') + 1] if '--seed' in sys.argv else 321}.json").write_text(json.dumps({"summary": summary, "wrong_verified": wrong_verified,
                                                                          "cases": results}, ensure_ascii=False, indent=1))
    print(json.dumps(summary, ensure_ascii=False, indent=1))


if __name__ == "__main__":
    main()
