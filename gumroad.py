"""Gumroad license verification client, ping signature check and event parsing.

License verification
--------------------
``POST https://api.gumroad.com/v2/licenses/verify`` with form data
``product_id``, ``license_key`` and ``increment_uses_count=false``.

A key is rejected when:
* ``success`` is not ``True``;
* ``purchase.refunded`` is true;
* ``purchase.subscription_cancelled_at``, ``subscription_ended_at`` or
  ``subscription_failed_at`` is set (Gumroad documents these as membership
  *end* timestamps, not the cancellation-request time);
* ``purchase.product_id`` does not match the configured product (when returned);
* (extra safety) the purchase was charged back or is disputed and not won.

Recurring memberships
---------------------
Monthly/yearly payments are collected by Gumroad, not by this service. A valid
verify response carries ``purchase.recurrence`` (e.g. ``monthly``/``yearly``)
and ``purchase.subscription_id`` for memberships; both are surfaced so the bot
can tell the user whether their key is a recurring membership or a one-time
purchase. Renewals keep the same key and verify as valid; when a membership
actually ends Gumroad fills an end timestamp and the next verification revokes
access.

Ping webhook signature (Gumroad's documented scheme)
----------------------------------------------------
``X-Gumroad-Signature: t=<unix seconds>,v1=<hex>`` where ``v1`` is the hex
HMAC-SHA256 of ``"<t>." + raw_request_body`` keyed with the signing secret.
Requests with a timestamp more than 300 seconds away are rejected.

Gumroad's signing applies to Ping deliveries. API ``resource_subscriptions``
callbacks (cancellation / subscription_ended / refund / ...) are not signed
with that secret, so the app can alternatively authenticate them with a
``?token=<GUMROAD_WEBHOOK_SECRET>`` query parameter on the callback URL.
"""
from __future__ import annotations

import hashlib
import hmac
import json
import logging
import time
from dataclasses import dataclass
from typing import Any, Mapping
from urllib.parse import parse_qsl

import httpx

log = logging.getLogger("riskguard.gumroad")

VERIFY_PATH = "/v2/licenses/verify"
SIGNATURE_MAX_SKEW_SECONDS = 300
MAX_WEBHOOK_BODY_BYTES = 256 * 1024

# Human-readable messages. They never contain license keys or raw Gumroad text.
MESSAGES: dict[str, str] = {
    "ok": "License verified.",
    "invalid_key": "The license key is invalid or does not match this product.",
    "refunded": "This purchase was refunded.",
    "cancelled": "This subscription was cancelled.",
    "ended": "This subscription has ended.",
    "failed_payment": "The subscription payment failed.",
    "disputed": "This purchase is disputed.",
    "chargebacked": "This purchase was charged back.",
    "product_mismatch": "This license key belongs to a different product.",
    "not_configured": "License verification is not configured on this deployment.",
    "network_error": "Gumroad could not be reached. Please try again shortly.",
    "api_error": "Gumroad rejected the verification request. Please try again later.",
    "bad_response": "Gumroad returned an unexpected response. Please try again shortly.",
}


@dataclass(frozen=True)
class LicenseResult:
    valid: bool
    code: str
    message: str
    email: str | None = None
    product_id: str | None = None
    retryable: bool = False
    recurrence: str | None = None
    is_subscription: bool = False


def _result(
    code: str,
    *,
    valid: bool = False,
    retryable: bool = False,
    email: str | None = None,
    product_id: str | None = None,
    recurrence: str | None = None,
    is_subscription: bool = False,
) -> LicenseResult:
    return LicenseResult(
        valid=valid,
        code=code,
        message=MESSAGES.get(code, MESSAGES["bad_response"]),
        email=email,
        product_id=product_id,
        retryable=retryable,
        recurrence=recurrence,
        is_subscription=is_subscription,
    )


def _clean_recurrence(value: Any) -> str | None:
    """Normalize Gumroad's ``recurrence`` (``monthly``, ``yearly``, ...)."""
    if not isinstance(value, str):
        return None
    token = value.strip().lower()
    if not token or len(token) > 32:
        return None
    if any(ch not in "abcdefghijklmnopqrstuvwxyz0123456789_-" for ch in token):
        return None
    return token


# ---------------------------------------------------------------------------
# Response evaluation (pure)
# ---------------------------------------------------------------------------


def _is_true(value: Any) -> bool:
    return value is True


def _is_set(value: Any) -> bool:
    """Truthy timestamp/flag: None, '', False and 0 count as not set."""
    if value is None or value is False:
        return False
    if isinstance(value, str):
        return value.strip() not in ("", "0", "false", "False", "null", "None")
    if isinstance(value, (int, float)):
        return value != 0
    return bool(value)


