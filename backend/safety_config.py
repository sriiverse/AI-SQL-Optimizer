"""Request ceilings read when this module is imported.

Malformed values raise immediately. They do not fall back to unlimited input,
an unlimited body, a missing timeout, or a disabled rate limit.
"""

import math
import os
import re
from typing import Optional

from dotenv import load_dotenv

load_dotenv()

DEFAULT_MAX_QUERY_CHARS = 20_000
DEFAULT_MAX_SCHEMA_CHARS = 100_000
DEFAULT_MAX_QUESTION_CHARS = 4_000
DEFAULT_MAX_BODY_BYTES = 256 * 1024
DEFAULT_ANALYSIS_TIMEOUT_SECONDS = 30.0
DEFAULT_GENERATION_TIMEOUT_SECONDS = 45.0
DEFAULT_RATE_LIMIT_REQUESTS = 20
DEFAULT_RATE_LIMIT_WINDOW_SECONDS = 60.0
DEFAULT_RATE_LIMIT_MAX_KEYS = 10_000
DEFAULT_DAILY_ROUTE_LIMIT = 5
DEFAULT_DAILY_WINDOW_SECONDS = 86_400.0
DEFAULT_MAX_PROVIDER_TEXT_CHARS = 200_000
DEFAULT_MAX_PROVIDER_PROMPT_CHARS = 120_000
DEFAULT_GEMINI_RETRY_DELAY_SECONDS = 0.4
DEFAULT_GROQ_MODEL = "openai/gpt-oss-120b"
DEFAULT_GROQ_ANALYSIS_MAX_TOKENS = 4_096
DEFAULT_GROQ_GENERATION_MAX_TOKENS = 8_192
DEFAULT_GROQ_RETRY_MAX_TOKENS = 32_768
_GROQ_MODEL_ID = re.compile(r"^[A-Za-z0-9._:/-]{1,128}$")
DEFAULT_MAX_AGENT_CONNECTIONS = 8
DEFAULT_MAX_AGENT_FRAME_BYTES = 65_536
DEFAULT_MAX_HISTORY_LIMIT = 100


def parse_positive_int(name: str, raw: Optional[str], default: int) -> int:
    """Return default when raw is missing or blank. Reject every other invalid value."""
    if raw is None or raw.strip() == "":
        return default
    try:
        value = int(raw.strip())
    except ValueError as exc:
        raise RuntimeError(f"{name} must be a positive integer") from exc
    if value < 1:
        raise RuntimeError(f"{name} must be a positive integer")
    return value


def parse_positive_float(name: str, raw: Optional[str], default: float) -> float:
    """Return default when raw is missing or blank. Reject zero, negatives, and non-finite values."""
    if raw is None or raw.strip() == "":
        return default
    try:
        value = float(raw.strip())
    except ValueError as exc:
        raise RuntimeError(f"{name} must be a positive number") from exc
    if not math.isfinite(value) or value <= 0:
        raise RuntimeError(f"{name} must be a positive number")
    return value


def parse_model_id(name: str, raw: Optional[str], default: str) -> str:
    """Return default when raw is missing or blank. Reject every other invalid value."""
    if raw is None or raw.strip() == "":
        return default
    value = raw.strip()
    if _GROQ_MODEL_ID.fullmatch(value) is None:
        raise RuntimeError(f"{name} must be a provider model id")
    return value


