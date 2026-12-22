"""Telegram command handlers, state flow and reply formatting.

Uses direct Telegram Bot API calls over httpx (no framework, no polling) so the
webhook can acknowledge updates immediately and do the real work afterwards.
"""
from __future__ import annotations

import logging
import math
import re
import threading
import time
from collections import deque
from datetime import datetime, timedelta, timezone
from typing import Any, Awaitable, Callable, Mapping, Protocol

import httpx

from config import Settings
from db import Database, LicenseRow, UserRow, parse_utc, utc_now_iso
from gumroad import GumroadClient, GumroadEvent, LicenseResult
from math_engine import (
    CRYPTO_DEFAULT_STEP,
    DEFAULT_PIP_SIZE,
    DEFAULT_PIP_VALUE_PER_LOT,
    FOREX_LOT_STEP,
    InputError,
    SizeResult,
    RiskDecision,
    calculate_crypto_size,
    calculate_forex_size,
    drawdown_amount,
    drawdown_pct,
    evaluate_alerts,
    evaluate_trade_risk,
    format_money,
    format_number,
    format_quantity,
    parse_number,
    remaining_daily_loss,
    safe_echo,
    validate_pnl_amount,
    validate_setup,
)

log = logging.getLogger("riskguard.bot")

DISCLAIMER = (
    "Risk/lot-size calculator only. Not financial advice. "
    "Always verify with your broker/prop firm rules."
)

# WAT = West Africa Time = UTC+1, no daylight saving. Used for the free-tier
# "calendar day" quota.
WAT = timezone(timedelta(hours=1), "WAT")

_LICENSE_KEY_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_-]{3,127}$")
_COMMAND_RE = re.compile(r"^/([A-Za-z0-9_]+)(?:@[A-Za-z0-9_]+)?$")

_STATUS_BY_CODE = {
    "refunded": "refunded",
    "disputed": "revoked",
    "chargebacked": "revoked",
    "cancelled": "cancelled",
    "ended": "cancelled",
    "failed_payment": "cancelled",
    "invalid_key": "invalid",
    "product_mismatch": "invalid",
}


# ---------------------------------------------------------------------------
# Small pure helpers
# ---------------------------------------------------------------------------


def with_disclaimer(text: str) -> str:
    """Append the mandatory disclaimer to every bot output."""
    return f"{text.rstrip()}\n\n{DISCLAIMER}"


def wat_day_key(now: datetime) -> str:
    """Calendar day key (YYYY-MM-DD) in WAT for the free-tier quota."""
    if now.tzinfo is None:
        now = now.replace(tzinfo=timezone.utc)
    return now.astimezone(WAT).date().isoformat()


def parse_command(text: str) -> tuple[str, list[str]]:
    """Extract ``(command, args)`` from a Telegram message text.

    Supports ``/cmd@BotName`` addressing. Returns ``("", [])`` for non-commands.
    """
    stripped = (text or "").strip()
    if not stripped.startswith("/"):
        return "", []
    parts = stripped.split()
    head = parts[0]
    match = _COMMAND_RE.match(head)
    if not match:
        return "", []
    return match.group(1).lower(), parts[1:]


def _signed_money(amount: float) -> str:
    sign = "+" if amount > 0 else "-"
    return f"{sign}{format_money(abs(amount))}"


def _fmt_price(value: float) -> str:
    return format_number(value, 10)


def _fmt_distance(value: float) -> str:
    return format_number(value, 4)


def _billing_from_result(result: LicenseResult) -> str:
    """Derive the stored billing label from a Gumroad verify result."""
    if result.is_subscription:
        return result.recurrence or "subscription"
    return "one_time"


def billing_summary(billing: str | None) -> str | None:
    """Human-readable description of how Gumroad bills this license."""
    if not billing:
        return None
    if billing == "one_time":
        return "one-time Gumroad purchase (not recurring)"
    if billing == "subscription":
        return "recurring Gumroad membership (billing interval not reported)"
    return f"recurring Gumroad membership (billed {billing})"


def _unlock_billing_text(result: LicenseResult) -> str:
    if result.is_subscription:
        if result.recurrence:
            return (
                f"Gumroad billing: {result.recurrence} membership — Gumroad collects the recurring "
                "payments. Cancelling stops future charges; access continues until the end of the "
                "paid period and is then downgraded automatically."
            )
        return (
            "Gumroad billing: recurring membership — Gumroad collects the recurring payments. "
            "Cancelling stops future charges; access continues until the end of the paid period "
            "and is then downgraded automatically."
        )
    return (
        "Gumroad billing: one-time purchase (not recurring). If you expected monthly/yearly "
        "billing, check that you bought the membership product."
    )


# ---------------------------------------------------------------------------
# Rate limiting (in-memory, per chat_id, sliding window)
# ---------------------------------------------------------------------------


