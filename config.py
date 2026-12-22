"""Application settings loaded from environment variables.

Secrets live only in environment variables (or a local, git-ignored ``.env``
file). Nothing in this repository contains real credentials.
"""
from __future__ import annotations

import logging
import math
import os
from dataclasses import dataclass

from dotenv import load_dotenv

log = logging.getLogger("riskguard.config")

DEFAULT_TELEGRAM_API_BASE = "https://api.telegram.org"
DEFAULT_GUMROAD_API_BASE = "https://api.gumroad.com"
DEFAULT_DB_PATH = "users.db"
DEFAULT_FREE_DAILY_LIMIT = 3
DEFAULT_RATE_LIMIT_MAX_COMMANDS = 10
DEFAULT_RATE_LIMIT_WINDOW_SECONDS = 60.0
DEFAULT_LICENSE_TTL_HOURS = 24.0
DEFAULT_HTTP_TIMEOUT_SECONDS = 10.0


def _env_str(name: str, default: str = "") -> str:
    return (os.getenv(name) or "").strip()


def _env_int(name: str, default: int, minimum: int | None = None) -> int:
    raw = _env_str(name)
    if not raw:
        return default
    try:
        value = int(raw)
    except ValueError:
        log.warning("Ignoring non-integer value for %s", name)
        return default
    if minimum is not None and value < minimum:
        log.warning("Ignoring out-of-range value for %s", name)
        return default
    return value


def _env_float(name: str, default: float, minimum: float | None = None) -> float:
    raw = _env_str(name)
    if not raw:
        return default
    try:
        value = float(raw)
    except ValueError:
        log.warning("Ignoring non-numeric value for %s", name)
        return default
    if not math.isfinite(value) or (minimum is not None and value < minimum):
        log.warning("Ignoring out-of-range value for %s", name)
        return default
    return value


def _env_optional_int(name: str) -> int | None:
    raw = _env_str(name)
    if not raw:
        return None
    try:
        return int(raw)
    except ValueError:
        log.warning("Ignoring non-integer value for %s", name)
        return None


def product_url_from_permalink(permalink: str) -> str:
    """Resolve the paid-plan checkout link.

    ``GUMROAD_PRODUCT_PERMALINK`` may be the full product URL returned by
    Gumroad (``https://name.gumroad.com/l/slug``) or just the permalink slug
    (``slug`` -> ``https://gumroad.com/l/slug``).
    """
    value = (permalink or "").strip()
    if not value:
        return ""
    if value.startswith(("http://", "https://")):
        return value
    return f"https://gumroad.com/l/{value.lstrip('/')}"


@dataclass(frozen=True)
class Settings:
    telegram_bot_token: str = ""
    telegram_webhook_secret: str = ""
    render_external_url: str = ""
    gumroad_product_id: str = ""
    gumroad_product_permalink: str = ""
    gumroad_webhook_secret: str = ""
    admin_chat_id: int | None = None
    db_path: str = DEFAULT_DB_PATH
    free_daily_limit: int = DEFAULT_FREE_DAILY_LIMIT
    rate_limit_max_commands: int = DEFAULT_RATE_LIMIT_MAX_COMMANDS
    rate_limit_window_seconds: float = DEFAULT_RATE_LIMIT_WINDOW_SECONDS
    license_ttl_hours: float = DEFAULT_LICENSE_TTL_HOURS
    http_timeout_seconds: float = DEFAULT_HTTP_TIMEOUT_SECONDS
    telegram_api_base: str = DEFAULT_TELEGRAM_API_BASE
    gumroad_api_base: str = DEFAULT_GUMROAD_API_BASE

    @classmethod
    def from_env(cls) -> "Settings":
        """Build settings from ``os.environ`` (loading ``.env`` if present)."""
        load_dotenv(override=False)
        return cls(
            telegram_bot_token=_env_str("TELEGRAM_BOT_TOKEN"),
            telegram_webhook_secret=_env_str("TELEGRAM_WEBHOOK_SECRET"),
            render_external_url=_env_str("RENDER_EXTERNAL_URL").rstrip("/"),
            gumroad_product_id=_env_str("GUMROAD_PRODUCT_ID"),
            gumroad_product_permalink=_env_str("GUMROAD_PRODUCT_PERMALINK"),
            gumroad_webhook_secret=_env_str("GUMROAD_WEBHOOK_SECRET"),
            admin_chat_id=_env_optional_int("ADMIN_CHAT_ID"),
            db_path=_env_str("DB_PATH") or DEFAULT_DB_PATH,
            free_daily_limit=_env_int("FREE_DAILY_LIMIT", DEFAULT_FREE_DAILY_LIMIT, minimum=0),
            rate_limit_max_commands=_env_int(
                "RATE_LIMIT_MAX_COMMANDS", DEFAULT_RATE_LIMIT_MAX_COMMANDS, minimum=1
            ),
            rate_limit_window_seconds=_env_float(
                "RATE_LIMIT_WINDOW_SECONDS", DEFAULT_RATE_LIMIT_WINDOW_SECONDS, minimum=0.001
            ),
            license_ttl_hours=_env_float(
                "LICENSE_TTL_HOURS", DEFAULT_LICENSE_TTL_HOURS, minimum=0.001
            ),
            http_timeout_seconds=_env_float(
                "HTTP_TIMEOUT_SECONDS", DEFAULT_HTTP_TIMEOUT_SECONDS, minimum=0.1
            ),
        )

    @property
    def gumroad_product_url(self) -> str:
        return product_url_from_permalink(self.gumroad_product_permalink)

    @property
    def webhook_path(self) -> str:
        return "/telegram/webhook"

    @property
    def webhook_url(self) -> str:
        base = self.render_external_url.rstrip("/")
        if not base:
            return ""
        return f"{base}{self.webhook_path}"