def evaluate_license_payload(payload: Any, product_id: str) -> LicenseResult:
    """Apply the acceptance/rejection rules to a Gumroad verify response."""
    if not isinstance(payload, Mapping):
        return _result("bad_response", retryable=True)

    if payload.get("success") is not True:
        msg = payload.get("message")
        if isinstance(msg, str) and msg.strip():
            log.info("Gumroad verify rejected a key: %s", msg.strip()[:120])
        return _result("invalid_key")

    purchase = payload.get("purchase")
    if not isinstance(purchase, Mapping):
        return _result("bad_response", retryable=True)

    email_raw = purchase.get("email")
    email = email_raw.strip() if isinstance(email_raw, str) and email_raw.strip() else None
    returned_product = purchase.get("product_id")
    returned_product = str(returned_product) if returned_product not in (None, "") else None
    recurrence = _clean_recurrence(purchase.get("recurrence"))
    subscription_id = purchase.get("subscription_id")
    is_subscription = bool(recurrence) or _is_set(subscription_id)

    # Rejections, in the order documented in the README. For subscriptions,
    # Gumroad documents the cancellation/ended/failed timestamps as membership
    # END timestamps: they stay null through the paid period (including after
    # the customer requests cancellation) and become non-null only once access
    # should stop. Successful renewals/restarts reset them to null.
    if _is_true(purchase.get("refunded")):
        return _result("refunded", email=email)
    if _is_set(purchase.get("subscription_cancelled_at")):
        return _result("cancelled", email=email)
    if _is_set(purchase.get("subscription_ended_at")):
        return _result("ended", email=email)
    if product_id and returned_product and returned_product != str(product_id):
        return _result("product_mismatch", email=email)

    # Extra safety checks beyond the minimum brief.
    if _is_set(purchase.get("subscription_failed_at")):
        return _result("failed_payment", email=email)
    if _is_true(purchase.get("chargebacked")):
        return _result("chargebacked", email=email)
    if _is_true(purchase.get("disputed")) and not _is_true(purchase.get("dispute_won")):
        return _result("disputed", email=email)

    return _result(
        "ok",
        valid=True,
        email=email,
        product_id=returned_product,
        recurrence=recurrence,
        is_subscription=is_subscription,
    )


# ---------------------------------------------------------------------------
# Async client
# ---------------------------------------------------------------------------


class GumroadClient:
    def __init__(
        self,
        product_id: str,
        *,
        base_url: str = "https://api.gumroad.com",
        timeout: float = 10.0,
        transport: httpx.AsyncBaseTransport | None = None,
    ) -> None:
        self.product_id = (product_id or "").strip()
        self.base_url = base_url.rstrip("/")
        self.timeout = timeout
        self._transport = transport

    async def verify_license(self, license_key: str) -> LicenseResult:
        key = (license_key or "").strip()
        if not self.product_id:
            log.error("GUMROAD_PRODUCT_ID is not configured; cannot verify licenses")
            return _result("not_configured")
        if not key:
            return _result("invalid_key")

        data = {
            "product_id": self.product_id,
            "license_key": key,
            "increment_uses_count": "false",
        }
        try:
            async with httpx.AsyncClient(
                timeout=self.timeout,
                transport=self._transport,
                headers={"Accept": "application/json"},
            ) as client:
                response = await client.post(f"{self.base_url}{VERIFY_PATH}", data=data)
        except httpx.TimeoutException:
            log.warning("Gumroad license verification timed out")
            return _result("network_error", retryable=True)
        except httpx.HTTPError as exc:
            log.warning("Gumroad license verification transport error: %s", type(exc).__name__)
            return _result("network_error", retryable=True)

        status = response.status_code
        payload: Any = None
        try:
            payload = response.json()
        except ValueError:
            payload = None

        if status == 200:
            if payload is None:
                log.warning("Gumroad verify returned HTTP 200 with a non-JSON body")
                return _result("bad_response", retryable=True)
            return evaluate_license_payload(payload, self.product_id)

        if status == 404:
            # Gumroad returns 404 for unknown keys, usually with {"success": false}.
            if isinstance(payload, Mapping):
                return evaluate_license_payload(payload, self.product_id)
            log.warning("Gumroad verify returned HTTP 404 without a JSON body")
            return _result("bad_response", retryable=True)

        if status == 429 or status >= 500:
            log.warning("Gumroad verify temporarily unavailable (HTTP %s)", status)
            return _result("network_error", retryable=True)

        log.error("Gumroad verify returned unexpected HTTP %s", status)
        return _result("api_error")


