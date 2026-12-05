"""Technical claims that the code contradicts (3.2.1): env vars, build config, API URLs, permissions,
server config, function behaviour. True claims and hedged claims are left alone."""
import sys
from pathlib import Path
from types import SimpleNamespace

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from yakovllm import claims, envmap, faults, trust  # noqa: E402
from yakovllm.search import Index  # noqa: E402

FILES = {
    "frontend/vite.config.ts": ("import { defineConfig } from 'vite';\nconst target = process.env.VITE_PROXY_TARGET || 'http://localhost:8000';\n"
                                "export default defineConfig({\n  server: {\n    proxy: { '/api': { target } },\n  },\n});\n"),
    "frontend/src/api.ts": "export const BASE = import.meta.env.VITE_API_BASE ?? '/api';\nexport const get = (p: string) => fetch(BASE + p);\n",
    "backend/app/config.py": ("import os\nDATABASE_URL = os.environ.get('DATABASE_URL', 'postgresql://localhost/app')\n"
                              "JWT_SECRET = os.environ['JWT_SECRET']\nLOG_LEVEL = os.getenv('LOG_LEVEL', 'INFO')\n"),
    "backend/app/routes.py": ("from fastapi import APIRouter, Header, HTTPException\nrouter = APIRouter()\n\n"
                              "@router.post('/api/admin/reset')\ndef reset(x_admin_token: str = Header(None)):\n"
                              "    if x_admin_token != ADMIN_TOKEN:\n        raise HTTPException(403, 'forbidden')\n    return {'ok': True}\n\n"
                              "@router.get('/api/stats')\ndef stats():\n    return {'n': 1}\n"),
    "backend/app/store.py": "def save(item):\n    if not item:\n        raise ValueError('empty item')\n    return item\n",
    "Dockerfile": "FROM python:3.12\nEXPOSE 8000\nCMD [\"uvicorn\", \"app.main:app\", \"--port\", \"8000\"]\n",
}


def env():
    chunks = []
    for k, (path, text) in enumerate(FILES.items()):
        chunks.append({"id": str(k), "repo": "p", "path": path, "start": 1, "end": text.count("\n"), "title": path, "kind": "code", "text": text})
    ix = Index({"repos": [{"key": "p", "owner": "me", "name": "p", "branch": "main", "commit": "1"}], "chunks": chunks})
    intel = SimpleNamespace(env={"p": envmap.build(FILES)}, faults={"p": faults.extract(FILES)["faults"]})
    return ix, intel


def flags(sentence):
    ix, intel = env()
    return [c["type"] for c in claims.check(sentence, intel, ["p"], ix)]


# ---- wrong claims: flagged (English and Hebrew)
def test_dev_proxy_variable_is_not_a_build_setting():
    assert flags("The built frontend only knows the backend if VITE_PROXY_TARGET is provided at build time.") == ["env_build_time"]
    assert flags("צריך להגדיר את VITE_PROXY_TARGET בזמן build כדי שה-frontend בפרודקשן ימצא את השרת.") == ["env_build_time"]


def test_runtime_variable_is_not_baked_in_at_build():
    assert flags("DATABASE_URL is baked into the image at build time.") == ["env_build_time"]


def test_build_time_api_url_is_not_read_at_runtime():
    assert flags("Changing VITE_API_BASE on the server at runtime switches the API address.") == ["env_runtime"]
    assert flags("אפשר לשנות את VITE_API_BASE בזמן ריצה בלי לבנות מחדש.") == ["env_runtime"]


def test_value_with_a_default_is_not_required():
    assert flags("LOG_LEVEL is required: without it the server won't start.") == ["env_required"]
    assert flags("המשתנה DATABASE_URL הוא חובה.") == ["env_required"]


def test_value_without_a_default_is_not_optional():
    assert flags("JWT_SECRET is optional and has a default.") == ["env_optional"]
    assert flags("ל-JWT_SECRET יש ברירת מחדל, אז הוא אופציונלי.") == ["env_optional"]


def test_wrong_default_value():
    assert flags("The default of LOG_LEVEL is DEBUG.") == ["env_default"]
    assert flags("ברירת המחדל של LOG_LEVEL היא WARNING.") == ["env_default"]


def test_function_raises_something_else():
    assert flags("`save` raises `KeyError` when the item is empty.") == ["raises"]
    assert flags("`save` זורק `TypeError` כשהפריט ריק.") == ["raises"]


def test_endpoint_without_auth_is_not_protected():
    assert flags("The endpoint /api/stats requires an admin token.") == ["auth"]
    assert flags("הנתיב /api/stats דורש הרשאת מנהל.") == ["auth"]


def test_wrong_port():
    assert flags("The backend listens on port 5000.") == ["port"]
    assert flags("השרת מאזין על פורט 3000.") == ["port"]


# ---- true claims: not flagged
def test_true_claims_pass():
    for s in ("VITE_API_BASE is fixed when the frontend is built.",
              "DATABASE_URL is read at runtime and defaults to a localhost URL.",
              "JWT_SECRET is required: the config reads it without a default.",
              "LOG_LEVEL is optional and falls back to INFO.",
              "The default of LOG_LEVEL is INFO.",
              "`save` raises `ValueError` when the item is empty.",
              "The endpoint /api/admin/reset requires an admin token.",
              "השרת מאזין על פורט 8000.",
              "VITE_PROXY_TARGET is only used by the dev server proxy."):
        assert flags(s) == [], s


# ---- out of scope: general statements about libraries are not checked against the code
def test_library_knowledge_is_not_judged():
    assert flags("Vite only exposes variables that start with VITE_ to the client.") == []
    assert flags("FastAPI runs synchronous endpoints in a thread pool.") == []


# ---- in the review: marked in the text, only for statements of fact
def test_review_marks_contradicted_facts_but_not_hedged_ones():
    ix, intel = env()
    src = [{"repo": "p", "path": "frontend/vite.config.ts", "text": FILES["frontend/vite.config.ts"]}]
    r = trust.review("You must set VITE_PROXY_TARGET at build time. It might also help to check VITE_PROXY_TARGET at build time.",
                     None, src, ix=ix, intel=intel)
    assert r["stats"]["unsupported_claims"] == 1
    assert "**(not what the code says: VITE_PROXY_TARGET is only used by the dev server's proxy" in r["text"]
    r = trust.review("צריך להגדיר את VITE_PROXY_TARGET בזמן build.", None, src, ix=ix, intel=intel)
    assert "**(לא תואם לקוד: VITE_PROXY_TARGET משמש רק את ה-proxy של שרת הפיתוח" in r["text"]
