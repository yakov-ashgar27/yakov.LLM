"""Environment map and configuration hypotheses."""
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from yakovllm import envmap  # noqa: E402

FILES = {
    "backend/app/config.py": (
        "import os\nfrom pydantic_settings import BaseSettings\n\nclass Settings(BaseSettings):\n"
        "    database_url: str = 'postgresql://u:p@localhost:5432/app'\n    jwt_secret: str\n    log_level: str = 'INFO'\n\n"
        "API_KEY = os.environ['STRIPE_API_KEY']\nTIMEOUT = os.getenv('HTTP_TIMEOUT', '10')\n"),
    "frontend/src/api.ts": "export const BASE = import.meta.env.VITE_API_BASE ?? '/api';\n",
    "frontend/vite.config.ts": "export default { server: { proxy: { '/api': 'http://localhost:8000' } } };\n",
    "Dockerfile": "FROM python:3.12\nENV LOG_LEVEL=INFO\nCMD [\"uvicorn\", \"app.main:app\"]\n",
    "docker-compose.yml": "services:\n  api:\n    environment:\n      - JWT_SECRET=dev\n",
    ".env.example": "DATABASE_URL=postgresql://localhost/app\nSTRIPE_API_KEY=\n",
}


def test_reads_definitions_and_classes():
    env = envmap.build(FILES)
    v = env["vars"]
    assert v["DATABASE_URL"]["reads"][0]["local_default"] and v["DATABASE_URL"]["kind"] == "database"
    assert not v["JWT_SECRET"]["reads"][0]["default"] and v["JWT_SECRET"]["kind"] == "secret"
    assert v["JWT_SECRET"]["defined"][0]["where"] == "compose"
    assert v["VITE_API_BASE"]["reads"][0]["build_time"] and v["VITE_API_BASE"]["reads"][0]["side"] == "frontend"
    assert v["HTTP_TIMEOUT"]["reads"][0]["default"] and v["STRIPE_API_KEY"]["defined"][0]["where"] == "env_example"
    assert env["proxies"][0]["where"] == "vite_dev" and "Dockerfile" in env["deploy_files"]
    assert env["settings_files"] == ["backend/app/config.py"]


def test_hypotheses_name_the_concrete_configuration_problem():
    hs = {h["cat"]: h for h in envmap.hypotheses(envmap.build(FILES), ["config"])}
    assert "DATABASE_URL" in hs["config_local_default"]["for"][0]                      # localhost default, never set for deploy
    assert any("STRIPE_API_KEY" in x and "not set in any deployment file" in x for x in hs["config_required"]["for"])
    assert any("dev-server proxy" in x for x in hs["config_frontend_build"]["for"])
    assert set(hs) >= {"config_secret", "config_database", "config_deploy"}
    ranked = envmap.hypotheses(envmap.build(FILES), ["config"])
    assert ranked[0]["cat"] == "config_local_default"
