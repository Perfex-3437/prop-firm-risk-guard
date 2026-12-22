"""FastAPI tests: health, Telegram webhook auth, Gumroad webhook, startup setWebhook."""
from __future__ import annotations

import asyncio
import hashlib
import hmac
import json
import logging
import time
from typing import Any
from urllib.parse import parse_qs

import httpx
import pytest
from fastapi.testclient import TestClient

from app import _set_telegram_webhook, create_app
from bot import RiskGuardBot, TelegramClient
from conftest import (
    CHAT_ID,
    TEST_PRODUCT_ID,
    TEST_PRODUCT_URL,
    BotHarness,
    FakeClock,
    FakeTelegram,
    make_settings,
)
from db import Database
from gumroad import GumroadClient

TG_SECRET = "tg-secret-token"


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


def make_harness_and_app(tmp_path, **overrides):
    settings = make_settings(tmp_path, **overrides)
    harness = BotHarness(tmp_path, settings=settings)
    application = create_app(bot=harness.bot)
    return harness, application


def sign_gumroad(body: bytes, secret: str, timestamp: int | None = None) -> str:
    t = int(time.time()) if timestamp is None else timestamp
    digest = hmac.new(secret.encode(), f"{t}.".encode() + body, hashlib.sha256).hexdigest()
    return f"t={t},v1={digest}"


def unlock_user(harness: BotHarness, key: str = "VALID-TEST-KEY") -> None:
    harness.gumroad.set_valid(key, "paid@example.com")
    harness.send("/setup 10000 1 500 1000 forex")
    reply = harness.send(f"/unlock {key}")
    assert "Paid plan unlocked" in reply


# ---------------------------------------------------------------------------
# Health and basic routing
# ---------------------------------------------------------------------------


class TestHealth:
    def test_health_returns_ok(self, tmp_path):
        harness, application = make_harness_and_app(tmp_path)
        with TestClient(application) as client:
            response = client.get("/health")
            assert response.status_code == 200
            assert response.json() == {"ok": True}

            root = client.get("/")
            assert root.status_code == 200
            assert root.json()["ok"] is True
        harness.close()

    def test_health_does_not_require_secrets_or_database(self, tmp_path):
        # Default (empty) settings: no token, no URL, no secrets. App still boots.
        settings = make_settings(tmp_path, telegram_webhook_secret="", gumroad_product_id="")
        application = create_app(settings)
        with TestClient(application) as client:
            assert client.get("/health").json() == {"ok": True}
        # DB connection was opened lazily/closed cleanly.
        assert application.state.db._conn is None

    def test_unknown_route_is_404(self, tmp_path):
        _, application = make_harness_and_app(tmp_path)
        with TestClient(application) as client:
            assert client.get("/nope").status_code == 404
            assert client.get("/telegram/webhook").status_code == 405


# ---------------------------------------------------------------------------
# Telegram webhook
# ---------------------------------------------------------------------------


