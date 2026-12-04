"""Read only OpenAI settings. Never source a shell file or set broker variables."""
import os
from pathlib import Path
import re

ENV = Path(__file__).resolve().with_name(".env")
DEFAULT_MODEL = "gpt-6-luna"


def tracing_enabled():
    """Honor the Agents SDK opt-out, including in a project .env file."""
    name = "OPENAI_AGENTS_DISABLE_TRACING"
    value = os.environ.get(name)
    if value is None:
        try:
            lines = ENV.read_text(encoding="utf-8-sig").splitlines()
        except FileNotFoundError:
            return True
        except (OSError, UnicodeError):
            return False
        for line in lines:
            match = re.fullmatch(r"\s*(?:export\s+)?" + name + r"\s*=(.*)", line)
            if match:
                value = match[1].split("#", 1)[0].strip().strip("\"'")
    return value is None or value.strip().lower() in ("0", "false", "no", "off")


def settings():
    values = {}
    try:
        lines = ENV.read_text(encoding="utf-8-sig").splitlines()
    except (OSError, UnicodeError):
        lines = []
    for line in lines:
        match = re.fullmatch(r"""\s*(?:export\s+)?(OPENAI_API_KEY|OPENAI_MODEL)\s*=\s*(["']?)([\w.:-]*)\2\s*(?:#.*)?""", line)
        if match:
            values[match[1]] = match[3]
    key = os.getenv("OPENAI_API_KEY", values.get("OPENAI_API_KEY", "")).strip()
    model = os.getenv("OPENAI_MODEL", values.get("OPENAI_MODEL", DEFAULT_MODEL)).strip()
    if not re.fullmatch(r"[A-Za-z0-9_.-]+", key):
        key = ""
    if not re.fullmatch(r"gpt-[a-zA-Z0-9.-]{1,48}", model):
        return "", DEFAULT_MODEL
    return key, model
