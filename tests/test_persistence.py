"""Persistence tests: state across app restarts, crashes and a wiped disk.

These tests simulate what happens on a hosting platform such as Render:

* a normal restart (lifespan shutdown closes SQLite, a brand-new app + bot +
  database instance opens the same file);
* a crash (the old connection is never closed);
* the free-tier ephemeral-disk wipe (the database file disappears).

Without a real network, all Telegram/Gumroad calls still go through the fakes.
"""
from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient

from app import create_app
from conftest import CHAT_ID, BotHarness, make_settings

TG_SECRET = "tg-secret-token"
HEADERS = {"X-Telegram-Bot-Api-Secret-Token": TG_SECRET}
DAY = "2026-12-22"  # default FakeClock date in WAT (UTC+1)


def make_update(text: str, chat_id: int = CHAT_ID, update_id: int = 1) -> dict[str, Any]:
    return {
        "update_id": update_id,
        "message": {
            "message_id": update_id,
            "date": 0,
            "chat": {"id": chat_id, "type": "private"},
            "from": {"id": chat_id, "is_bot": False, "first_name": "Tester"},
            "text": text,
        },
    }


def make_restartable_harness(tmp_path: Path) -> BotHarness:
    settings = make_settings(
        tmp_path, telegram_webhook_secret=TG_SECRET, rate_limit_max_commands=100
    )
    return BotHarness(tmp_path, settings=settings)


def post(client: TestClient, text: str, update_id: int) -> None:
    response = client.post(
        "/telegram/webhook", json=make_update(text, update_id=update_id), headers=HEADERS
    )
    assert response.status_code == 200
    assert response.json() == {"ok": True}


class TestAppRestart:
    def test_free_account_pnl_and_daily_count_survive_app_restart(self, tmp_path):
        # --- first "process": set up, size twice, log a loss, then shut down ---
        first = make_restartable_harness(tmp_path)
        with TestClient(create_app(bot=first.bot)) as client:
            for i, command in enumerate(
                [
                    "/setup 10000 1 500 1000 forex",
                    "/size 1.0850 1.0835",
                    "/size 1.0850 1.0835",
                    "/pnl -150",
                ]
            ):
                post(client, command, update_id=i)
        # Lifespan exit closed SQLite; a fresh app + bot + Database now opens the same file.
        assert first.db._conn is None
        first.close()

        second = make_restartable_harness(tmp_path)
        assert second.db.get_usage(CHAT_ID, DAY) == 2
        user = second.db.get_user(CHAT_ID)
        assert user is not None
        assert user.balance == pytest.approx(10000.0)
        assert user.daily_pnl == pytest.approx(-150.0)
        assert user.current_equity == pytest.approx(9850.0)

        with TestClient(create_app(bot=second.bot)) as client:
            # Third free calculation of the day still works and reports the persisted count.
            post(client, "/size 1.0850 1.0835", update_id=10)
            assert "TRADE ALLOWED" in second.telegram.messages[-1][1]
            assert "Position size: 0.66 lots" in second.telegram.messages[-1][1]
            assert "Free plan: 0 of 3 /size calculations left today" in second.telegram.messages[-1][1]

            # Status carries the old account state, not a fresh account.
            post(client, "/status", update_id=11)
            status = second.telegram.messages[-1][1]
            assert "Balance: $10,000.00" in status
            assert "Daily P/L: -$150.00" in status
            assert "Remaining daily buffer: $350.00" in status
            assert "Equity: $9,850.00 | Peak equity: $10,000.00" in status
            assert "Plan: FREE — 0 of 3 /size calculations left today" in status

            # Quota exhaustion also persisted: a 4th call is still gated.
            post(client, "/size 1.0850 1.0835", update_id=12)
            assert "You've used all 3 free /size calculations for today" in second.telegram.messages[-1][1]
        assert second.db.get_usage(CHAT_ID, DAY) == 3
        second.close()

    def test_paid_license_survives_restart_without_calling_gumroad_again(self, tmp_path):
        first = make_restartable_harness(tmp_path)
        first.gumroad.set_valid("VALID-TEST-KEY", "paid@example.com")
        with TestClient(create_app(bot=first.bot)) as client:
            for i, command in enumerate(
                [
                    "/setup 10000 1 500 1000 forex",
                    "/size 1.0850 1.0835",
                    "/size 1.0850 1.0835",
                    "/size 1.0850 1.0835",
                    "/size 1.0850 1.0835",  # 4th free call -> upgrade prompt
                    "/unlock VALID-TEST-KEY",
                ]
            ):
                post(client, command, update_id=i)
            assert "You've used all 3 free" in first.telegram.messages[-2][1]
            assert "Paid plan unlocked" in first.telegram.messages[-1][1]
        first.close()

        second = make_restartable_harness(tmp_path)
        licence = second.db.get_license(CHAT_ID)
        assert licence is not None
        assert licence.is_active
        assert licence.license_key == "VALID-TEST-KEY"
        assert licence.verified_at == "2026-12-22T10:00:00+00:00"
        assert second.gumroad.calls == []

        with TestClient(create_app(bot=second.bot)) as client:
            post(client, "/size 1.0850 1.0835", update_id=20)
            reply = second.telegram.messages[-1][1]
            assert "TRADE ALLOWED" in reply
            assert "Position size: 0.66 lots" in reply
            assert "Paid plan: unlimited /size calculations." in reply
            assert "Free plan" not in reply
            assert "Used all 3 free" not in reply

            post(client, "/status", update_id=21)
            status = second.telegram.messages[-1][1]
            assert "Plan: PAID" in status
            assert "last verified 2026-12-22 10:00 UTC" in status

        # The stored license was still fresh (<24h), so no Gumroad API call was needed,
        # and the paid calculation did not touch the persisted free-tier counter.
        assert second.gumroad.calls == []
        assert second.db.get_usage(CHAT_ID, DAY) == 3
        second.close()

    def test_license_still_reverified_after_ttl_when_restarted_next_day(self, tmp_path):
        first = make_restartable_harness(tmp_path)
        first.gumroad.set_valid("VALID-TEST-KEY", "paid@example.com")
        first.setup_default()
        first.send("/unlock VALID-TEST-KEY")
        first.close()

        second = make_restartable_harness(tmp_path)
        second.gumroad.set_valid("VALID-TEST-KEY", "paid@example.com")
        second.clock.advance(hours=25)
        reply = second.send("/size 1.0850 1.0835")
        assert "Paid plan: unlimited /size calculations." in reply
        assert second.gumroad.calls == ["VALID-TEST-KEY"]  # stale after restart -> re-verified
        assert second.db.get_license(CHAT_ID).verified_at == "2026-12-23T11:00:00+00:00"
        second.close()