# ---------------------------------------------------------------------------
# Webhook signature verification
# ---------------------------------------------------------------------------


def verify_webhook_signature_detail(
    raw_body: bytes,
    signature_header: str | None,
    secret: str,
    *,
    now: float | None = None,
    max_skew_seconds: int = SIGNATURE_MAX_SKEW_SECONDS,
) -> tuple[bool, str]:
    """Verify ``X-Gumroad-Signature`` and return ``(ok, reason)``.

    ``reason`` is a short machine-readable diagnostic safe to log (it never
    contains the secret or the signature value): ``ok``, ``secret_not_configured``,
    ``missing_header``, ``malformed_header``, ``malformed_timestamp``,
    ``stale_timestamp`` (with observed skew in seconds) or ``signature_mismatch``.
    """
    if not secret:
        return False, "secret_not_configured"
    if not signature_header or not signature_header.strip():
        return False, "missing_header"

    timestamp: str | None = None
    signatures: list[str] = []
    for part in signature_header.split(","):
        part = part.strip()
        if "=" not in part:
            continue
        key, value = part.split("=", 1)
        key = key.strip()
        value = value.strip()
        if key == "t":
            timestamp = value
        elif key == "v1" and value:
            signatures.append(value)

    if not timestamp or not signatures:
        return False, "malformed_header"
    if not (timestamp.isascii() and timestamp.isdigit()):
        return False, "malformed_timestamp"

    now_ts = time.time() if now is None else now
    skew = abs(now_ts - int(timestamp))
    if skew > max_skew_seconds:
        return False, f"stale_timestamp (skew {int(skew)}s > {int(max_skew_seconds)}s)"

    signed = timestamp.encode("ascii") + b"." + raw_body
    expected = hmac.new(secret.encode("utf-8"), signed, hashlib.sha256).hexdigest().encode("ascii")
    for candidate in signatures:
        if hmac.compare_digest(expected, candidate.encode("utf-8", errors="replace")):
            return True, "ok"
    return False, "signature_mismatch"


def verify_webhook_signature(
    raw_body: bytes,
    signature_header: str | None,
    secret: str,
    *,
    now: float | None = None,
    max_skew_seconds: int = SIGNATURE_MAX_SKEW_SECONDS,
) -> bool:
    """Verify ``X-Gumroad-Signature: t=<unix>,v1=<hex>`` against the raw body."""
    ok, _reason = verify_webhook_signature_detail(
        raw_body,
        signature_header,
        secret,
        now=now,
        max_skew_seconds=max_skew_seconds,
    )
    return ok


# ---------------------------------------------------------------------------
# Webhook payload parsing and event classification
# ---------------------------------------------------------------------------


def parse_webhook_payload(raw: bytes, content_type: str = "") -> dict[str, Any] | None:
    """Parse a Gumroad Ping (form-encoded) or resource notification (JSON) body."""
    if not raw or len(raw) > MAX_WEBHOOK_BODY_BYTES:
        return None
    ctype = (content_type or "").lower()
    text = raw.decode("utf-8", errors="replace")
    stripped = text.lstrip()

    if "json" in ctype or stripped.startswith("{"):
        try:
            data = json.loads(text)
        except ValueError:
            data = None
        if isinstance(data, dict):
            return data
        if "json" in ctype:
            return None

    pairs = parse_qsl(text, keep_blank_values=False)
    if not pairs:
        return None
    return {str(k): v for k, v in pairs}


@dataclass(frozen=True)
class GumroadEvent:
    event: str  # sale | refund | cancellation | subscription_updated | subscription_ended | unknown
    license_key: str | None = None
    email: str | None = None
    product_id: str | None = None
    is_test: bool = False
    product_mismatch: bool = False
    raw_event: str = ""
    recurrence: str | None = None
    # 'one_time', a subscription interval ('monthly'/'yearly'/...), 'subscription'
    # or None when the event does not say.
    billing: str | None = None


def _first_str(payload: Mapping[str, Any], *names: str) -> str | None:
    for name in names:
        value = payload.get(name)
        if isinstance(value, str) and value.strip():
            return value.strip()
    return None


def _truthy(value: Any) -> bool:
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)):
        return value != 0
    if isinstance(value, str):
        return value.strip().lower() in ("true", "1", "yes", "on")
    return False


def _normalize_token(value: Any) -> str:
    if not isinstance(value, str):
        return ""
    token = value.strip().lower()
    for char in (" ", "-", ".", "/"):
        token = token.replace(char, "_")
    while "__" in token:
        token = token.replace("__", "_")
    return token.strip("_")


