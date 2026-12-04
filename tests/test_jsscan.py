"""JS/TS scanner: lexing traps and block structure."""
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from yakovllm import faults, jsscan  # noqa: E402

SRC = r'''
// throw new Error("in a comment")
const re = /throw new Error\("x"\)/g;   // a regex literal, not code
const s = "throw new Error('in a string')";
const t = `template ${user.name} with throw inside text`;
export async function loadUser(id: string): Promise<User> {
  if (!id) {
    throw new ValidationError(`missing id for ${kind}`);
  }
  try {
    const res = await fetch(`/api/users/${id}`);
    if (!res.ok) throw new ApiError(res.status, "user fetch failed");
    return await res.json();
  } catch (err) {
    console.error(err);
  }
}
const save = async (u) => {
  await db.query("insert into users values ($1)", [u.id]);
  return fetch("/x").catch(() => null);
};
class Store { open() { return new Promise((resolve, reject) => { if (!window.indexedDB) reject(new Error("no idb")); }); } }
const { API_URL, MODE = "dev" } = process.env;
const base = import.meta.env.VITE_API_BASE ?? "/api";
'''


def kinds(pts, k):
    return [p for p in pts if p["kind"] == k]


def test_comments_strings_regex_and_templates_are_not_code():
    pts = jsscan.points("src/user.ts", SRC)
    throws = kinds(pts, "raise")
    assert [(p["line"], p["msg"]) for p in throws] == [(8, "missing id for ${}"), (12, "user fetch failed")]
    assert throws[0]["exc"] == "ValidationError" and throws[0]["func"] == "loadUser" and throws[0]["cond"] == "!id"
    assert throws[1]["cond"] == "!res.ok"


def test_catch_blocks_promises_awaits_db_env():
    pts = jsscan.points("src/user.ts", SRC)
    (c,) = kinds(pts, "except")
    assert c["swallow"] and not c["rethrow"] and c["func"] == "loadUser"
    (pc,) = kinds(pts, "promise_catch")
    assert pc["swallow"] and pc["line"] == 20
    aw = kinds(pts, "await")
    assert [(a["line"], a["in_try"]) for a in aw] == [(11, True), (13, True), (19, False)]
    assert kinds(pts, "db_write")[0]["line"] == 19
    assert kinds(pts, "reject")[0]["line"] == 22
    assert kinds(pts, "http_check")[0]["line"] == 12
    env = {p["msg"]: p for p in kinds(pts, "env")}
    assert set(env) == {"API_URL", "MODE", "VITE_API_BASE"}
    assert env["MODE"]["default"] and not env["API_URL"]["default"] and env["VITE_API_BASE"]["default"]
    assert env["VITE_API_BASE"]["build_time"] and not env["API_URL"]["build_time"]


def test_index_keeps_unguarded_awaits_and_caps_by_priority():
    out = faults.extract({"src/user.ts": SRC})["faults"]
    assert all(not (p["kind"] == "await" and p["in_try"]) for p in out)
    assert any(p["kind"] == "await" for p in out)
    big = {f"src/f{i}.ts": "async function f() {\n" + "  await g();\n" * 100 + "  throw new Error('boom here');\n}\n" for i in range(12)}
    out = faults.extract(big)["faults"]
    assert len(out) == faults.MAX_POINTS and sum(p["kind"] == "raise" for p in out) == 12   # throws survive the cap
