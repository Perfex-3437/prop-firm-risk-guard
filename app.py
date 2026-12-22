"""FastAPI entrypoint for Prop-Firm Risk Guard (Render free-tier web service).

Endpoints
---------
``GET  /health``                      -> ``{"ok": true}``
``POST /telegram/webhook``            -> Telegram update (validates
                                         ``X-Telegram-Bot-Api-Secret-Token``)
``POST /telegram/webhook/{secret}``   -> same, secret in the path
``POST /webhooks/gumroad``            -> Gumroad Ping / resource notifications

The Telegram webhook acknowledges immediately (HTTP 200) and processes the
update in a FastAPI background task, so slow Gumroad re-verification never
delays Telegram's delivery acknowledgement.
"""
from __future__ import annotations

import asyncio
import hmac
import logging
import os
from contextlib import asynccontextmanager, suppress
from typing import Any, AsyncIterator

from fastapi import BackgroundTasks, FastAPI, HTTPException, Request

from bot import RiskGuardBot, TelegramSender
from config import Settings
from db import Database
from gumroad import (
    classify_gumroad_event,
    parse_webhook_payload,
    verify_webhook_signature_detail,
)

log = logging.getLogger("riskguard.app")


def _configure_logging() -> None:
    level = logging.getLevelName((os.getenv("LOG_LEVEL") or "INFO").upper())
    if not isinstance(level, int):
        level = logging.INFO
    logging.basicConfig(
        level=level,
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    )


async def _set_telegram_webhook(settings: Settings, telegram: TelegramSender) -> None:
    """Register the Telegram webhook with secret-token header validation."""
    url = settings.webhook_url
    if not (settings.telegram_bot_token and url):
        log.info(
            "Telegram setWebhook skipped: TELEGRAM_BOT_TOKEN and/or RENDER_EXTERNAL_URL not set"
        )
        return

    payload: dict[str, Any] = {
        "url": url,
        "allowed_updates": ["message"],
        "drop_pending_updates": False,
    }
    if settings.telegram_webhook_secret:
        payload["secret_token"] = settings.telegram_webhook_secret
    else:
        log.warning(
            "TELEGRAM_WEBHOOK_SECRET is not set: Telegram updates will be rejected with HTTP 401 "
            "until it is configured (bot cannot receive commands)"
        )

    try:
        result = await telegram.call("setWebhook", payload)
    except Exception:  # pragma: no cover - defensive around custom senders
        log.exception("Telegram setWebhook raised an unexpected error")
        return

    if result and result.get("ok"):
        log.info("Telegram webhook configured: %s", url)
    else:
        description = str((result or {}).get("description") or "no response from Telegram")
        log.error("Telegram setWebhook failed: %s", description[:300])


def _telegram_authorized(
    settings: Settings, path_secret: str | None, header_secret: str | None
) -> bool:
    """Constant-time check of the webhook secret (path variant or header variant)."""
    expected = settings.telegram_webhook_secret
    if not expected:
        return False
    expected_bytes = expected.encode("utf-8")
    if path_secret is not None:
        return hmac.compare_digest(path_secret.encode("utf-8"), expected_bytes)
    if not header_secret:
        return False
    return hmac.compare_digest(header_secret.encode("utf-8"), expected_bytes)