MAX_QUERY_CHARS = parse_positive_int(
    "MAX_QUERY_CHARS", os.environ.get("MAX_QUERY_CHARS"), DEFAULT_MAX_QUERY_CHARS
)
MAX_SCHEMA_CHARS = parse_positive_int(
    "MAX_SCHEMA_CHARS", os.environ.get("MAX_SCHEMA_CHARS"), DEFAULT_MAX_SCHEMA_CHARS
)
MAX_QUESTION_CHARS = parse_positive_int(
    "MAX_QUESTION_CHARS", os.environ.get("MAX_QUESTION_CHARS"), DEFAULT_MAX_QUESTION_CHARS
)
MAX_BODY_BYTES = parse_positive_int(
    "MAX_BODY_BYTES", os.environ.get("MAX_BODY_BYTES"), DEFAULT_MAX_BODY_BYTES
)
ANALYSIS_TIMEOUT_SECONDS = parse_positive_float(
    "ANALYSIS_TIMEOUT_SECONDS",
    os.environ.get("ANALYSIS_TIMEOUT_SECONDS"),
    DEFAULT_ANALYSIS_TIMEOUT_SECONDS,
)
GENERATION_TIMEOUT_SECONDS = parse_positive_float(
    "GENERATION_TIMEOUT_SECONDS",
    os.environ.get("GENERATION_TIMEOUT_SECONDS"),
    DEFAULT_GENERATION_TIMEOUT_SECONDS,
)
RATE_LIMIT_REQUESTS = parse_positive_int(
    "RATE_LIMIT_REQUESTS", os.environ.get("RATE_LIMIT_REQUESTS"), DEFAULT_RATE_LIMIT_REQUESTS
)
RATE_LIMIT_WINDOW_SECONDS = parse_positive_float(
    "RATE_LIMIT_WINDOW_SECONDS",
    os.environ.get("RATE_LIMIT_WINDOW_SECONDS"),
    DEFAULT_RATE_LIMIT_WINDOW_SECONDS,
)
RATE_LIMIT_MAX_KEYS = parse_positive_int(
    "RATE_LIMIT_MAX_KEYS", os.environ.get("RATE_LIMIT_MAX_KEYS"), DEFAULT_RATE_LIMIT_MAX_KEYS
)
DAILY_ROUTE_LIMIT = parse_positive_int(
    "DAILY_ROUTE_LIMIT", os.environ.get("DAILY_ROUTE_LIMIT"), DEFAULT_DAILY_ROUTE_LIMIT
)
DAILY_WINDOW_SECONDS = parse_positive_float(
    "DAILY_WINDOW_SECONDS",
    os.environ.get("DAILY_WINDOW_SECONDS"),
    DEFAULT_DAILY_WINDOW_SECONDS,
)
MAX_PROVIDER_TEXT_CHARS = parse_positive_int(
    "MAX_PROVIDER_TEXT_CHARS",
    os.environ.get("MAX_PROVIDER_TEXT_CHARS"),
    DEFAULT_MAX_PROVIDER_TEXT_CHARS,
)
MAX_PROVIDER_PROMPT_CHARS = parse_positive_int(
    "MAX_PROVIDER_PROMPT_CHARS",
    os.environ.get("MAX_PROVIDER_PROMPT_CHARS"),
    DEFAULT_MAX_PROVIDER_PROMPT_CHARS,
)
GEMINI_RETRY_DELAY_SECONDS = parse_positive_float(
    "GEMINI_RETRY_DELAY_SECONDS",
    os.environ.get("GEMINI_RETRY_DELAY_SECONDS"),
    DEFAULT_GEMINI_RETRY_DELAY_SECONDS,
)
GROQ_ANALYSIS_MAX_TOKENS = parse_positive_int(
    "GROQ_ANALYSIS_MAX_TOKENS",
    os.environ.get("GROQ_ANALYSIS_MAX_TOKENS"),
    DEFAULT_GROQ_ANALYSIS_MAX_TOKENS,
)
GROQ_GENERATION_MAX_TOKENS = parse_positive_int(
    "GROQ_GENERATION_MAX_TOKENS",
    os.environ.get("GROQ_GENERATION_MAX_TOKENS"),
    DEFAULT_GROQ_GENERATION_MAX_TOKENS,
)
GROQ_RETRY_MAX_TOKENS = parse_positive_int(
    "GROQ_RETRY_MAX_TOKENS",
    os.environ.get("GROQ_RETRY_MAX_TOKENS"),
    DEFAULT_GROQ_RETRY_MAX_TOKENS,
)
MAX_AGENT_CONNECTIONS = parse_positive_int(
    "MAX_AGENT_CONNECTIONS",
    os.environ.get("MAX_AGENT_CONNECTIONS"),
    DEFAULT_MAX_AGENT_CONNECTIONS,
)
MAX_AGENT_FRAME_BYTES = parse_positive_int(
    "MAX_AGENT_FRAME_BYTES",
    os.environ.get("MAX_AGENT_FRAME_BYTES"),
    DEFAULT_MAX_AGENT_FRAME_BYTES,
)
MAX_HISTORY_LIMIT = parse_positive_int(
    "MAX_HISTORY_LIMIT", os.environ.get("MAX_HISTORY_LIMIT"), DEFAULT_MAX_HISTORY_LIMIT
)


_LOCAL_DEV_ORIGINS = (
    "http://localhost:5173",
    "http://127.0.0.1:5173",
    "http://localhost:4173",
    "http://127.0.0.1:4173",
)


def cors_allow_origins():
    """Allowlisted browser origins. Unset is local Vite only, not *."""
    raw = os.environ.get("CORS_ALLOWED_ORIGINS")
    if raw is None or raw.strip() == "":
        return list(_LOCAL_DEV_ORIGINS)
    return [item.strip() for item in raw.split(",") if item.strip()]


def analysis_timeout_seconds() -> float:
    return ANALYSIS_TIMEOUT_SECONDS


def generation_timeout_seconds() -> float:
    return GENERATION_TIMEOUT_SECONDS


def gemini_retry_delay_seconds() -> float:
    return GEMINI_RETRY_DELAY_SECONDS


def groq_model() -> str:
    """Fallback model id. Unset GROQ_MODEL keeps openai/gpt-oss-120b."""
    return parse_model_id("GROQ_MODEL", os.environ.get("GROQ_MODEL"), DEFAULT_GROQ_MODEL)
