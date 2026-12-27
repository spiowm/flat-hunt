"""Configuration: `config.yaml` for behaviour, the environment for secrets."""
import os
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parent.parent


def _find(name, variable):
    """Environment variable, then the current directory, then the project root."""
    override = os.environ.get(variable)
    if override:
        return Path(override)
    here = Path.cwd() / name
    return here if here.exists() else ROOT / name


def load_env():
    """Read .env into the environment. Variables already set win."""
    path = _find(".env", "FLAT_HUNT_ENV")
    if not path.exists():
        return
    for line in path.read_text(encoding="utf-8").splitlines():
        key, sep, value = line.strip().partition("=")
        if sep and not key.startswith("#"):
            os.environ.setdefault(key.strip(), value.strip().strip("\"'"))


def load():
    load_env()
    cfg = yaml.safe_load(_find("config.yaml", "FLAT_HUNT_CONFIG").read_text(encoding="utf-8"))
    cfg["bot"] |= {
        "token": os.environ.get("TELEGRAM_TOKEN", ""),
        "admin_id": os.environ.get("ADMIN_CHAT_ID") or os.environ.get("TELEGRAM_CHAT_ID", ""),
        "webapp_url": os.environ.get("WEBAPP_URL", "").rstrip("/"),
    }
    cfg["llm"] |= {
        "gemini_key": os.environ.get("GEMINI_API_KEY", ""),
        "model": os.environ.get("GEMINI_MODEL") or "gemini-3.5-flash-lite",
    }
    # The public geocoders ask for a way to reach the owner of the client
    cfg["geo"]["contact"] = os.environ.get("NOMINATIM_EMAIL", "")
    return cfg