class TestTelegramWebhook:
    def test_requires_secret_header(self, tmp_path):
        harness, application = make_harness_and_app(tmp_path, telegram_webhook_secret=TG_SECRET)
        with TestClient(application) as client:
            body = make_update("/start")
            assert client.post("/telegram/webhook", json=body).status_code == 401
            assert client.post(
                "/telegram/webhook", json=body, headers={"X-Telegram-Bot-Api-Secret-Token": "wrong"}
            ).status_code == 401
            assert harness.telegram.messages == []

            ok = client.post(
                "/telegram/webhook", json=body, headers={"X-Telegram-Bot-Api-Secret-Token": TG_SECRET}
            )
            assert ok.status_code == 200
            assert ok.json() == {"ok": True}
            assert len(harness.telegram.messages) == 1
            assert "Prop-Firm Risk Guard" in harness.telegram.messages[0][1]
            assert harness.telegram.messages[0][0] == CHAT_ID
        harness.close()

    def test_path_secret_variant(self, tmp_path):
        harness, application = make_harness_and_app(tmp_path, telegram_webhook_secret=TG_SECRET)
        body = make_update("/help")
        with TestClient(application) as client:
            assert client.post("/telegram/webhook/wrong", json=body).status_code == 401
            assert harness.telegram.messages == []

            response = client.post(f"/telegram/webhook/{TG_SECRET}", json=body)
            assert response.status_code == 200
            assert response.json() == {"ok": True}
            assert len(harness.telegram.messages) == 1
            assert "/setup" in harness.telegram.messages[0][1]

            # A wrong path secret is rejected even if the header is right.
            bad_path = client.post(
                "/telegram/webhook/nope",
                json=make_update("/help", update_id=2),
                headers={"X-Telegram-Bot-Api-Secret-Token": TG_SECRET},
            )
            assert bad_path.status_code == 401
            assert len(harness.telegram.messages) == 1
        harness.close()

    def test_unconfigured_secret_rejects_everyone(self, tmp_path):
        harness, application = make_harness_and_app(tmp_path, telegram_webhook_secret="")
        with TestClient(application) as client:
            response = client.post(
                "/telegram/webhook", json=make_update("/start"), headers={"X-Telegram-Bot-Api-Secret-Token": ""}
            )
            assert response.status_code == 401
            assert harness.telegram.messages == []
        harness.close()

    def test_full_conversation_through_webhook(self, tmp_path):
        harness, application = make_harness_and_app(
            tmp_path, telegram_webhook_secret=TG_SECRET, rate_limit_max_commands=100
        )
        headers = {"X-Telegram-Bot-Api-Secret-Token": TG_SECRET}
        with TestClient(application) as client:
            for i, command in enumerate(
                [
                    "/setup 10000 1 500 1000 forex",
                    "/size 1.0850 1.0835",
                    "/pnl -400",
                    "/pnl -100",
                    "/status",
                ]
            ):
                response = client.post("/telegram/webhook", json=make_update(command, update_id=i), headers=headers)
                assert response.status_code == 200
                assert response.json() == {"ok": True}

            replies = [text for _, text in harness.telegram.messages]
            assert len(replies) == 5
            assert "Position size: 0.66 lots" in replies[1]
            assert "WARNING ALERT" in replies[2]
            assert "STOP ALERT" in replies[3]
            assert "STOP: Daily loss limit breached — stop trading today." in replies[3]
            assert "Plan: FREE — 2 of 3 /size calculations left today" in replies[4]
            assert "Daily P/L: -$500.00" in replies[4]
            assert "Remaining daily buffer: $0.00" in replies[4]
        harness.close()

    def test_malformed_or_irrelevant_updates_are_acknowledged_and_ignored(self, tmp_path):
        harness, application = make_harness_and_app(tmp_path, telegram_webhook_secret=TG_SECRET)
        headers = {"X-Telegram-Bot-Api-Secret-Token": TG_SECRET}
        with TestClient(application) as client:
            bad_json = client.post("/telegram/webhook", content=b"{not json", headers=headers)
            assert bad_json.status_code == 200
            assert bad_json.json() == {"ok": True, "ignored": True}

            list_body = client.post("/telegram/webhook", json=[1, 2, 3], headers=headers)
            assert list_body.status_code == 200
            assert list_body.json() == {"ok": True}

            no_message = client.post("/telegram/webhook", json={"update_id": 5}, headers=headers)
            assert no_message.status_code == 200

            edited = {
                "update_id": 6,
                "edited_message": make_update("/help")["message"],
            }
            assert client.post("/telegram/webhook", json=edited, headers=headers).status_code == 200

            callback = {"update_id": 7, "callback_query": {"id": "abc"}}
            assert client.post("/telegram/webhook", json=callback, headers=headers).status_code == 200

            # An update for a bot account is ignored.
            bot_message = make_update("/start", chat_id=42)
            bot_message["message"]["from"]["is_bot"] = True
            assert client.post("/telegram/webhook", json=bot_message, headers=headers).status_code == 200

            assert harness.telegram.messages == []
        harness.close()


# ---------------------------------------------------------------------------
# Gumroad webhook
# ---------------------------------------------------------------------------