_REVOKE_TOKENS = {
    "refund", "refunded", "chargeback", "chargebacked", "dispute", "disputed", "dispute_lost",
}
_ENDED_TOKENS = {"subscription_ended", "subscription_end", "ended", "subscription_terminated"}
_CANCELLATION_TOKENS = {
    "cancellation", "subscription_cancelled", "subscription_canceled", "cancelled", "canceled",
}
_SUBSCRIPTION_TOKENS = {
    "subscription_updated", "subscription_restarted", "subscription_created",
    "subscription_renewed", "subscription_charge", "dispute_won",
}
_SALE_TOKENS = {"sale", "purchase", "subscription_purchase"}
_ENDED_STATUSES = {"ended", "inactive", "terminated"}
_CANCELLATION_STATUSES = {"cancelled", "canceled", "pending_cancellation"}


def classify_gumroad_event(
    payload: Mapping[str, Any], configured_product_id: str = ""
) -> GumroadEvent:
    """Map a Gumroad Ping / resource notification payload to a canonical event.

    Canonical events: ``sale``, ``refund``, ``cancellation``,
    ``subscription_updated``, ``subscription_ended`` or ``unknown``.

    * ``refund`` / disputes / chargebacks revoke access immediately.
    * ``subscription_ended`` revokes access immediately (Gumroad's
      ``ended_at`` / ``ended_reason`` — the membership has actually ended).
    * ``cancellation`` only means the subscriber requested cancellation.
      Gumroad keeps the membership active until the end of the paid period
      (``cancelled_at`` is that future end time), so access is NOT revoked
      here; ``subscription_ended`` or the next verify-API check ends it.
    * ``subscription_updated`` (including ``subscription_restarted`` and
      ``dispute_won``) restores/refreshes access, then re-verification applies.
    * ``sale`` covers one-time purchases and recurring membership charges.
    """
    license_key = _first_str(payload, "license_key", "licenseKey", "license")
    email = _first_str(
        payload, "email", "purchase_email", "user_email", "subscriber_email", "buyer_email"
    )
    product_id = _first_str(payload, "product_id", "productId")
    is_test = _truthy(payload.get("test"))
    recurrence = _clean_recurrence(payload.get("recurrence"))
    subscription_id = _first_str(payload, "subscription_id", "subscriptionId")

    raw_tokens: list[str] = []
    for field in ("event", "type", "action", "resource_name", "resource"):
        token = _normalize_token(payload.get(field))
        if token and token not in raw_tokens:
            raw_tokens.append(token)
    token_set = set(raw_tokens)

    refunded_flag = _truthy(payload.get("refunded")) or _truthy(payload.get("chargebacked"))
    status = _normalize_token(payload.get("status") or payload.get("subscription_status"))
    ended_flags = (
        any(_truthy(payload.get(k)) for k in ("ended", "terminated", "access_revoked"))
        or any(
            _is_set(payload.get(k))
            for k in ("subscription_ended_at", "ended_at", "subscription_cancelled_at")
        )
        or status in _ENDED_STATUSES
    )
    cancellation_flags = (
        any(_truthy(payload.get(k)) for k in ("cancelled", "canceled"))
        or _is_set(payload.get("cancelled_at"))
        or status in _CANCELLATION_STATUSES
    )

    if refunded_flag or (token_set & _REVOKE_TOKENS):
        event = "refund"
    elif (token_set & _ENDED_TOKENS) or ended_flags:
        event = "subscription_ended"
    elif (token_set & _CANCELLATION_TOKENS) or cancellation_flags:
        event = "cancellation"
    elif token_set & _SUBSCRIPTION_TOKENS:
        event = "subscription_updated"
    elif token_set & _SALE_TOKENS:
        event = "sale"
    elif not raw_tokens and license_key:
        # Legacy Gumroad Ping payloads have no resource_name; they are sales.
        event = "sale"
    else:
        event = "unknown"

    mismatch = bool(
        configured_product_id
        and product_id
        and str(product_id) != str(configured_product_id)
    )

    is_subscription = bool(
        subscription_id
        or recurrence
        or (token_set & _CANCELLATION_TOKENS)
        or any(t.startswith("subscription_") for t in token_set)
    )
    if event in ("refund", "unknown"):
        billing = None
    elif event == "sale":
        billing = (recurrence or "subscription") if is_subscription else "one_time"
    else:
        billing = recurrence or "subscription"

    return GumroadEvent(
        event=event,
        license_key=license_key,
        email=email,
        product_id=product_id,
        is_test=is_test,
        product_mismatch=mismatch,
        raw_event=",".join(raw_tokens),
        recurrence=recurrence,
        billing=billing,
    )