class RateLimiter:
    """Allow at most ``max_commands`` per rolling ``window_seconds`` per chat."""

    def __init__(
        self,
        max_commands: int = 10,
        window_seconds: float = 60.0,
        clock: Callable[[], float] | None = None,
    ) -> None:
        self.max_commands = max(1, int(max_commands))
        self.window_seconds = float(window_seconds)
        self._clock = clock or time.monotonic
        self._hits: dict[int, deque[float]] = {}
        self._lock = threading.Lock()

    def check(self, chat_id: int) -> tuple[bool, float]:
        """Record a command hit if allowed -> ``(allowed, retry_after_seconds)``."""
        now = self._clock()
        cutoff = now - self.window_seconds
        with self._lock:
            queue = self._hits.get(chat_id)
            if queue is None:
                queue = deque()
                self._hits[chat_id] = queue
            while queue and queue[0] <= cutoff:
                queue.popleft()
            if len(queue) >= self.max_commands:
                retry_after = max(0.0, queue[0] + self.window_seconds - now)
                return False, retry_after
            queue.append(now)
            if len(self._hits) > 10_000:  # bound memory under abuse
                self._prune(cutoff)
            return True, 0.0

    def _prune(self, cutoff: float) -> None:
        stale = [
            chat_id
            for chat_id, queue in self._hits.items()
            if not queue or queue[-1] <= cutoff
        ]
        for chat_id in stale:
            self._hits.pop(chat_id, None)


# ---------------------------------------------------------------------------
# Telegram Bot API client
# ---------------------------------------------------------------------------


class TelegramSender(Protocol):
    async def send_message(self, chat_id: int, text: str) -> bool: ...

    async def call(self, method: str, payload: dict[str, Any]) -> dict[str, Any] | None: ...


class TelegramClient:
    """Minimal async Telegram Bot API client using httpx."""

    def __init__(
        self,
        token: str,
        *,
        api_base: str = "https://api.telegram.org",
        timeout: float = 10.0,
        transport: httpx.AsyncBaseTransport | None = None,
    ) -> None:
        self._token = (token or "").strip()
        self.api_base = api_base.rstrip("/")
        self.timeout = timeout
        self._transport = transport

    async def call(self, method: str, payload: dict[str, Any]) -> dict[str, Any] | None:
        """POST to a Bot API method. Returns parsed JSON or None on transport error."""
        url = f"{self.api_base}/bot{self._token}/{method}"
        try:
            async with httpx.AsyncClient(timeout=self.timeout, transport=self._transport) as client:
                response = await client.post(url, json=payload)
        except httpx.HTTPError as exc:
            # Never log the URL: it contains the bot token.
            log.warning("Telegram %s request failed (%s)", method, type(exc).__name__)
            return None
        try:
            data = response.json()
        except ValueError:
            log.warning("Telegram %s returned HTTP %s with a non-JSON body", method, response.status_code)
            return None
        if not isinstance(data, dict):
            return None
        if not data.get("ok"):
            log.warning(
                "Telegram %s failed: HTTP %s %s",
                method,
                response.status_code,
                str(data.get("description", ""))[:200],
            )
        return data

    async def send_message(self, chat_id: int, text: str) -> bool:
        data = await self.call(
            "sendMessage",
            {
                "chat_id": int(chat_id),
                "text": text[:4096],
                "disable_web_page_preview": True,
            },
        )
        return bool(data and data.get("ok"))


# ---------------------------------------------------------------------------
# Reply formatting (pure functions, easy to test)
# ---------------------------------------------------------------------------


def format_size_reply(size: SizeResult, decision: RiskDecision, user: UserRow) -> str:
    """Format the ``/size`` answer including the guard decision."""
    allowed = decision.allowed
    lines: list[str] = []

    if allowed and not size.below_minimum:
        lines.append("TRADE ALLOWED — position size calculated.")
    elif allowed and size.below_minimum:
        lines.append(
            "SIZE TOO SMALL — the calculated position is below the minimum step. Do not round up."
        )
    else:
        lines.append("TRADE BLOCKED — do not place this trade.")

    if not allowed:
        lines.append("")
        lines.append("Reasons:")
        for reason in decision.reasons:
            lines.append(f"- {reason}")

    lines.append("")
    if size.mode == "forex":
        lines.append("Mode: FOREX")
        lines.append(f"Entry: {_fmt_price(size.entry)} | Stop: {_fmt_price(size.stop)}")
        lines.append(f"Stop distance: {_fmt_distance(size.stop_distance)} pips")
        lines.append(f"Risk amount: {format_money(size.risk_amount)} ({size.risk_pct:g}% of {format_money(size.balance)})")
        lines.append(
            f"Pip value per lot: {format_money(size.pip_value_per_lot or 0.0)} | "
            f"Pip size: {format_number(size.pip_size or DEFAULT_PIP_SIZE, 8)}"
        )
        unit = "lots"
    else:
        lines.append("Mode: CRYPTO/FUTURES")
        lines.append(f"Entry: {_fmt_price(size.entry)} | Stop: {_fmt_price(size.stop)}")
        lines.append(f"Stop distance: {_fmt_distance(size.stop_distance)} (price difference per unit)")
        lines.append(f"Risk amount: {format_money(size.risk_amount)} ({size.risk_pct:g}% of {format_money(size.balance)})")
        unit = "units"

    if allowed:
        size_text = format_quantity(size.size, size.step)
        raw_text = format_number(size.raw_size, 8)
        if size.mode == "forex":
            detail = f"rounded DOWN to {format_quantity(size.step, size.step)}; unrounded {raw_text}"
        else:
            detail = f"rounded DOWN to step {format_quantity(size.step, size.step)}; unrounded {raw_text}"
        lines.append(f"Position size: {size_text} {unit} ({detail})")
        if size.below_minimum:
            minimum = format_quantity(size.step, size.step)
            lines.append(
                f"WARNING: size is {size_text} {unit}, below the {minimum} {unit} minimum step. "
                "Do not round up — skip this trade or reduce risk within your rules."
            )
    else:
        lines.append("Position size: NOT ISSUED (trade blocked)")

    lines.append("")
    lines.append(
        f"Remaining daily loss buffer: {format_money(decision.remaining_daily_loss)} of "
        f"{format_money(decision.daily_loss_limit)} (daily P/L: {format_money(decision.daily_pnl)})"
    )
    lines.append(
        f"Remaining max drawdown buffer: {format_money(decision.remaining_drawdown)} of "
        f"{format_money(decision.max_drawdown)} (drawdown used: {decision.drawdown_limit_pct:.1f}%)"
    )
    return "\n".join(lines)