class TestCrashAndWipe:
    def test_old_database_without_billing_column_is_migrated(self, tmp_path):
        import sqlite3

        db_path = tmp_path / "users.db"
        conn = sqlite3.connect(db_path)
        conn.executescript(
            """
            CREATE TABLE licenses (
                chat_id     INTEGER PRIMARY KEY,
                license_key TEXT NOT NULL,
                email       TEXT,
                status      TEXT NOT NULL DEFAULT 'active',
                verified_at TEXT,
                last_event  TEXT,
                updated_at  TEXT NOT NULL
            );
            INSERT INTO licenses (chat_id, license_key, email, status, verified_at, last_event, updated_at)
            VALUES (1001, 'OLD-KEY', 'old@example.com', 'active',
                    '2026-12-22T10:00:00+00:00', 'unlock', '2026-12-22T10:00:00+00:00');
            """
        )
        conn.commit()
        conn.close()

        env = make_restartable_harness(tmp_path)
        assert env.db.get_license(CHAT_ID).billing is None
        env.db.upsert_license(
            CHAT_ID,
            "OLD-KEY",
            "old@example.com",
            "active",
            "2026-12-22T10:00:00+00:00",
            "reverify",
            "2026-12-22T11:00:00+00:00",
            billing="monthly",
        )
        assert env.db.get_license(CHAT_ID).billing == "monthly"
        env.close()

    def test_committed_state_survives_an_unclean_shutdown(self, tmp_path):
        # Simulate a crash: the first Database connection is never closed.
        first = make_restartable_harness(tmp_path)
        first.gumroad.set_valid("VALID-TEST-KEY", "paid@example.com")
        first.setup_default()
        assert "TRADE ALLOWED" in first.send("/size 1.0850 1.0835")
        assert "Paid plan unlocked" in first.send("/unlock VALID-TEST-KEY")

        # A new process opening the same SQLite file sees every committed change.
        second = make_restartable_harness(tmp_path)
        try:
            assert second.db.get_usage(CHAT_ID, DAY) == 1
            user = second.db.get_user(CHAT_ID)
            assert user is not None and user.balance == pytest.approx(10000.0)
            licence = second.db.get_license(CHAT_ID)
            assert licence is not None and licence.is_active
            reply = second.send("/size 1.0850 1.0835")
            assert "Paid plan: unlimited /size calculations." in reply
            assert second.gumroad.calls == []
        finally:
            second.close()
            first.close()

    def test_wiped_database_loses_state_and_paid_user_can_reunlock(self, tmp_path):
        first = make_restartable_harness(tmp_path)
        first.gumroad.set_valid("VALID-TEST-KEY", "paid@example.com")
        first.setup_default()
        first.send("/unlock VALID-TEST-KEY")
        assert "Paid plan: unlimited /size calculations." in first.send("/size 1.0850 1.0835")
        first.close()

        # Render free-tier wipe: the SQLite file (and its WAL sidecars) disappears.
        for suffix in ("", "-wal", "-shm"):
            Path(first.settings.db_path + suffix).unlink(missing_ok=True)

        second = make_restartable_harness(tmp_path)
        assert second.db.get_user(CHAT_ID) is None
        assert second.db.get_license(CHAT_ID) is None

        status = second.send("/status")
        assert "No account setup yet" in status
        assert "Plan: FREE — 3 of 3 /size calculations left today" in status
        assert "Run /setup first" in second.send("/size 1.0850 1.0835")

        # Recovery is just /setup + /unlock with the key from the Gumroad receipt.
        second.gumroad.set_valid("VALID-TEST-KEY", "paid@example.com")
        assert "Setup saved" in second.setup_default()
        assert "Paid plan unlocked" in second.send("/unlock VALID-TEST-KEY")
        assert "Paid plan: unlimited /size calculations." in second.send("/size 1.0850 1.0835")
        assert "Plan: PAID" in second.send("/status")
        second.close()