class TestGumroadWebhook:
    def test_unsigned_webhook_rejected_when_secret_configured(self, tmp_path):
        harness, application = make_harness_and_app(tmp_path, gumroad_webhook_secret="whsec_test")
        unlock_user(harness)
        with TestClient(application) as client:
            unsigned = client.post(
                "/webhooks/gumroad",
                data={"resource_name": "refund", "license_key": "VALID-TEST-KEY"},
            )
            assert unsigned.status_code == 401

            bad_sig = client.post(
                "/webhooks/gumroad",
                data={"resource_name": "refund", "license_key": "VALID-TEST-KEY"},
                headers={"X-Gumroad-Signature": "t=1,v1=deadbeef"},
            )
            assert bad_sig.status_code == 401

            stale_body = b"resource_name=refund&license_key=VALID-TEST-KEY"
            stale = client.post(
                "/webhooks/gumroad",
                content=stale_body,
                headers={
                    "Content-Type": "application/x-www-form-urlencoded",
                    "X-Gumroad-Signature": sign_gumroad(stale_body, "whsec_test", int(time.time()) - 600),
                },
            )
            assert stale.status_code == 401
            assert harness.db.get_license(CHAT_ID).status == "active"
        harness.close()

    def test_signed_form_refund_ping_revokes_license(self, tmp_path):
        harness, application = make_harness_and_app(tmp_path, gumroad_webhook_secret="whsec_test")
        unlock_user(harness)
        raw = f"resource_name=refund&license_key=VALID-TEST-KEY&email=paid%40example.com&product_id={TEST_PRODUCT_ID}&refunded=true".encode()
        headers = {
            "Content-Type": "application/x-www-form-urlencoded",
            "X-Gumroad-Signature": sign_gumroad(raw, "whsec_test"),
        }
        with TestClient(application) as client:
            response = client.post("/webhooks/gumroad", content=raw, headers=headers)
            assert response.status_code == 200
            assert response.json() == {"ok": True, "event": "refund", "matched": 1}
        assert harness.db.get_license(CHAT_ID).status == "refunded"
        harness.close()

    def test_resource_subscription_token_auth_and_cancellation_semantics(self, tmp_path):
        secret = "whsec_token"
        harness, application = make_harness_and_app(tmp_path, gumroad_webhook_secret=secret)
        harness.gumroad.set_subscription("VALID-TEST-KEY", "paid@example.com", "monthly")
        harness.send("/setup 10000 1 500 1000 forex")
        assert "Paid plan unlocked" in harness.send("/unlock VALID-TEST-KEY")
        assert harness.db.get_license(CHAT_ID).billing == "monthly"
        with TestClient(application) as client:
            # API resource-subscription callbacks are unsigned; the shared-secret
            # token in post_url authenticates them.
            cancelled = client.post(
                f"/webhooks/gumroad?token={secret}",
                data={
                    "resource_name": "cancellation",
                    "license_key": "VALID-TEST-KEY",
                    "user_email": "paid@example.com",
                    "product_id": TEST_PRODUCT_ID,
                    "subscription_id": "sub_123",
                    "recurrence": "monthly",
                    "cancelled": "true",
                    "cancelled_at": "2027-01-22T00:00:00Z",
                },
            )
            assert cancelled.status_code == 200
            assert cancelled.json() == {"ok": True, "event": "cancellation", "matched": 1}
            licence = harness.db.get_license(CHAT_ID)
            assert licence.status == "active"  # access continues until the paid period ends
            assert licence.verified_at == "2026-12-22T10:00:00+00:00"

            for url in (
                "/webhooks/gumroad?token=wrong",
                "/webhooks/gumroad",
            ):
                rejected = client.post(
                    url,
                    data={"resource_name": "cancellation", "license_key": "VALID-TEST-KEY"},
                )
                assert rejected.status_code == 401
            assert harness.db.get_license(CHAT_ID).status == "active"

            ended = client.post(
                f"/webhooks/gumroad?token={secret}",
                data={
                    "resource_name": "subscription_ended",
                    "license_key": "VALID-TEST-KEY",
                    "user_email": "paid@example.com",
                    "product_id": TEST_PRODUCT_ID,
                    "subscription_id": "sub_123",
                    "recurrence": "monthly",
                    "ended_at": "2027-01-22T00:00:00Z",
                    "ended_reason": "cancelled",
                },
            )
            assert ended.status_code == 200
            assert ended.json() == {"ok": True, "event": "subscription_ended", "matched": 1}
            assert harness.db.get_license(CHAT_ID).status == "cancelled"
            assert harness.db.get_license(CHAT_ID).billing == "monthly"
        harness.close()

    def test_rejected_webhook_logs_safe_diagnostic_reason(self, tmp_path, caplog):
        secret = "whsec_supersecret"
        harness, application = make_harness_and_app(tmp_path, gumroad_webhook_secret=secret)
        with caplog.at_level(logging.WARNING, logger="riskguard.app"):
            with TestClient(application) as client:
                missing = client.post("/webhooks/gumroad", data={"resource_name": "sale"})
                wrong = client.post(
                    "/webhooks/gumroad",
                    data={"resource_name": "sale"},
                    headers={"X-Gumroad-Signature": f"t={int(time.time())},v1=deadbeef"},
                )
                bad_token = client.post(
                    "/webhooks/gumroad?token=wrongtoken", data={"resource_name": "sale"}
                )
        assert missing.status_code == wrong.status_code == bad_token.status_code == 401
        messages = [record.getMessage() for record in caplog.records]
        assert any("signature=missing_header" in m for m in messages)
        assert any("signature=signature_mismatch" in m for m in messages)
        assert any("query_token_mismatch" in m and "signature=missing_header" in m for m in messages)
        for message in messages:
            assert secret not in message
            assert "wrongtoken" not in message
            assert "deadbeef" not in message
        harness.close()

    def test_unsigned_webhook_accepted_with_warning_when_no_secret(self, tmp_path, caplog):
        harness, application = make_harness_and_app(tmp_path, gumroad_webhook_secret="")
        unlock_user(harness)
        body = {"resource_name": "refund", "license_key": "VALID-TEST-KEY"}
        with caplog.at_level(logging.WARNING, logger="riskguard.app"):
            with TestClient(application) as client:
                response = client.post("/webhooks/gumroad", json=body)
        assert response.status_code == 200
        assert response.json() == {"ok": True, "event": "refund", "matched": 1}
        assert any("GUMROAD_WEBHOOK_SECRET is not set" in record.getMessage() for record in caplog.records)
        assert harness.db.get_license(CHAT_ID).status == "refunded"
        harness.close()

    def test_signed_json_subscription_lifecycle(self, tmp_path):
        secret = "whsec_json"
        harness, application = make_harness_and_app(tmp_path, gumroad_webhook_secret=secret)
        unlock_user(harness)

        def post_json(payload: dict[str, Any]):
            raw = json.dumps(payload).encode()
            return client.post(
                "/webhooks/gumroad",
                content=raw,
                headers={
                    "Content-Type": "application/json",
                    "X-Gumroad-Signature": sign_gumroad(raw, secret),
                },
            )

        with TestClient(application) as client:
            ended = post_json(
                {
                    "resource_name": "subscription_ended",
                    "license_key": "VALID-TEST-KEY",
                    "user_email": "paid@example.com",
                    "product_id": TEST_PRODUCT_ID,
                    "ended_at": "2026-12-22T09:59:00Z",
                }
            )
            assert ended.status_code == 200
            assert ended.json() == {"ok": True, "event": "subscription_ended", "matched": 1}
            assert harness.db.get_license(CHAT_ID).status == "cancelled"

            harness.clock.advance(minutes=5)
            updated = post_json(
                {
                    "resource_name": "subscription_updated",
                    "license_key": "VALID-TEST-KEY",
                    "user_email": "paid@example.com",
                    "product_id": TEST_PRODUCT_ID,
                    "cancelled": False,
                }
            )
            assert updated.status_code == 200
            assert updated.json() == {"ok": True, "event": "subscription_updated", "matched": 1}
            licence = harness.db.get_license(CHAT_ID)
            assert licence.status == "active"
            assert licence.verified_at == "2026-12-22T10:05:00+00:00"  # trusted ping refreshes

            unknown = post_json({"resource_name": "payout", "license_key": "VALID-TEST-KEY"})
            assert unknown.status_code == 200
            assert unknown.json() == {"ok": True, "event": "unknown", "matched": 0, "ignored": "unknown_event"}

            other_product = post_json(
                {
                    "resource_name": "refund",
                    "license_key": "VALID-TEST-KEY",
                    "product_id": "some-other-product",
                }
            )
            assert other_product.status_code == 200
            assert other_product.json()["matched"] == 0
            assert other_product.json()["ignored"] == "product_mismatch"
            assert harness.db.get_license(CHAT_ID).status == "active"  # untouched

            unparseable_raw = b"just-some-garbage"
            unparseable = client.post(
                "/webhooks/gumroad",
                content=unparseable_raw,
                headers={
                    "Content-Type": "text/plain",
                    "X-Gumroad-Signature": sign_gumroad(unparseable_raw, secret),
                },
            )
            assert unparseable.status_code == 200
            assert unparseable.json()["ignored"] is True
        harness.close()

    def test_legacy_sale_ping_reactivates_and_next_use_reverifies(self, tmp_path):
        harness, application = make_harness_and_app(
            tmp_path, gumroad_webhook_secret="whsec_test", rate_limit_max_commands=100
        )
        unlock_user(harness)
        with TestClient(application) as client:
            raw = b"license_key=VALID-TEST-KEY&email=paid%40example.com&refunded=true&product_id=" + TEST_PRODUCT_ID.encode()
            response = client.post(
                "/webhooks/gumroad",
                content=raw,
                headers={
                    "Content-Type": "application/x-www-form-urlencoded",
                    "X-Gumroad-Signature": sign_gumroad(raw, "whsec_test"),
                },
            )
            assert response.json() == {"ok": True, "event": "refund", "matched": 1}
        assert harness.db.get_license(CHAT_ID).status == "refunded"

        # Legacy sale ping (no resource_name) signed -> trusted activation.
        harness.clock.advance(hours=1)
        raw = b"license_key=VALID-TEST-KEY&email=paid%40example.com&refunded=false&product_id=" + TEST_PRODUCT_ID.encode()
        with TestClient(application) as client:
            response = client.post(
                "/webhooks/gumroad",
                content=raw,
                headers={
                    "Content-Type": "application/x-www-form-urlencoded",
                    "X-Gumroad-Signature": sign_gumroad(raw, "whsec_test"),
                },
            )
            assert response.json() == {"ok": True, "event": "sale", "matched": 1}
        licence = harness.db.get_license(CHAT_ID)
        assert licence.status == "active"
        assert licence.verified_at == "2026-12-22T11:00:00+00:00"
        harness.close()


