"""Shared pytest fixtures, fakes and helpers.

No network access is ever used by the tests: Gumroad and Telegram are replaced
by in-memory fakes or httpx.MockTransport.
"""
from __future__ import annotations

import asyncio
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

import pytest

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from bot import RiskGuardBot  # noqa: E402
from config import Settings  # noqa: E402
from db import Database  # noqa: E402
from gumroad import LicenseResult  # noqa: E402

TEST_PRODUCT_ID = "prod-risk-guard-test"
TEST_PRODUCT_URL = "https://riskguard.gumroad.com/l/risk-guard"
CHAT_ID = 1001


def make_settings(tmp_path: Path, **overrides: Any) -> Settings:
    base: dict[str, Any] = dict(
        telegram_bot_token="",
        telegram_webhook_secret="test-telegram-secret",
        render_external_url="",
        gumroad_product_id=TEST_PRODUCT_ID,
        gumroad_product_permalink=TEST_PRODUCT_URL,
        gumroad_webhook_secret="",
        admin_chat_id=None,
        db_path=str(tmp_path / "users.db"),
        free_daily_limit=3,
        rate_limit_max_commands=10,
        rate_limit_window_seconds=60.0,
        license_ttl_hours=24.0,
        http_timeout_seconds=2.0,
    )
    base.update(overrides)
    return Settings(**base)


class FakeClock:
    """Controllable UTC clock + monotonic clock for rate limiting."""

    def __init__(self, start: datetime | None = None) -> None:
        self.now = start or datetime(2026, 12, 22, 10, 0, 0, tzinfo=timezone.utc)
        self.mono = 1000.0

    def now_fn(self) -> datetime:
        return self.now

    def mono_fn(self) -> float:
        return self.mono

    def advance(self, **kwargs: float) -> None:
        delta = timedelta(**kwargs)
        self.now = self.now + delta
        self.mono += delta.total_seconds()


class FakeTelegram:
    def __init__(self) -> None:
        self.messages: list[tuple[int, str]] = []
        self.calls: list[tuple[str, dict[str, Any]]] = []
        self.call_result: dict[str, Any] | None = {"ok": True, "result": True}

    async def send_message(self, chat_id: int, text: str) -> bool:
        self.messages.append((chat_id, text))
        return True

    async def call(self, method: str, payload: dict[str, Any]) -> dict[str, Any] | None:
        self.calls.append((method, payload))
        return self.call_result


class FakeGumroad:
    """In-memory stand-in for GumroadClient."""

    def __init__(self) -> None:
        self.results: dict[str, LicenseResult] = {}
        self.default = LicenseResult(
            valid=False,
            code="invalid_key",
            message="The license key is invalid or does not match this product.",
        )
        self.calls: list[str] = []

    def set_result(self, license_key: str, result: LicenseResult) -> None:
        self.results[license_key] = result

    def set_valid(
        self,
        license_key: str,
        email: str = "trader@example.com",
        *,
        recurrence: str | None = None,
        is_subscription: bool = False,
    ) -> None:
        self.set_result(
            license_key,
            LicenseResult(
                valid=True,
                code="ok",
                message="License verified.",
                email=email,
                recurrence=recurrence,
                is_subscription=is_subscription or bool(recurrence),
            ),
        )

    def set_subscription(
        self,
        license_key: str,
        email: str = "trader@example.com",
        recurrence: str = "monthly",
    ) -> None:
        self.set_valid(license_key, email, recurrence=recurrence, is_subscription=True)

    async def verify_license(self, license_key: str) -> LicenseResult:
        self.calls.append(license_key)
        return self.results.get(license_key, self.default)


class BotHarness:
    """Wires a RiskGuardBot to fakes, a temp SQLite DB and a fake clock."""

    def __init__(
        self,
        tmp_path: Path,
        *,
        settings: Settings | None = None,
        gumroad: FakeGumroad | None = None,
        clock: FakeClock | None = None,
    ) -> None:
        self.settings = settings or make_settings(tmp_path)
        self.db = Database(self.settings.db_path)
        self.telegram = FakeTelegram()
        self.gumroad = gumroad or FakeGumroad()
        self.clock = clock or FakeClock()
        self.bot = RiskGuardBot(
            self.settings,
            self.db,
            gumroad=self.gumroad,  # type: ignore[arg-type]
            telegram=self.telegram,
            now_fn=self.clock.now_fn,
            monotonic_fn=self.clock.mono_fn,
        )

    def send(self, text: str, chat_id: int = CHAT_ID) -> str:
        before = len(self.telegram.messages)
        asyncio.run(self.bot.handle_text(chat_id, text))
        assert len(self.telegram.messages) == before + 1, "expected exactly one reply"
        sent_chat, sent_text = self.telegram.messages[-1]
        assert sent_chat == chat_id
        return sent_text

    def send_update(
        self,
        text: str,
        chat_id: int = CHAT_ID,
        *,
        chat_type: str = "private",
        is_bot: bool = False,
        update_id: int = 1,
    ) -> str:
        update = {
            "update_id": update_id,
            "message": {
                "message_id": update_id,
                "date": 0,
                "chat": {"id": chat_id, "type": chat_type},
                "from": {"id": chat_id, "is_bot": is_bot, "first_name": "Tester"},
                "text": text,
            },
        }
        before = len(self.telegram.messages)
        asyncio.run(self.bot.handle_update(update))
        if len(self.telegram.messages) == before:
            return ""
        return self.telegram.messages[-1][1]

    def setup_default(self, chat_id: int = CHAT_ID) -> str:
        return self.send("/setup 10000 1 500 1000 forex", chat_id)

    def close(self) -> None:
        self.db.close()


def make_harness(
    tmp_path: Path,
    *,
    gumroad: FakeGumroad | None = None,
    clock: FakeClock | None = None,
    **settings_overrides: Any,
) -> BotHarness:
    """Build a BotHarness with optional Settings overrides."""
    settings = make_settings(tmp_path, **settings_overrides)
    return BotHarness(tmp_path, settings=settings, gumroad=gumroad, clock=clock)


@pytest.fixture()
def env(tmp_path: Path) -> BotHarness:
    harness = BotHarness(tmp_path)
    yield harness
    harness.close()
