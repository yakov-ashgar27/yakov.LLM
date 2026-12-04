"""Verdict enforcement: the server decides the certainty; the review keeps the body from undoing it."""
import json
import sys
from http.server import BaseHTTPRequestHandler
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
sys.path.insert(0, str(Path(__file__).resolve().parent))

from yakovllm import trust  # noqa: E402

PROVEN = {"verdict": "PROVEN ORIGIN", "origin_detail": {"repo": "r", "path": "app/limits.py", "line": 42, "func": "acquire",
                                                         "cond": "wait <= 0", "places": [{"line": 42}]},
          "ranked": [{"cat": "error", "cat_he": "שגיאה", "score": 9, "has_evidence": True}], "conflicts": [], "evidence": []}
LIKELY = {"verdict": "MOST LIKELY", "top_detail": {"cat": "config", "cat_he": "הגדרות/סביבה"},
          "ranked": [{"cat": "config", "cat_he": "הגדרות/סביבה", "score": 9, "has_evidence": True},
                     {"cat": "network", "cat_he": "רשת/שירות חיצוני", "score": 4, "has_evidence": True}],
          "conflicts": [{"type": "close", "detail": "config 9 / network 8"}], "evidence": []}
NONE = {"verdict": "INSUFFICIENT EVIDENCE", "ranked": [{"cat": "timeout", "score": 0, "has_evidence": False}], "conflicts": [], "evidence": []}


def test_lead_matches_the_verdict_in_both_languages():
    assert trust.lead(PROVEN, True).startswith("**✅ מקור מאומת בקוד** · המקור אומת בקוד")
    assert "`app/limits.py:42`" in trust.lead(PROVEN, False) and "not proven" in trust.lead(PROVEN, False)
    he = trust.lead(LIKELY, True)
    assert "ההשערה המובילה כרגע היא" in he and "אך היא עדיין לא הוכחה" in he
    assert "ראיות סותרות" in he and "1) הגדרות/סביבה, 2) רשת/שירות חיצוני" in he
    assert trust.lead(NONE, True).startswith("**⚪ אין מספיק ראיות** · אין כרגע מספיק ראיות כדי לקבוע מה גורם לתקלה")
    assert "no failure point" in trust.lead(NONE, False)
    assert trust.lead(None, True) == ""


def test_lead_reports_stale_evidence():
    stale = {**NONE, "evidence": [{"status": "changed", "path": "a.py", "indexed_line": 9, "indexed_commit": "abcdef123456"}]}
    assert "commit abcdef1" in trust.lead(stale, True) and "כבר לא קיים בקוד הנוכחי" in trust.lead(stale, True)
    unver = {**LIKELY, "evidence": [{"status": "unverified", "path": "a.py", "indexed_line": 9, "indexed_commit": "abcdef1"}]}
    assert "couldn't be confirmed in the current code" in trust.lead(unver, False)


def test_unproven_cause_stated_as_fact_is_marked_but_hedged_one_is_not():
    body = "The cause is a missing DATABASE_URL in production [1]. It might also be the network [2]."
    r = trust.review(body, LIKELY, [{"repo": "r", "path": "a.py", "text": "DATABASE_URL"}])
    assert r["stats"]["overclaimed_cause"] == 1 and r["revised"]
    assert r["text"].startswith("**(Hypothesis, not proven)** The cause is")
    he = "הסיבה לכך שזה נכשל בפרודקשן היא משתנה סביבה חסר [1]. הסיבה המרכזית היא ככל הנראה ה-API [2]."
    r = trust.review(he, LIKELY, [])
    assert r["stats"]["overclaimed_cause"] == 1 and r["text"].startswith("**(השערה, לא הוכחה)** הסיבה")


def test_proven_origin_allows_restating_the_code_but_not_an_unproven_runtime_cause():
    ok = "The error is caused by `acquire` in limits.py when `wait <= 0` never holds [1]."
    assert trust.review(ok, PROVEN, [])["stats"]["overclaimed_cause"] == 0
    bad = "The root cause is heavy load from the nightly backfill job [2]."
    assert trust.review(bad, PROVEN, [])["stats"]["overclaimed_cause"] == 1


