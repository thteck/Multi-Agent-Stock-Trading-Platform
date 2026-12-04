"""Read review and tracing settings. Never source a shell file or set broker variables."""
import os
from pathlib import Path
import re

ENV = Path(__file__).resolve().with_name(".env")
DEFAULT_MODEL = "gpt-6-luna"


def langfuse_settings():
    """Return (HTTPS origin, public key, secret key) only for an enabled destination."""
    values = {}
    try:
        lines = ENV.read_text(encoding="utf-8-sig").splitlines()
    except FileNotFoundError:
        lines = []
    except (OSError, UnicodeError):
        return None
    for line in lines:
        match = re.fullmatch(
            r"\s*(?:export\s+)?(LANGFUSE_(?:BASE_URL|HOST|PUBLIC_KEY|SECRET_KEY|TRACING_ENABLED))\s*=(.*)",
            line)
        if match:
            value = re.split(r"\s+#", match[2], maxsplit=1)[0].strip()
            if len(value) >= 2 and value[0] in "\"'" and value[-1] == value[0]:
                value = value[1:-1]
            values[match[1]] = value

    def get(*names, default=""):
        # A process HOST overrides a file BASE_URL, including an explicit empty value.
        for source in (os.environ, values):
            for name in names:
                if name in source:
                    return source[name].strip()
        return default

    if get("LANGFUSE_TRACING_ENABLED", default="true").lower() not in ("true", "1", "yes", "on"):
        return None
    public = get("LANGFUSE_PUBLIC_KEY")
    secret = get("LANGFUSE_SECRET_KEY")
    if not all(re.fullmatch(r"[A-Za-z0-9_.-]+", key) for key in (public, secret)):
        return None
    origin = get("LANGFUSE_BASE_URL", "LANGFUSE_HOST")
    label = r"[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?"
    host = re.fullmatch(rf"https://{label}(?:\.{label})*(?::([0-9]{{1,5}}))?/?", origin)
    if not host or (host[1] and not 1 <= int(host[1]) <= 65535):
        return None
    return origin.rstrip("/"), public, secret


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
