"""Fetch the live server's query-rewrite keywords for a question set (search endpoint only, paced).

    python scripts/fetch_rewrites.py eval/v31/rewrite_sample.json [https://yakov-llm.onrender.com]

Prints one line per question: KW {"q": ..., "keywords": [...]}. Used to measure, offline, what the
rewrite adds to retrieval (eval/v31/rewrite_ab.py) before deciding when it can be skipped.
"""
import json
import sys
import time
import urllib.parse
import urllib.request

qs = json.load(open(sys.argv[1], encoding="utf-8"))
BASE = (sys.argv[2] if len(sys.argv) > 2 else "https://yakov-llm.onrender.com").rstrip("/")
urllib.request.urlopen(BASE + "/api/health", timeout=120).read()
for i, q in enumerate(qs):
    if i:
        time.sleep(4.5)    # under the server's search limit (150 / 10 min)
    url = BASE + "/api/search?" + urllib.parse.urlencode({"q": q["q"], "rewrite": "1", "k": "1"})
    try:
        d = json.load(urllib.request.urlopen(url, timeout=60))
        print("KW " + json.dumps({"q": q["q"], "keywords": d.get("keywords", [])}, ensure_ascii=False), flush=True)
    except Exception as e:  # noqa: BLE001
        print("KW " + json.dumps({"q": q["q"], "keywords": None, "error": str(e)[:100]}, ensure_ascii=False), flush=True)