def test_lists_conditionals_and_suggestions_are_not_marked():
    text = ("- Check whether `DATABASE_URL` is set [1].\n"
            "If the token expired, the request fails because the signature check rejects it [2].\n"
            "אם ה-commit נכשל, הסיבה היא חריגה שנבלעה.")
    assert trust.review(text, LIKELY, [{"text": "DATABASE_URL", "repo": "r", "path": "x"}])["stats"]["overclaimed_cause"] == 0


def test_no_verdict_means_no_certainty_marks():
    assert trust.review("The cause is the cache.", None, [])["stats"]["overclaimed_cause"] == 0


def test_claimed_runs_wrong_lines_and_unknown_names_are_flagged():
    src = [{"repo": "r", "path": "app/limits.py", "start": 30, "end": 60, "text": "def acquire(): wait = 0\nMAX_TRIES = 1000"}]
    text = ("I ran the tests and they pass now. See `app/limits.py:200` for the loop [1]. "
            "It reads `RATE_LIMIT_BURST` from the environment [1].")
    r = trust.review(text, None, src)
    assert r["stats"]["claimed_run"] == 1 and r["stats"]["bad_lines"] == 1 and r["stats"]["unknown_names"] == 1
    assert len(r["warnings"]) == 3
    good = "The loop is in `app/limits.py:42` and stops after `MAX_TRIES` [1]."
    r = trust.review(good, None, src)
    assert r["stats"]["bad_lines"] == 0 and r["stats"]["unknown_names"] == 0 and r["stats"]["factual_with_evidence"] == 1


def test_lead_is_not_reviewed():
    lead = trust.lead(LIKELY, False)
    r = trust.review(lead + "Check the env vars first.", LIKELY, [], start=len(lead))
    assert r["stats"]["sentences"] == 1 and not r["revised"]


def test_server_writes_the_verdict_first_and_marks_an_overclaiming_body():
    import importlib
    import os
    from test_system import _serve, _sse

    class Overclaim(BaseHTTPRequestHandler):
        def log_message(self, *a):
            pass

        def do_POST(self):
            body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            Overclaim.system = body.get("system")
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream")
            self.end_headers()
            for t in ("The root cause is a corrupt disk on the server [1]. ", "Check the logs."):
                e = {"type": "content_block_delta", "delta": {"type": "text_delta", "text": t}}
                self.wfile.write(f"event: {e['type']}\ndata: {json.dumps(e)}\n\n".encode())
            self.wfile.write(b'event: message_stop\ndata: {"type": "message_stop"}\n\n')

    fake, url_c = _serve(Overclaim)
    os.environ.update(ANTHROPIC_API_KEY="test", ANTHROPIC_BASE_URL=url_c, RATE_LIMIT="10000")
    from yakovllm import llm, server
    importlib.reload(llm)
    importlib.reload(server)
    server.STATE.freshness.fetch = lambda *a: (_ for _ in ()).throw(OSError("offline"))
    srv, url = _serve(server.Handler)
    try:
        ev = _sse(url + "/api/chat", {"messages": [{"role": "user", "content": "Why would data not be saved in GuardStream?"}],
                                      "temporary": True})
        deltas = [d["text"] for e, d in ev if e == "delta"]
        meta = next(d for e, d in ev if e == "meta")
        rc = meta["reasoning"]["rootcause"]
        assert rc["verdict"] in ("MOST LIKELY", "INSUFFICIENT EVIDENCE")
        assert deltas[0].startswith(("**🟡", "**⚪"))                      # the server's verdict comes first
        assert "<verdict>" in Overclaim.system and "never raise or lower its certainty" in Overclaim.system
        v = next(d for e, d in ev if e == "verify")
        assert v["trust"]["stats"]["overclaimed_cause"] == 1
        assert "**(Hypothesis, not proven)** The root cause is a corrupt disk" in v["revised"]
        assert v["revised"].startswith(deltas[0])                          # the lead itself is untouched
        assert all("evidence" in s for s in meta["sources"] if s["kind"] != "analysis")
    finally:
        srv.shutdown()
        fake.shutdown()
        for k in ("ANTHROPIC_API_KEY", "ANTHROPIC_BASE_URL", "RATE_LIMIT"):
            os.environ.pop(k, None)