def create_app(
    settings: Settings | None = None,
    *,
    db: Database | None = None,
    bot: RiskGuardBot | None = None,
) -> FastAPI:
    """Application factory (dependency injection makes testing easy)."""
    if bot is not None:
        settings = bot.settings
        database = bot.db
        risk_bot = bot
    else:
        settings = settings or Settings.from_env()
        database = db or Database(settings.db_path)
        risk_bot = RiskGuardBot(settings, database)

    _configure_logging()

    @asynccontextmanager
    async def lifespan(app: FastAPI) -> AsyncIterator[None]:
        webhook_task: asyncio.Task[None] | None = None
        if settings.telegram_bot_token and settings.webhook_url:
            webhook_task = asyncio.create_task(
                _set_telegram_webhook(settings, risk_bot.telegram)
            )
        else:
            log.info(
                "Telegram setWebhook skipped on startup: TELEGRAM_BOT_TOKEN and/or "
                "RENDER_EXTERNAL_URL not set"
            )
        try:
            yield
        finally:
            if webhook_task is not None and not webhook_task.done():
                webhook_task.cancel()
                with suppress(asyncio.CancelledError):
                    await webhook_task
            database.close()

    app = FastAPI(
        title="Prop-Firm Risk Guard",
        description="Telegram position-size and loss-limit guard bot (calc only, not financial advice).",
        version="1.0.0",
        lifespan=lifespan,
    )
    app.state.settings = settings
    app.state.db = database
    app.state.bot = risk_bot

    @app.get("/")
    async def root() -> dict[str, Any]:
        return {"service": "Prop-Firm Risk Guard", "ok": True, "health": "/health"}

    @app.get("/health")
    async def health() -> dict[str, bool]:
        return {"ok": True}

    async def _enqueue_telegram_update(
        request: Request, background_tasks: BackgroundTasks, path_secret: str | None
    ) -> dict[str, Any]:
        header_secret = request.headers.get("x-telegram-bot-api-secret-token")
        if not _telegram_authorized(request.app.state.settings, path_secret, header_secret):
            raise HTTPException(status_code=401, detail="Unauthorized")
        try:
            update = await request.json()
        except Exception:
            # Not a valid Telegram update; acknowledge so Telegram does not retry.
            return {"ok": True, "ignored": True}
        if isinstance(update, dict):
            background_tasks.add_task(request.app.state.bot.handle_update, update)
        return {"ok": True}

    @app.post("/telegram/webhook")
    async def telegram_webhook(
        request: Request, background_tasks: BackgroundTasks
    ) -> dict[str, Any]:
        return await _enqueue_telegram_update(request, background_tasks, None)

    @app.post("/telegram/webhook/{secret}")
    async def telegram_webhook_with_path_secret(
        secret: str, request: Request, background_tasks: BackgroundTasks
    ) -> dict[str, Any]:
        return await _enqueue_telegram_update(request, background_tasks, secret)

    @app.post("/webhooks/gumroad")
    async def gumroad_webhook(request: Request) -> dict[str, Any]:
        app_settings: Settings = request.app.state.settings
        raw_body = await request.body()
        secret = app_settings.gumroad_webhook_secret
        signature = request.headers.get("x-gumroad-signature")
        trusted = False

        if secret:
            # Ping deliveries are signed with X-Gumroad-Signature. API resource
            # subscription callbacks (refund, cancellation, subscription_*) are
            # not signed by Gumroad, so they authenticate with a ?token=<secret>
            # query parameter on the post_url instead.
            signature_ok, signature_reason = verify_webhook_signature_detail(
                raw_body, signature, secret
            )
            token = request.query_params.get("token")
            token_ok = bool(token) and hmac.compare_digest(
                token.encode("utf-8"), secret.encode("utf-8")
            )
            if not (signature_ok or token_ok):
                reasons = [f"signature={signature_reason}"]
                if token is not None and not token_ok:
                    reasons.append("query_token_mismatch")
                # Diagnostics only: never log the secret, token or signature value.
                log.warning(
                    "Rejected Gumroad webhook: missing or invalid X-Gumroad-Signature/token (%s)",
                    ", ".join(reasons),
                )
                raise HTTPException(status_code=401, detail="Invalid signature")
            trusted = True
        else:
            log.warning(
                "GUMROAD_WEBHOOK_SECRET is not set: accepting an unsigned Gumroad webhook. "
                "Configure Gumroad Ping signing and the secret to authenticate events."
            )

        payload = parse_webhook_payload(raw_body, request.headers.get("content-type", ""))
        if payload is None:
            log.warning("Gumroad webhook body could not be parsed; acknowledging and ignoring")
            return {"ok": True, "ignored": True, "detail": "unparseable_payload"}

        event = classify_gumroad_event(payload, app_settings.gumroad_product_id)
        return request.app.state.bot.handle_gumroad_event(event, trusted=trusted)

    return app


# Uvicorn entrypoint: ``uvicorn app:app --host 0.0.0.0 --port $PORT``
app = create_app()


if __name__ == "__main__":  # pragma: no cover - convenience for local runs
    import uvicorn

    uvicorn.run(app, host="0.0.0.0", port=int(os.getenv("PORT", "8000")))