def format_pnl_reply(amount: float, updated: UserRow, alerts: Any, notice: str | None) -> str:
    """Format the ``/pnl`` answer with 80% warning / 100% stop alerts on top."""
    lines: list[str] = []
    if alerts.level == "stop":
        lines.append("STOP ALERT")
    elif alerts.level == "warning":
        lines.append("WARNING ALERT")
    if alerts.messages:
        lines.extend(alerts.messages)
        lines.append("")

    remaining = remaining_daily_loss(updated.daily_loss_limit, updated.daily_pnl)
    dd = drawdown_amount(updated.peak_equity, updated.current_equity)
    dd_pct_of_peak = drawdown_pct(updated.peak_equity, updated.current_equity)

    lines.append(f"Logged P/L: {_signed_money(amount)}")
    lines.append(
        f"Daily P/L: {format_money(updated.daily_pnl)} "
        f"({alerts.daily_loss_pct:.1f}% of the {format_money(updated.daily_loss_limit)} daily loss limit used)"
    )
    lines.append(f"Remaining daily buffer: {format_money(remaining)}")
    lines.append(
        f"Equity: {format_money(updated.current_equity)} | Peak equity: {format_money(updated.peak_equity)}"
    )
    lines.append(
        f"Drawdown: {format_money(dd)} ({dd_pct_of_peak:.2f}% of peak) — "
        f"{alerts.drawdown_limit_pct:.1f}% of the {format_money(updated.max_drawdown)} max drawdown limit"
    )
    if notice:
        lines.append("")
        lines.append(notice)
    return "\n".join(lines)


# ---------------------------------------------------------------------------
# Bot
# ---------------------------------------------------------------------------


