"""HTTP statuses written as named constants are failure points too (3.2.1)."""
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from yakovllm import faults, jsscan  # noqa: E402

PY = '''from fastapi import HTTPException, status
from http import HTTPStatus
from flask import abort, jsonify
def register(db, email):
    if db.exists(email):
        raise HTTPException(status.HTTP_409_CONFLICT, "email already registered")
def a():
    raise HTTPException(status_code=HTTPStatus.NOT_FOUND, detail="no such user")
def b():
    abort(HTTPStatus.CONFLICT, "duplicate slug")
def c():
    return jsonify(error="nope"), 422
def d():
    raise web.HTTPConflict(text="already there")
def e():
    return JSONResponse({"x": 1}, status_code=status.HTTP_429_TOO_MANY_REQUESTS)
def f():
    return JsonResponse({"e": 1}, status=HTTPStatus(403))
'''
JS = '''app.post("/register", async (req, res) => {
  if (await users.exists(req.body.email)) return res.status(StatusCodes.CONFLICT).json({ error: "taken" });
  res.sendStatus(HttpStatus.NOT_FOUND);
  return NextResponse.json({ error: "x" }, { status: 422 });
});
function f() { throw new HttpException("email taken", HttpStatus.CONFLICT); }
function g() { throw new ConflictException("slug exists"); }
function h() { throw new ApiError(404, "user not found"); }
'''


def test_python_named_statuses():
    pts = [(p["kind"], p["line"], p["code"]) for p in faults.python_points("app.py", PY) if p["code"]]
    assert pts == [("raise", 6, 409), ("raise", 8, 404), ("error_response", 10, 409), ("error_response", 12, 422),
                   ("raise", 14, 409), ("error_response", 16, 429), ("error_response", 18, 403)]
    reg = next(p for p in faults.python_points("app.py", PY) if p["line"] == 6)
    assert reg["cat"] == "conflict" and reg["msg"] == "email already registered" and reg["cond"] == "if db.exists(email)"


def test_js_named_statuses_and_exception_classes():
    pts = [(p["kind"], p["line"], p.get("code")) for p in jsscan.points("a.ts", JS) if p["kind"] in ("raise", "error_response")]
    assert pts == [("raise", 6, 409), ("raise", 7, 409), ("raise", 8, 404),
                   ("error_response", 2, 409), ("error_response", 3, 404), ("error_response", 4, 422)]


def test_status_code_of():
    for t, c in (("409", 409), ("status.HTTP_409_CONFLICT", 409), ("HTTPStatus.CONFLICT", 409), ("HTTPStatus(404)", 404),
                 ("StatusCodes.TOO_MANY_REQUESTS", 429), ("HttpStatus.UNPROCESSABLE_ENTITY", 422), ("foo", None), ("status.OK", 200)):
        assert faults.status_code_of(t) == c, t