# ---------------------------------------------------------------------------
# Startup setWebhook
# ---------------------------------------------------------------------------


class TestSetWebhook:
    def _settings(self, tmp_path, **overrides):
        base = dict(
            telegram_bot_token="123456:FAKE-TOKEN",
            telegram_webhook_secret="hook-secret",
            render_external_url="https://riskguard.onrender.com/",
        )
        base.update(overrides)
        return make_settings(tmp_path, **base)

    def test_set_telegram_webhook_payload(self, tmp_path):
        settings = self._settings(tmp_path)
        telegram = FakeTelegram()
        asyncio.run(_set_telegram_webhook(settings, telegram))
        assert telegram.calls == [
            (
                "setWebhook",
                {
                    "url": "https://riskguard.onrender.com/telegram/webhook",
                    "secret_token": "hook-secret",
                    "allowed_updates": ["message"],
                    "drop_pending_updates": False,
                },
            )
        ]

    def test_set_telegram_webhook_skipped_without_token_or_url(self, tmp_path, caplog):
        for overrides in ({"telegram_bot_token": ""}, {"render_external_url": ""}):
            telegram = FakeTelegram()
            with caplog.at_level(logging.INFO, logger="riskguard.app"):
                asyncio.run(_set_telegram_webhook(self._settings(tmp_path, **overrides), telegram))
            assert telegram.calls == []
        assert any("setWebhook skipped" in record.getMessage() for record in caplog.records)

    def test_set_telegram_webhook_without_secret_warns_and_omits_token(self, tmp_path, caplog):
        telegram = FakeTelegram()
        with caplog.at_level(logging.WARNING, logger="riskguard.app"):
            asyncio.run(_set_telegram_webhook(self._settings(tmp_path, telegram_webhook_secret=""), telegram))
        assert telegram.calls[0][0] == "setWebhook"
        assert "secret_token" not in telegram.calls[0][1]
        assert any("TELEGRAM_WEBHOOK_SECRET is not set" in record.getMessage() for record in caplog.records)

    def test_set_telegram_webhook_failure_is_logged_not_raised(self, tmp_path, caplog):
        telegram = FakeTelegram()
        telegram.call_result = {"ok": False, "description": "Bad Request: invalid URL"}
        with caplog.at_level(logging.ERROR, logger="riskguard.app"):
            asyncio.run(_set_telegram_webhook(self._settings(tmp_path), telegram))
        assert any("setWebhook failed" in record.getMessage() for record in caplog.records)

        telegram.call_result = None
        asyncio.run(_set_telegram_webhook(self._settings(tmp_path), telegram))  # no exception

    def test_lifespan_registers_webhook_on_startup(self, tmp_path):
        settings = self._settings(tmp_path)
        harness = BotHarness(tmp_path, settings=settings)
        application = create_app(bot=harness.bot)
        with TestClient(application) as client:
            for _ in range(100):
                if harness.telegram.calls:
                    break
                time.sleep(0.01)
            assert client.get("/health").status_code == 200
        assert harness.telegram.calls == [
            (
                "setWebhook",
                {
                    "url": "https://riskguard.onrender.com/telegram/webhook",
                    "secret_token": "hook-secret",
                    "allowed_updates": ["message"],
                    "drop_pending_updates": False,
                },
            )
        ]
        assert harness.db._conn is None  # closed on shutdown