class RiskGuardBot:
    """Command router and business logic for Prop-Firm Risk Guard."""

    def __init__(
        self,
        settings: Settings,
        db: Database,
        *,
        gumroad: GumroadClient | None = None,
        telegram: TelegramSender | None = None,
        now_fn: Callable[[], datetime] | None = None,
        monotonic_fn: Callable[[], float] | None = None,
    ) -> None:
        self.settings = settings
        self.db = db
        self.gumroad: GumroadClient = gumroad or GumroadClient(
            settings.gumroad_product_id,
            base_url=settings.gumroad_api_base,
            timeout=settings.http_timeout_seconds,
        )
        self.telegram: TelegramSender = telegram or TelegramClient(
            settings.telegram_bot_token,
            api_base=settings.telegram_api_base,
            timeout=settings.http_timeout_seconds,
        )
        self._now = now_fn or (lambda: datetime.now(timezone.utc))
        self.rate_limiter = RateLimiter(
            settings.rate_limit_max_commands,
            settings.rate_limit_window_seconds,
            clock=monotonic_fn or time.monotonic,
        )
        self._handlers: dict[str, Callable[[int, list[str]], Awaitable[str]]] = {
            "start": self._cmd_start,
            "help": self._cmd_help,
            "setup": self._cmd_setup,
            "size": self._cmd_size,
            "pnl": self._cmd_pnl,
            "resetday": self._cmd_resetday,
            "status": self._cmd_status,
            "unlock": self._cmd_unlock,
            "setwebhook": self._cmd_setwebhook,
        }

    # -- time helpers ---------------------------------------------------------

    def _now_utc(self) -> datetime:
        now = self._now()
        if now.tzinfo is None:
            now = now.replace(tzinfo=timezone.utc)
        return now.astimezone(timezone.utc)

    def now_iso(self) -> str:
        return utc_now_iso(self._now_utc())

    # -- update entry points --------------------------------------------------

    async def handle_update(self, update: Mapping[str, Any]) -> None:
        """Process one Telegram Update. Never raises (called from background task)."""
        try:
            if not isinstance(update, Mapping):
                return
            message = update.get("message")
            if not isinstance(message, Mapping):
                return
            text = message.get("text")
            chat = message.get("chat")
            sender = message.get("from")
            if not isinstance(text, str) or not isinstance(chat, Mapping):
                return
            chat_id = chat.get("id")
            if not isinstance(chat_id, int) or isinstance(chat_id, bool):
                return
            if isinstance(sender, Mapping) and sender.get("is_bot"):
                return
            chat_type = chat.get("type", "private")
            await self.handle_text(chat_id, text, chat_type=chat_type if isinstance(chat_type, str) else "private")
        except Exception:  # pragma: no cover - defensive boundary
            log.exception("Unhandled error while processing a Telegram update")

    async def handle_text(self, chat_id: int, text: str, *, chat_type: str = "private") -> None:
        """Route one text message and send the reply via Telegram."""
        stripped = (text or "").strip()
        if not stripped:
            return
        if not stripped.startswith("/"):
            if chat_type == "private":
                await self._reply(
                    chat_id,
                    "I only understand commands. Send /help to see what I can do.",
                )
            return

        command, args = parse_command(stripped)
        if not command:
            return

        allowed, retry_after = self.rate_limiter.check(chat_id)
        if not allowed:
            wait_seconds = max(1, math.ceil(retry_after))
            await self._reply(
                chat_id,
                f"Rate limit reached: maximum {self.rate_limiter.max_commands} commands per "
                f"minute. Try again in {wait_seconds}s.",
            )
            return

        handler = self._handlers.get(command)
        if handler is None:
            await self._reply(
                chat_id,
                f"Unknown command /{safe_echo(command, 32)}. Send /help to see available commands.",
            )
            return

        reply = await handler(chat_id, args)
        await self._reply(chat_id, reply)

    async def _reply(self, chat_id: int, text: str) -> None:
        try:
            await self.telegram.send_message(chat_id, with_disclaimer(text))
        except Exception:  # pragma: no cover - network boundary
            log.exception("Failed to send Telegram reply")

    # -- license / access -----------------------------------------------------

    def _license_fresh(self, row: LicenseRow, now: datetime) -> bool:
        verified = parse_utc(row.verified_at)
        if verified is None:
            return False
        age = (now - verified).total_seconds()
        return 0 <= age < self.settings.license_ttl_hours * 3600.0

    async def _refresh_access(self, chat_id: int) -> tuple[str | None, bool]:
        """Return ``(downgrade_notice_or_None, is_paid)``.

        Active licenses are re-verified with Gumroad at most every
        ``license_ttl_hours`` (24h). Definitive rejections downgrade the user to
        FREE; transient Gumroad/network failures keep existing access and retry
        on the next command.
        """
        row = self.db.get_license(chat_id)
        if row is None or row.status != "active":
            return None, False

        now = self._now_utc()
        if self._license_fresh(row, now):
            return None, True

        result: LicenseResult = await self.gumroad.verify_license(row.license_key)
        now_iso = utc_now_iso(now)
        if result.valid:
            self.db.upsert_license(
                chat_id,
                row.license_key,
                result.email or row.email,
                "active",
                now_iso,
                row.last_event or "reverify",
                now_iso,
                billing=_billing_from_result(result),
            )
            log.info("License re-verified for chat_id=%s", chat_id)
            return None, True

        if result.retryable:
            if row.verified_at is None:
                # Activated by an unsigned webhook and never verified with Gumroad:
                # a transient failure must not grant paid access.
                log.warning(
                    "Pending license activation could not be verified for chat_id=%s (%s)",
                    chat_id,
                    result.code,
                )
                notice = (
                    "Your paid access is pending Gumroad verification, which could not be "
                    f"completed right now. {result.message} You remain on the FREE plan "
                    f"({self.settings.free_daily_limit} /size calculations per day) until "
                    "verification succeeds; try again shortly or re-run /unlock <LICENSE_KEY>."
                )
                return notice, False
            log.warning(
                "License re-verification deferred for chat_id=%s (%s)", chat_id, result.code
            )
            return None, True

        status = _STATUS_BY_CODE.get(result.code, "inactive")
        self.db.set_license_status(chat_id, status, f"reverify:{result.code}", now_iso)
        log.info("License re-verification rejected for chat_id=%s (%s)", chat_id, result.code)
        notice = (
            f"Your paid license is no longer active. {result.message} "
            f"You are back on the FREE plan ({self.settings.free_daily_limit} /size calculations per day). "
            "Fix billing or renew, then run /unlock <LICENSE_KEY> again."
        )
        return notice, False

    # -- webhook handling -----------------------------------------------------

    def handle_gumroad_event(self, event: GumroadEvent, *, trusted: bool) -> dict[str, Any]:
        """Apply a classified Gumroad webhook event to stored licenses.

        ``trusted`` means the request was authenticated (valid Gumroad
        signature or shared-secret token); only then is ``verified_at``
        refreshed. Unsigned activations are stored with ``verified_at=None``
        so the next command re-verifies via the API. A ``cancellation`` event
        only records the request: access continues until the end of the paid
        period, when ``subscription_ended`` or API re-verification ends it.
        """
        now_iso = self.now_iso()
        base: dict[str, Any] = {"ok": True, "event": event.event}

        if event.product_mismatch:
            self.db.log_webhook_event(
                event="unknown",
                license_key=event.license_key,
                email=event.email,
                matched=0,
                detail="product_mismatch",
                now=now_iso,
            )
            log.warning("Ignoring Gumroad webhook for a different product_id")
            return {**base, "event": "unknown", "matched": 0, "ignored": "product_mismatch"}

        if event.event == "unknown":
            self.db.log_webhook_event(
                event="unknown",
                license_key=event.license_key,
                email=event.email,
                matched=0,
                detail="unknown_event",
                now=now_iso,
            )
            return {**base, "matched": 0, "ignored": "unknown_event"}

        test_suffix = " (test)" if event.is_test else ""
        if event.event == "cancellation":
            # Gumroad sends `cancellation` when the subscriber requests
            # cancellation. Access continues until the end of the paid period
            # (the future `cancelled_at` date), so status/verified_at stay
            # untouched here; `subscription_ended` or the next verify-API check
            # ends access. Do not revoke a paying subscriber early.
            chat_ids = self.db.record_license_event(
                license_key=event.license_key,
                email=event.email,
                last_event=f"cancellation{test_suffix}",
                now=now_iso,
            )
            detail = f"cancellation{test_suffix}; access continues until period end"
        elif event.event in ("refund", "subscription_ended"):
            status = "refunded" if event.event == "refund" else "cancelled"
            chat_ids = self.db.revoke_licenses(
                license_key=event.license_key,
                email=event.email,
                status=status,
                last_event=f"{event.event}{test_suffix}",
                now=now_iso,
            )
            detail = f"{event.event}{test_suffix}"
        else:
            # sale / subscription_updated (includes restarted / renewal)
            verified_at = now_iso if trusted else None
            chat_ids = self.db.activate_licenses(
                license_key=event.license_key,
                email=event.email,
                verified_at=verified_at,
                last_event=f"{event.event}{test_suffix}",
                now=now_iso,
                billing=event.billing,
            )
            state = "refreshed" if trusted else "pending_reverify"
            detail = f"{event.event}{test_suffix}; verified_at={state}"

        self.db.log_webhook_event(
            event=event.event,
            license_key=event.license_key,
            email=event.email,
            matched=len(chat_ids),
            detail=detail,
            now=now_iso,
        )
        log.info(
            "Gumroad webhook %s applied: matched=%d trusted=%s test=%s",
            event.event,
            len(chat_ids),
            trusted,
            event.is_test,
        )
        return {**base, "matched": len(chat_ids)}

    # -- /start and /help -----------------------------------------------------

    async def _cmd_start(self, chat_id: int, args: list[str]) -> str:
        limit = self.settings.free_daily_limit
        link = self.settings.gumroad_product_url
        if link:
            upgrade_line = (
                "Paid plan (Gumroad membership — monthly or yearly, unlimited /size calculations): "
                f"{link}"
            )
        else:
            upgrade_line = (
                "Paid plan (Gumroad membership — monthly or yearly): link is not configured "
                "on this deployment yet."
            )

        return "\n".join(
            [
                "Prop-Firm Risk Guard",
                "Position sizing + daily loss / max drawdown guardrails for prop-firm and retail traders.",
                "",
                "No exchange API keys. No trade execution. No signals. No financial advice.",
                "",
                f"FREE plan: {limit} /size calculations per calendar day (WAT, UTC+1), resetting at midnight WAT.",
                f"PAID plan: unlimited /size calculations.",
                upgrade_line,
                "Already paid? Unlock with: /unlock <LICENSE_KEY>",
                "",
                "Quick start:",
                "/setup 10000 1 500 1000 forex",
                "/size 1.0850 1.0835",
                "/pnl -150",
                "/status",
                "",
                "Restarts: on Render's free tier the local database is wiped on restarts/redeploys. "
                "If you are paid and get downgraded to FREE, re-run /unlock <LICENSE_KEY>.",
                "Send /help for all commands.",
            ]
        )

    async def _cmd_help(self, chat_id: int, args: list[str]) -> str:
        limit = self.settings.free_daily_limit
        return (
            "Prop-Firm Risk Guard — commands\n\n"
            "/setup <balance> <risk_pct> <daily_loss_limit> <max_drawdown> [mode] [step]\n"
            "  Save (or reset) your rules. mode = forex (default) or crypto.\n"
            "  Optional step = crypto quantity step (default 0.000001).\n"
            "  Examples:\n"
            "  /setup 10000 1 500 1000 forex\n"
            "  /setup 10000 1 500 1000 crypto\n"
            "  /setup 10000 1 500 1000 crypto 0.001\n\n"
            "/size <entry> <stop> [pip_value_per_lot] [pip_size]\n"
            "  Position size + daily loss / drawdown guard check.\n"
            "  Forex default: /size 1.0850 1.0835  (pip = 0.0001, $10 per lot per pip — USD-quoted majors)\n"
            "  Other pairs: /size 150.00 149.50 6.7 0.01  (pip value $6.70/lot, pip size 0.01 for JPY)\n"
            f"  Crypto: /size 50000 49000  (free plan: {limit} valid calculations per day, WAT/UTC+1)\n\n"
            "/pnl <amount>\n"
            "  Log closed-trade P/L (+ profit, - loss). Alerts at 80% (warning) and 100% (stop)\n"
            "  of the daily loss limit and the max drawdown limit.\n\n"
            "/resetday\n"
            "  Manual start-of-day reset of daily P/L. Max drawdown tracking is kept.\n\n"
            "/status\n"
            "  Balance, risk %, limits, remaining daily buffer, drawdown, plan and free quota.\n\n"
            "/unlock <LICENSE_KEY>\n"
            "  Verify a Gumroad license key and unlock unlimited /size calculations.\n\n"
            "/help — this list. /start — short intro.\n\n"
            "Assumptions: forex pip = 0.0001 price units unless pip_size is passed; lots round DOWN "
            "to 0.01; crypto quantities round DOWN to your step. A trade is blocked when risk exceeds "
            "your remaining daily loss buffer or remaining max drawdown buffer, or when either limit "
            "is already breached.\n\n"
            "No exchange keys, no trade execution, no signals, no financial advice."
        )

    # -- /setup ---------------------------------------------------------------

    async def _cmd_setup(self, chat_id: int, args: list[str]) -> str:
        usage = (
            "Usage: /setup <balance> <risk_pct> <daily_loss_limit> <max_drawdown> [forex|crypto] [step]\n"
            "Example: /setup 10000 1 500 1000 forex"
        )
        if len(args) < 4:
            return f"Could not save setup: not enough arguments.\n\n{usage}"
        if len(args) > 6:
            return f"Could not save setup: too many arguments.\n\n{usage}"

        try:
            balance = parse_number(args[0], "Balance")
            risk_pct = parse_number(args[1], "Risk %")
            daily_limit = parse_number(args[2], "Daily loss limit")
            max_drawdown = parse_number(args[3], "Max drawdown")
            mode = args[4].strip().lower() if len(args) >= 5 else "forex"
            step: float | None = None
            if len(args) == 6:
                if mode != "crypto":
                    raise InputError(
                        "A custom step is only supported in crypto mode (forex lots always use 0.01)."
                    )
                step = parse_number(args[5], "Step size")
            params = validate_setup(balance, risk_pct, daily_limit, max_drawdown, mode, step)
        except InputError as exc:
            return f"Could not save setup: {exc}\n\n{usage}"

        self.db.save_setup(chat_id, params, self.now_iso())

        if params.mode == "forex":
            rounding = "Forex lots round DOWN to 0.01; pip = 0.0001 price units by default."
        else:
            rounding = f"Crypto quantity rounds DOWN to step {format_number(params.step, 8)}."
        risk_at_balance = params.balance * params.risk_pct / 100.0
        licence = self.db.get_license(chat_id)
        plan_line = (
            "Plan: PAID — unlimited /size calculations remain active."
            if licence is not None and licence.is_active
            else f"Plan: FREE — {self.settings.free_daily_limit} /size calculations per day."
        )
        return "\n".join(
            [
                "Setup saved. Account tracking was reset for this balance.",
                f"Mode: {params.mode.upper()}",
                f"Balance: {format_money(params.balance)}",
                f"Risk per trade: {params.risk_pct:g}% ({format_money(risk_at_balance)} at current balance)",
                f"Daily loss limit: {format_money(params.daily_loss_limit)}",
                f"Max drawdown limit: {format_money(params.max_drawdown)}",
                rounding,
                "Daily P/L reset to $0.00; current equity = peak equity = balance.",
                plan_line,
                "",
                "Next: /size <entry> <stop>  or  /status",
            ]
        )

    # -- /size ----------------------------------------------------------------

    def _size_usage(self, mode: str) -> str:
        if mode == "forex":
            return (
                "Usage (forex): /size <entry> <stop> [pip_value_per_lot] [pip_size]\n"
                "Example: /size 1.0850 1.0835"
            )
        return "Usage (crypto): /size <entry> <stop>\nExample: /size 50000 49000"

    def _upgrade_message(self, notice: str | None = None) -> str:
        limit = self.settings.free_daily_limit
        link = self.settings.gumroad_product_url
        parts: list[str] = []
        if notice:
            parts.append(notice)
        parts.append(
            f"You've used all {limit} free /size calculations for today "
            "(calendar day in WAT, UTC+1 — resets at midnight WAT)."
        )
        if link:
            parts.append(
                "Unlock unlimited /size calculations with the paid plan "
                f"(Gumroad membership — monthly or yearly):\n{link}"
            )
        else:
            parts.append(
                "Unlock unlimited /size calculations with the paid plan "
                "(Gumroad membership — monthly or yearly). "
                "(Subscription link is not configured on this deployment yet.)"
            )
        parts.append(
            "Already subscribed? Re-run /unlock <LICENSE_KEY>.\n"
            "Note: on Render's free tier the local database is wiped on restarts/redeploys, so a "
            "paid unlock can be cleared. Your license key is in your Gumroad receipt."
        )
        return "\n\n".join(parts)

    async def _cmd_size(self, chat_id: int, args: list[str]) -> str:
        user = self.db.get_user(chat_id)
        if user is None:
            return "Run /setup first, e.g. /setup 10000 1 500 1000 forex"

        usage = self._size_usage(user.mode)
        if user.mode == "forex" and len(args) not in (2, 3, 4):
            return usage
        if user.mode != "forex" and len(args) != 2:
            return usage

        try:
            entry = parse_number(args[0], "Entry")
            stop = parse_number(args[1], "Stop")
            if user.mode == "forex":
                pip_value = (
                    parse_number(args[2], "Pip value per lot")
                    if len(args) >= 3
                    else DEFAULT_PIP_VALUE_PER_LOT
                )
                pip_size = (
                    parse_number(args[3], "Pip size")
                    if len(args) >= 4
                    else DEFAULT_PIP_SIZE
                )
                size = calculate_forex_size(
                    user.balance,
                    user.risk_pct,
                    entry,
                    stop,
                    pip_value_per_lot=pip_value,
                    pip_size=pip_size,
                    lot_step=user.step or FOREX_LOT_STEP,
                )
            else:
                size = calculate_crypto_size(
                    user.balance,
                    user.risk_pct,
                    entry,
                    stop,
                    step=user.step or CRYPTO_DEFAULT_STEP,
                )
        except InputError as exc:
            return f"Could not calculate position size: {exc}\n\n{usage}"

        notice, paid = await self._refresh_access(chat_id)
        decision = evaluate_trade_risk(
            size.risk_amount,
            user.daily_pnl,
            user.daily_loss_limit,
            user.peak_equity,
            user.current_equity,
            user.max_drawdown,
        )

        limit = self.settings.free_daily_limit
        if not paid:
            day = wat_day_key(self._now_utc())
            allowed, count = self.db.consume_free_usage(chat_id, day, limit)
            if not allowed:
                return self._upgrade_message(notice)
            quota_line = (
                f"Free plan: {max(0, limit - count)} of {limit} /size calculations left today "
                "(resets at midnight WAT, UTC+1)."
            )
        else:
            quota_line = "Paid plan: unlimited /size calculations."

        reply = format_size_reply(size, decision, user)
        parts = [reply, quota_line]
        if notice:
            parts.append(notice)
        return "\n\n".join(parts)

    # -- /pnl -----------------------------------------------------------------

    async def _cmd_pnl(self, chat_id: int, args: list[str]) -> str:
        usage = "Usage: /pnl <amount>\nExample: /pnl -150 (loss) or /pnl 275 (profit)"
        user = self.db.get_user(chat_id)
        if user is None:
            return "Run /setup first, e.g. /setup 10000 1 500 1000 forex"
        if len(args) != 1:
            return f"Could not log P/L: send exactly one amount.\n\n{usage}"
        try:
            raw = parse_number(args[0], "P/L amount")
            amount = validate_pnl_amount(raw)
        except InputError as exc:
            return f"Could not log P/L: {exc}\n\n{usage}"

        notice, _paid = await self._refresh_access(chat_id)
        updated = self.db.record_pnl(chat_id, amount, self.now_iso())
        if updated is None:  # pragma: no cover - user existed a moment ago
            return "Run /setup first, e.g. /setup 10000 1 500 1000 forex"

        alerts = evaluate_alerts(
            updated.daily_pnl,
            updated.daily_loss_limit,
            updated.peak_equity,
            updated.current_equity,
            updated.max_drawdown,
        )
        return format_pnl_reply(amount, updated, alerts, notice)

    # -- /resetday ------------------------------------------------------------

    async def _cmd_resetday(self, chat_id: int, args: list[str]) -> str:
        if args:
            return "Usage: /resetday (no arguments)."
        user = self.db.get_user(chat_id)
        if user is None:
            return "Run /setup first, e.g. /setup 10000 1 500 1000 forex"

        notice, _paid = await self._refresh_access(chat_id)
        updated = self.db.reset_daily(chat_id, self.now_iso())
        if updated is None:  # pragma: no cover
            return "Run /setup first, e.g. /setup 10000 1 500 1000 forex"

        dd = drawdown_amount(updated.peak_equity, updated.current_equity)
        dd_used = (dd / updated.max_drawdown * 100.0) if updated.max_drawdown > 0 else 100.0
        lines = [
            "New trading day started: daily P/L reset to $0.00.",
            f"Daily loss buffer restored: {format_money(updated.daily_loss_limit)}.",
            "Max drawdown tracking is unchanged: "
            f"drawdown {format_money(dd)} of {format_money(updated.max_drawdown)} ({dd_used:.1f}%).",
            f"Equity: {format_money(updated.current_equity)} | Peak equity: {format_money(updated.peak_equity)}",
        ]
        if dd >= updated.max_drawdown - 1e-9:
            lines.append(
                "NOTE: max drawdown is still breached — /size will keep blocking new trades until "
                "your rules are reset with /setup."
            )
        if notice:
            lines.extend(["", notice])
        return "\n".join(lines)

    # -- /status --------------------------------------------------------------

    async def _cmd_status(self, chat_id: int, args: list[str]) -> str:
        notice, paid = await self._refresh_access(chat_id)
        user = self.db.get_user(chat_id)
        licence = self.db.get_license(chat_id)
        limit = self.settings.free_daily_limit
        link = self.settings.gumroad_product_url

        lines = ["Account status"]
        if user is None:
            lines.append("No account setup yet. Run: /setup 10000 1 500 1000 forex")
        else:
            dd = drawdown_amount(user.peak_equity, user.current_equity)
            dd_pct_peak = drawdown_pct(user.peak_equity, user.current_equity)
            dd_used = (dd / user.max_drawdown * 100.0) if user.max_drawdown > 0 else 100.0
            remaining = remaining_daily_loss(user.daily_loss_limit, user.daily_pnl)
            risk_at_balance = user.balance * user.risk_pct / 100.0
            lines.extend(
                [
                    f"Mode: {user.mode.upper()}",
                    f"Balance: {format_money(user.balance)} | Risk per trade: {user.risk_pct:g}% "
                    f"({format_money(risk_at_balance)})",
                    f"Daily loss limit: {format_money(user.daily_loss_limit)} | "
                    f"Daily P/L: {format_money(user.daily_pnl)}",
                    f"Remaining daily buffer: {format_money(remaining)}",
                    f"Equity: {format_money(user.current_equity)} | Peak equity: {format_money(user.peak_equity)}",
                    f"Current drawdown: {dd_pct_peak:.2f}% of peak ({format_money(dd)}; "
                    f"{dd_used:.1f}% of the {format_money(user.max_drawdown)} max drawdown limit)",
                ]
            )
            alerts = evaluate_alerts(
                user.daily_pnl,
                user.daily_loss_limit,
                user.peak_equity,
                user.current_equity,
                user.max_drawdown,
            )
            if alerts.messages:
                lines.append("")
                lines.append("Guardrail alerts:")
                lines.extend(alerts.messages)

        if paid and licence is not None:
            verified = parse_utc(licence.verified_at)
            verified_text = (
                verified.strftime("%Y-%m-%d %H:%M UTC") if verified is not None else "pending re-check"
            )
            lines.append(
                "Plan: PAID — unlimited /size calculations. License active; last verified "
                f"{verified_text}. Re-verified with Gumroad at most every "
                f"{self.settings.license_ttl_hours:g}h when you use the bot."
            )
            billing = billing_summary(licence.billing)
            if billing:
                lines.append(f"Billing: {billing}.")
        else:
            used = self.db.get_usage(chat_id, wat_day_key(self._now_utc()))
            lines.append(
                f"Plan: FREE — {max(0, limit - used)} of {limit} /size calculations left today "
                "(resets at midnight WAT, UTC+1)."
            )
            if licence is not None and not licence.is_active:
                lines.append(
                    f"License on file: {licence.status} (not active). Renew or fix billing, then "
                    "re-run /unlock <LICENSE_KEY>."
                )
            else:
                if link:
                    lines.append(
                        "Unlimited /size calculations with the paid plan "
                        f"(Gumroad membership — monthly or yearly): {link}"
                    )
                else:
                    lines.append(
                        "Unlimited /size calculations with the paid plan "
                        "(Gumroad membership — monthly or yearly; link is not configured on "
                        "this deployment yet)."
                    )
                lines.append("Already paid? Unlock with: /unlock <LICENSE_KEY>")

        if notice:
            lines.extend(["", notice])

        lines.extend(
            [
                "",
                "Note: local state lives in an ephemeral SQLite DB on Render's free tier. "
                "If a restart wipes it, paid users can re-run /unlock <LICENSE_KEY>.",
            ]
        )
        return "\n".join(lines)

    # -- /unlock --------------------------------------------------------------

    async def _cmd_unlock(self, chat_id: int, args: list[str]) -> str:
        link = self.settings.gumroad_product_url
        usage = (
            "Usage: /unlock <LICENSE_KEY>\n"
            "Example: /unlock A1B2C3D4-E5F60718-9ABCDEF0-1234ABCD\n\n"
            "Your license key is in your Gumroad receipt / library after subscribing"
            + (f":\n{link}" if link else ".")
        )
        if len(args) != 1:
            return f"Send exactly one license key.\n\n{usage}"

        key = args[0].strip()
        if not _LICENSE_KEY_RE.match(key):
            return f"License not activated. That does not look like a Gumroad license key.\n\n{usage}"

        result = await self.gumroad.verify_license(key)
        if not result.valid:
            if result.code == "not_configured":
                return (
                    "License not activated. License verification is not configured on this "
                    "deployment yet (missing GUMROAD_PRODUCT_ID). Please contact the bot admin."
                )
            if result.retryable:
                return (
                    f"License not activated right now. {result.message} "
                    "Your key was not saved; try /unlock again in a moment."
                )
            return (
                f"License not activated. {result.message} "
                "Check that you copied the full key from your Gumroad receipt and that your "
                "subscription is active, then try /unlock again."
            )

        now_iso = self.now_iso()
        billing = _billing_from_result(result)
        self.db.upsert_license(
            chat_id,
            key,
            result.email,
            "active",
            now_iso,
            "unlock",
            now_iso,
            billing=billing,
        )
        log.info("License unlocked for chat_id=%s (billing=%s)", chat_id, billing)
        ttl = self.settings.license_ttl_hours
        return "\n".join(
            [
                "Paid plan unlocked — unlimited /size calculations are now active for this chat.",
                "",
                _unlock_billing_text(result),
                f"License verified with Gumroad. It is re-verified with Gumroad at most every {ttl:g} hours "
                "when you use the bot, and refunded or ended licenses are downgraded automatically.",
                "Your key is stored only to re-check your subscription and is never posted back to Telegram.",
                "",
                "Heads-up: this deployment uses an ephemeral SQLite database (Render free tier wipes it on "
                "restarts/redeploys). If you are switched back to FREE later, re-run /unlock <LICENSE_KEY> "
                "with the key from your Gumroad receipt.",
            ]
        )

    # -- /setwebhook (admin only) ---------------------------------------------

    async def _cmd_setwebhook(self, chat_id: int, args: list[str]) -> str:
        admin = self.settings.admin_chat_id
        if admin is None or chat_id != admin:
            return "Admin only."
        url = self.settings.webhook_url
        if not (self.settings.telegram_bot_token and self.settings.telegram_webhook_secret and url):
            return (
                "Cannot set webhook: TELEGRAM_BOT_TOKEN, TELEGRAM_WEBHOOK_SECRET and "
                "RENDER_EXTERNAL_URL must all be configured."
            )
        payload: dict[str, Any] = {
            "url": url,
            "secret_token": self.settings.telegram_webhook_secret,
            "allowed_updates": ["message"],
            "drop_pending_updates": False,
        }
        result = await self.telegram.call("setWebhook", payload)
        if result and result.get("ok"):
            return f"Telegram webhook set to {url} (X-Telegram-Bot-Api-Secret-Token validation enabled)."
        description = str((result or {}).get("description") or "no response from Telegram")
        return f"Failed to set webhook: {safe_echo(description, 200)}"