# ---------------------------------------------------------------------------
# End-to-end with real httpx clients over MockTransport (no network)
# ---------------------------------------------------------------------------


class TestEndToEndWithMockTransport:
    def test_real_clients_talk_to_telegram_and_gumroad_correctly(self, tmp_path):
        settings = make_settings(
            tmp_path,
            telegram_bot_token="123456:TEST-TOKEN",
            telegram_webhook_secret=TG_SECRET,
            render_external_url="https://riskguard.onrender.com",
            gumroad_webhook_secret="whsec_test",
            rate_limit_max_commands=100,
        )
        calls: list[dict[str, Any]] = []
        sent_messages: list[dict[str, Any]] = []

        def handler(request: httpx.Request) -> httpx.Response:
            host = request.url.host
            path = request.url.path
            if host == "api.gumroad.com":
                assert request.method == "POST"
                assert path == "/v2/licenses/verify"
                form = parse_qs(request.content.decode())
                calls.append({"kind": "gumroad", "form": form})
                if form.get("license_key") == ["VALID-TEST-KEY"]:
                    return httpx.Response(
                        200,
                        json={
                            "success": True,
                            "uses": 1,
                            "purchase": {
                                "product_id": TEST_PRODUCT_ID,
                                "email": "paid@example.com",
                                "refunded": False,
                                "subscription_cancelled_at": None,
                                "subscription_ended_at": None,
                            },
                        },
                    )
                return httpx.Response(404, json={"success": False, "message": "That license does not exist"})

            if host == "api.telegram.org":
                assert path.startswith("/bot123456:TEST-TOKEN/")
                method = path.rsplit("/", 1)[-1]
                payload = json.loads(request.content.decode())
                if method == "sendMessage":
                    sent_messages.append(payload)
                calls.append({"kind": "telegram", "method": method, "payload": payload})
                return httpx.Response(200, json={"ok": True, "result": True})

            raise AssertionError(f"unexpected outbound request to {request.url}")

        transport = httpx.MockTransport(handler)
        db = Database(settings.db_path)
        clock = FakeClock()
        bot = RiskGuardBot(
            settings,
            db,
            gumroad=GumroadClient(settings.gumroad_product_id, transport=transport),
            telegram=TelegramClient(settings.telegram_bot_token, transport=transport),
            now_fn=clock.now_fn,
            monotonic_fn=clock.mono_fn,
        )
        application = create_app(bot=bot)
        headers = {"X-Telegram-Bot-Api-Secret-Token": TG_SECRET}

        with TestClient(application) as client:
            # Startup setWebhook (runs as a background task during lifespan).
            for _ in range(100):
                if any(c.get("method") == "setWebhook" for c in calls):
                    break
                time.sleep(0.01)

            for i, command in enumerate(
                [
                    "/start",
                    "/setup 10000 1 500 1000 forex",
                    "/size 1.0850 1.0835",
                    "/unlock INVALID",
                    "/unlock VALID-TEST-KEY",
                    "/size 1.0850 1.0835",
                    "/status",
                ]
            ):
                response = client.post("/telegram/webhook", json=make_update(command, update_id=i), headers=headers)
                assert response.status_code == 200
                assert response.json() == {"ok": True}

            # Signed Gumroad refund ping for the same license.
            raw = b"resource_name=refund&license_key=VALID-TEST-KEY&product_id=" + TEST_PRODUCT_ID.encode()
            hook = client.post(
                "/webhooks/gumroad",
                content=raw,
                headers={
                    "Content-Type": "application/x-www-form-urlencoded",
                    "X-Gumroad-Signature": sign_gumroad(raw, "whsec_test"),
                },
            )
            assert hook.status_code == 200
            assert hook.json() == {"ok": True, "event": "refund", "matched": 1}

            after_refund = client.post(
                "/telegram/webhook", json=make_update("/status", update_id=99), headers=headers
            )
            assert after_refund.status_code == 200

        # --- Telegram setWebhook request (made once at startup) ---
        set_hook = [c for c in calls if c.get("method") == "setWebhook"]
        assert len(set_hook) == 1
        assert set_hook[0]["payload"] == {
            "url": "https://riskguard.onrender.com/telegram/webhook",
            "allowed_updates": ["message"],
            "drop_pending_updates": False,
            "secret_token": TG_SECRET,
        }

        # --- Telegram sendMessage requests ---
        assert len(sent_messages) == 8  # 7 commands + 1 status after refund
        texts = [m["text"] for m in sent_messages]
        assert all(m["chat_id"] == CHAT_ID for m in sent_messages)
        assert "Prop-Firm Risk Guard" in texts[0]
        assert "Position size: 0.66 lots" in texts[2]
        assert "Free plan: 2 of 3 /size calculations left today" in texts[2]
        assert "The license key is invalid or does not match this product." in texts[3]
        assert "Paid plan unlocked" in texts[4]
        assert "Paid plan: unlimited /size calculations." in texts[5]
        assert "Free plan" not in texts[5]
        assert "Plan: PAID" in texts[6]
        assert "Plan: FREE" in texts[7]
        assert "License on file: refunded (not active)." in texts[7]
        # No secrets or license keys are ever echoed to the chat.
        joined = "\n".join(texts)
        assert "TEST-TOKEN" not in joined
        assert "VALID-TEST-KEY" not in joined
        assert TG_SECRET not in joined
        assert "paid@example.com" not in joined

        # --- Gumroad verify requests ---
        gumroad_calls = [c["form"] for c in calls if c["kind"] == "gumroad"]
        assert gumroad_calls == [
            {
                "product_id": [TEST_PRODUCT_ID],
                "license_key": ["INVALID"],
                "increment_uses_count": ["false"],
            },
            {
                "product_id": [TEST_PRODUCT_ID],
                "license_key": ["VALID-TEST-KEY"],
                "increment_uses_count": ["false"],
            },
        ]

        # Product URL is used in free-plan messages.
        assert TEST_PRODUCT_URL in texts[0]
        db.close()
