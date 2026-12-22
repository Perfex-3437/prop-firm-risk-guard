"""Tests for the Gumroad verification client, signature check and event parsing."""
from __future__ import annotations

import asyncio
import hashlib
import hmac
from urllib.parse import parse_qs

import httpx
import pytest

from gumroad import (
    GumroadClient,
    classify_gumroad_event,
    evaluate_license_payload,
    parse_webhook_payload,
    verify_webhook_signature,
)

from conftest import TEST_PRODUCT_ID

NOW = 1_800_000_000  # fixed unix timestamp for signature tests


def make_purchase(**overrides):
    purchase = {
        "product_id": TEST_PRODUCT_ID,
        "email": "trader@example.com",
        "refunded": False,
        "disputed": False,
        "dispute_won": False,
        "chargebacked": False,
        "subscription_cancelled_at": None,
        "subscription_ended_at": None,
        "subscription_failed_at": None,
    }
    purchase.update(overrides)
    return purchase


def make_payload(success=True, **purchase_overrides):
    if not success:
        return {"success": False, "message": "That license does not exist for the provided product."}
    return {"success": True, "uses": 1, "purchase": make_purchase(**purchase_overrides)}


def sign(body: bytes, secret: str = "whsec_test", timestamp: int = NOW) -> str:
    digest = hmac.new(
        secret.encode("utf-8"), f"{timestamp}.".encode("ascii") + body, hashlib.sha256
    ).hexdigest()
    return f"t={timestamp},v1={digest}"


# ---------------------------------------------------------------------------
# evaluate_license_payload
# ---------------------------------------------------------------------------


class TestEvaluateLicensePayload:
    def test_valid_license(self):
        result = evaluate_license_payload(make_payload(), TEST_PRODUCT_ID)
        assert result.valid is True
        assert result.code == "ok"
        assert result.email == "trader@example.com"
        assert result.product_id == TEST_PRODUCT_ID
        assert result.retryable is False

    def test_valid_when_product_id_not_returned(self):
        payload = make_payload()
        del payload["purchase"]["product_id"]
        assert evaluate_license_payload(payload, TEST_PRODUCT_ID).valid is True

    def test_valid_one_time_purchase_has_no_recurrence(self):
        result = evaluate_license_payload(make_payload(), TEST_PRODUCT_ID)
        assert result.is_subscription is False
        assert result.recurrence is None

    @pytest.mark.parametrize(
        ("raw", "expected"), [("monthly", "monthly"), ("yearly", "yearly"), ("Monthly", "monthly"), (" every_2_months ", "every_2_months")]
    )
    def test_valid_membership_reports_recurrence(self, raw, expected):
        result = evaluate_license_payload(
            make_payload(recurrence=raw, subscription_id="sub_123"), TEST_PRODUCT_ID
        )
        assert result.valid is True
        assert result.is_subscription is True
        assert result.recurrence == expected

    def test_membership_without_recurrence_is_still_a_subscription(self):
        result = evaluate_license_payload(
            make_payload(subscription_id="sub_123"), TEST_PRODUCT_ID
        )
        assert result.valid is True
        assert result.is_subscription is True
        assert result.recurrence is None

    @pytest.mark.parametrize("bad", [123, "", "monthly; drop table", "x" * 40, None, ["monthly"]])
    def test_malformed_recurrence_is_ignored(self, bad):
        result = evaluate_license_payload(make_payload(recurrence=bad), TEST_PRODUCT_ID)
        assert result.valid is True
        assert result.recurrence is None

    def test_membership_end_timestamps_stay_rejected(self):
        for field, code in (
            ("subscription_cancelled_at", "cancelled"),
            ("subscription_ended_at", "ended"),
            ("subscription_failed_at", "failed_payment"),
        ):
            result = evaluate_license_payload(
                make_payload(subscription_id="sub_123", recurrence="monthly", **{field: "2027-01-22T00:00:00Z"}),
                TEST_PRODUCT_ID,
            )
            assert (result.valid, result.code) == (False, code)

    def test_valid_when_product_check_not_configured(self):
        result = evaluate_license_payload(make_payload(product_id="anything"), "")
        assert result.valid is True

    @pytest.mark.parametrize(
        "payload",
        [
            {"success": False, "message": "That license does not exist for the provided product."},
            {"success": "true", "purchase": make_purchase()},  # must be boolean True
            {"success": None},
            {},
            None,
            [],
            "success",
        ],
    )
    def test_rejected_when_success_is_not_true(self, payload):
        expected_code = "bad_response" if not isinstance(payload, dict) else "invalid_key"
        result = evaluate_license_payload(payload, TEST_PRODUCT_ID)
        assert result.valid is False
        assert result.code == expected_code
        if expected_code == "invalid_key":
            assert result.retryable is False

    @pytest.mark.parametrize("purchase", [None, "nope", [], 5])
    def test_missing_or_malformed_purchase_is_retryable(self, purchase):
        result = evaluate_license_payload({"success": True, "purchase": purchase}, TEST_PRODUCT_ID)
        assert result.valid is False
        assert result.code == "bad_response"
        assert result.retryable is True

    def test_refunded_is_rejected(self):
        result = evaluate_license_payload(make_payload(refunded=True), TEST_PRODUCT_ID)
        assert (result.valid, result.code) == (False, "refunded")

    def test_subscription_cancelled_is_rejected(self):
        result = evaluate_license_payload(
            make_payload(subscription_cancelled_at="2026-12-01T00:00:00Z"), TEST_PRODUCT_ID
        )
        assert (result.valid, result.code) == (False, "cancelled")

    def test_subscription_ended_is_rejected(self):
        result = evaluate_license_payload(
            make_payload(subscription_ended_at="2026-12-01T00:00:00Z"), TEST_PRODUCT_ID
        )
        assert (result.valid, result.code) == (False, "ended")

    def test_subscription_failed_is_rejected(self):
        result = evaluate_license_payload(
            make_payload(subscription_failed_at="2026-12-01T00:00:00Z"), TEST_PRODUCT_ID
        )
        assert (result.valid, result.code) == (False, "failed_payment")

    def test_empty_cancellation_timestamps_do_not_reject(self):
        result = evaluate_license_payload(
            make_payload(subscription_cancelled_at="", subscription_ended_at=None), TEST_PRODUCT_ID
        )
        assert result.valid is True

    def test_product_mismatch_is_rejected(self):
        result = evaluate_license_payload(make_payload(product_id="other-product"), TEST_PRODUCT_ID)
        assert (result.valid, result.code) == (False, "product_mismatch")

    def test_chargebacked_is_rejected(self):
        result = evaluate_license_payload(make_payload(chargebacked=True), TEST_PRODUCT_ID)
        assert (result.valid, result.code) == (False, "chargebacked")

    def test_disputed_is_rejected_unless_dispute_won(self):
        lost = evaluate_license_payload(make_payload(disputed=True), TEST_PRODUCT_ID)
        assert (lost.valid, lost.code) == (False, "disputed")
        won = evaluate_license_payload(
            make_payload(disputed=True, dispute_won=True), TEST_PRODUCT_ID
        )
        assert won.valid is True

    def test_refund_takes_precedence_over_other_flags(self):
        result = evaluate_license_payload(
            make_payload(refunded=True, subscription_ended_at="2026-01-01", product_id="other"),
            TEST_PRODUCT_ID,
        )
        assert result.code == "refunded"

    def test_error_messages_never_echo_the_license_key(self):
        secret_key = "SUPER-SECRET-LICENSE-KEY-1234"
        for payload in (
            {"success": False, "message": "bad key"},
            make_payload(refunded=True, license_key=secret_key),
        ):
            result = evaluate_license_payload(payload, TEST_PRODUCT_ID)
            assert secret_key not in result.message


# ---------------------------------------------------------------------------
# GumroadClient (httpx.MockTransport, no real network)
# ---------------------------------------------------------------------------


class TestGumroadClient:
    def test_request_shape_and_valid_response(self):
        seen: list[httpx.Request] = []

        def handler(request: httpx.Request) -> httpx.Response:
            seen.append(request)
            return httpx.Response(200, json=make_payload())

        client = GumroadClient(TEST_PRODUCT_ID, transport=httpx.MockTransport(handler))
        result = asyncio.run(client.verify_license("VALID-TEST-KEY"))

        assert result.valid is True
        assert len(seen) == 1
        request = seen[0]
        assert request.method == "POST"
        assert str(request.url) == "https://api.gumroad.com/v2/licenses/verify"
        assert request.headers["content-type"].startswith("application/x-www-form-urlencoded")
        form = parse_qs(request.content.decode("utf-8"))
        assert form == {
            "product_id": [TEST_PRODUCT_ID],
            "license_key": ["VALID-TEST-KEY"],
            "increment_uses_count": ["false"],
        }

    def test_http_200_success_false_is_invalid_key(self):
        def handler(request: httpx.Request) -> httpx.Response:
            return httpx.Response(200, json={"success": False, "message": "invalid"})

        client = GumroadClient(TEST_PRODUCT_ID, transport=httpx.MockTransport(handler))
        result = asyncio.run(client.verify_license("BAD-KEY"))
        assert (result.valid, result.code, result.retryable) == (False, "invalid_key", False)

    def test_http_404_json_is_invalid_key(self):
        def handler(request: httpx.Request) -> httpx.Response:
            return httpx.Response(
                404, json={"success": False, "message": "That license does not exist"}
            )

        client = GumroadClient(TEST_PRODUCT_ID, transport=httpx.MockTransport(handler))
        result = asyncio.run(client.verify_license("BAD-KEY"))
        assert (result.valid, result.code) == (False, "invalid_key")

    def test_http_404_without_json_is_transient(self):
        def handler(request: httpx.Request) -> httpx.Response:
            return httpx.Response(404, text="<html>not found</html>")

        client = GumroadClient(TEST_PRODUCT_ID, transport=httpx.MockTransport(handler))
        result = asyncio.run(client.verify_license("KEY"))
        assert (result.valid, result.code, result.retryable) == (False, "bad_response", True)

    @pytest.mark.parametrize("status", [429, 500, 502, 503])
    def test_server_and_rate_limit_errors_are_retryable(self, status):
        def handler(request: httpx.Request) -> httpx.Response:
            return httpx.Response(status, json={"success": False})

        client = GumroadClient(TEST_PRODUCT_ID, transport=httpx.MockTransport(handler))
        result = asyncio.run(client.verify_license("KEY"))
        assert (result.valid, result.code, result.retryable) == (False, "network_error", True)

    @pytest.mark.parametrize("status", [400, 401, 403, 422])
    def test_other_4xx_is_api_error_not_retryable(self, status):
        def handler(request: httpx.Request) -> httpx.Response:
            return httpx.Response(status, json={"success": False})

        client = GumroadClient(TEST_PRODUCT_ID, transport=httpx.MockTransport(handler))
        result = asyncio.run(client.verify_license("KEY"))
        assert (result.valid, result.code, result.retryable) == (False, "api_error", False)

    def test_http_200_non_json_is_transient(self):
        def handler(request: httpx.Request) -> httpx.Response:
            return httpx.Response(200, text="<html>oops</html>")

        client = GumroadClient(TEST_PRODUCT_ID, transport=httpx.MockTransport(handler))
        result = asyncio.run(client.verify_license("KEY"))
        assert (result.valid, result.code, result.retryable) == (False, "bad_response", True)

    def test_timeout_is_retryable_network_error(self):
        def handler(request: httpx.Request) -> httpx.Response:
            raise httpx.ReadTimeout("timed out", request=request)

        client = GumroadClient(TEST_PRODUCT_ID, transport=httpx.MockTransport(handler))
        result = asyncio.run(client.verify_license("KEY"))
        assert (result.valid, result.code, result.retryable) == (False, "network_error", True)

    def test_connect_error_is_retryable_network_error(self):
        def handler(request: httpx.Request) -> httpx.Response:
            raise httpx.ConnectError("no route", request=request)

        client = GumroadClient(TEST_PRODUCT_ID, transport=httpx.MockTransport(handler))
        result = asyncio.run(client.verify_license("KEY"))
        assert (result.valid, result.code, result.retryable) == (False, "network_error", True)

    def test_missing_product_id_is_not_configured_without_any_request(self):
        def handler(request: httpx.Request) -> httpx.Response:  # pragma: no cover
            raise AssertionError("no HTTP call should be made when unconfigured")

        client = GumroadClient("", transport=httpx.MockTransport(handler))
        result = asyncio.run(client.verify_license("KEY"))
        assert (result.valid, result.code, result.retryable) == (False, "not_configured", False)

    def test_empty_key_is_rejected_without_any_request(self):
        def handler(request: httpx.Request) -> httpx.Response:  # pragma: no cover
            raise AssertionError("no HTTP call should be made for an empty key")

        client = GumroadClient(TEST_PRODUCT_ID, transport=httpx.MockTransport(handler))
        result = asyncio.run(client.verify_license("   "))
        assert (result.valid, result.code) == (False, "invalid_key")


# ---------------------------------------------------------------------------
# Webhook signature verification
# ---------------------------------------------------------------------------


class TestWebhookSignature:
    BODY = b"resource_name=sale&license_key=ABC123&email=buyer%40example.com"

    def test_valid_signature(self):
        header = sign(self.BODY)
        assert verify_webhook_signature(self.BODY, header, "whsec_test", now=NOW) is True

    def test_valid_signature_with_default_now(self):
        import time

        body = b"resource_name=refund&license_key=ABC"
        assert verify_webhook_signature(body, sign(body, timestamp=int(time.time())), "whsec_test")

    def test_tampered_body_rejected(self):
        header = sign(self.BODY)
        assert verify_webhook_signature(self.BODY + b"&x=1", header, "whsec_test", now=NOW) is False

    def test_wrong_secret_rejected(self):
        header = sign(self.BODY, secret="other-secret")
        assert verify_webhook_signature(self.BODY, header, "whsec_test", now=NOW) is False

    def test_stale_or_future_timestamp_rejected(self):
        assert verify_webhook_signature(self.BODY, sign(self.BODY, timestamp=NOW - 301), "whsec_test", now=NOW) is False
        assert verify_webhook_signature(self.BODY, sign(self.BODY, timestamp=NOW + 301), "whsec_test", now=NOW) is False

    def test_timestamp_at_skew_limit_accepted(self):
        assert verify_webhook_signature(self.BODY, sign(self.BODY, timestamp=NOW - 300), "whsec_test", now=NOW) is True

    @pytest.mark.parametrize(
        "header",
        [
            None,
            "",
            "garbage",
            "t=abc,v1=deadbeef",
            "t=1800000000",
            "v1=deadbeef",
            "t=1800000000,v1=",
            "t=1800000000,v1=not-hex-\u00e9",
            ",,,",
        ],
    )
    def test_malformed_headers_rejected_without_raising(self, header):
        assert verify_webhook_signature(self.BODY, header, "whsec_test", now=NOW) is False

    def test_empty_secret_rejected(self):
        assert verify_webhook_signature(self.BODY, sign(self.BODY), "", now=NOW) is False

    def test_signature_diagnostics_explain_rejection_without_leaking_values(self):
        from gumroad import verify_webhook_signature_detail

        assert verify_webhook_signature_detail(self.BODY, None, "whsec_test", now=NOW) == (
            False,
            "missing_header",
        )
        assert verify_webhook_signature_detail(
            self.BODY, f"t={NOW},v1=deadbeef", "whsec_test", now=NOW
        ) == (False, "signature_mismatch")
        ok, reason = verify_webhook_signature_detail(
            self.BODY, sign(self.BODY, timestamp=NOW - 600), "whsec_test", now=NOW
        )
        assert ok is False and reason.startswith("stale_timestamp") and "600s" in reason
        assert verify_webhook_signature_detail(self.BODY, sign(self.BODY), "whsec_test", now=NOW) == (
            True,
            "ok",
        )
        _, malformed = verify_webhook_signature_detail(self.BODY, "garbage", "whsec_test", now=NOW)
        assert malformed == "malformed_header"
        _, bad_ts = verify_webhook_signature_detail(self.BODY, "t=abc,v1=deadbeef", "whsec_test", now=NOW)
        assert bad_ts == "malformed_timestamp"
        for reason in ("missing_header", "signature_mismatch", "stale_timestamp"):
            assert "whsec_test" not in reason and "deadbeef" not in reason

    def test_multiple_v1_values_secret_rotation(self):
        old = sign(self.BODY, secret="old-secret").split("v1=")[1]
        new = sign(self.BODY, secret="new-secret").split("v1=")[1]
        header = f"t={NOW},v1={old},v1={new}"
        assert verify_webhook_signature(self.BODY, header, "new-secret", now=NOW) is True
        assert verify_webhook_signature(self.BODY, header, "old-secret", now=NOW) is True


# ---------------------------------------------------------------------------
# Payload parsing and event classification
# ---------------------------------------------------------------------------


class TestWebhookParsing:
    def test_form_encoded_ping(self):
        raw = b"resource_name=sale&license_key=ABC-123&email=buyer%40example.com&price=1500&test=false"
        payload = parse_webhook_payload(raw, "application/x-www-form-urlencoded")
        assert payload == {
            "resource_name": "sale",
            "license_key": "ABC-123",
            "email": "buyer@example.com",
            "price": "1500",
            "test": "false",
        }

    def test_json_resource_notification(self):
        raw = b'{"resource_name":"subscription_ended","license_key":"ABC","user_email":"a@b.com"}'
        assert parse_webhook_payload(raw, "application/json") == {
            "resource_name": "subscription_ended",
            "license_key": "ABC",
            "user_email": "a@b.com",
        }

    def test_json_body_without_json_content_type(self):
        assert parse_webhook_payload(b'{"event":"refund"}', "") == {"event": "refund"}

    def test_json_content_type_with_invalid_json(self):
        assert parse_webhook_payload(b"{not json", "application/json") is None

    def test_invalid_or_empty_bodies(self):
        assert parse_webhook_payload(b"", "") is None
        assert parse_webhook_payload(b"not-a-form-body", "") is None
        assert parse_webhook_payload(b"[]", "application/json") is None
        assert parse_webhook_payload(b"x" * (256 * 1024 + 1), "application/x-www-form-urlencoded") is None


class TestClassifyGumroadEvent:
    def test_sale_ping(self):
        event = classify_gumroad_event(
            {
                "resource_name": "sale",
                "license_key": "KEY-1",
                "email": "buyer@example.com",
                "product_id": TEST_PRODUCT_ID,
                "test": "false",
            },
            TEST_PRODUCT_ID,
        )
        assert event.event == "sale"
        assert event.license_key == "KEY-1"
        assert event.email == "buyer@example.com"
        assert event.is_test is False
        assert event.product_mismatch is False

    def test_refund_ping(self):
        event = classify_gumroad_event(
            {"resource_name": "refund", "license_key": "KEY-1", "email": "buyer@example.com", "refunded": "true"},
            TEST_PRODUCT_ID,
        )
        assert event.event == "refund"

    def test_sale_with_refunded_flag_is_a_refund(self):
        event = classify_gumroad_event(
            {"resource_name": "sale", "license_key": "KEY-1", "refunded": "true"}, TEST_PRODUCT_ID
        )
        assert event.event == "refund"

    def test_legacy_ping_without_resource_name_is_a_sale(self):
        event = classify_gumroad_event(
            {"license_key": "KEY-1", "email": "buyer@example.com", "refunded": "false"}, TEST_PRODUCT_ID
        )
        assert event.event == "sale"

    def test_legacy_ping_with_refunded_flag_is_a_refund(self):
        event = classify_gumroad_event(
            {"license_key": "KEY-1", "email": "buyer@example.com", "refunded": "true"}, TEST_PRODUCT_ID
        )
        assert event.event == "refund"

    def test_subscription_ended_json(self):
        event = classify_gumroad_event(
            {
                "resource_name": "subscription_ended",
                "license_key": "KEY-1",
                "user_email": "sub@example.com",
                "ended_at": "2026-12-01T00:00:00Z",
                "ended_reason": "cancelled",
            },
            TEST_PRODUCT_ID,
        )
        assert event.event == "subscription_ended"
        assert event.email == "sub@example.com"

    def test_subscription_updated_active(self):
        event = classify_gumroad_event(
            {"resource_name": "subscription_updated", "license_key": "KEY-1", "user_email": "sub@example.com"},
            TEST_PRODUCT_ID,
        )
        assert event.event == "subscription_updated"

    def test_subscription_updated_with_cancelled_flag_is_only_a_cancellation(self):
        # A cancellation flag means the subscriber asked to cancel; Gumroad
        # keeps access active until the end of the paid period.
        event = classify_gumroad_event(
            {"resource_name": "subscription_updated", "license_key": "KEY-1", "cancelled": "true"},
            TEST_PRODUCT_ID,
        )
        assert event.event == "cancellation"

    def test_subscription_cancelled_at_end_timestamp_ends_access(self):
        # In the verify API, subscription_cancelled_at is the membership END time.
        event = classify_gumroad_event(
            {
                "resource_name": "subscription_updated",
                "license_key": "KEY-1",
                "subscription_cancelled_at": "2026-12-31T00:00:00Z",
            },
            TEST_PRODUCT_ID,
        )
        assert event.event == "subscription_ended"

    def test_subscription_updated_with_false_flags_stays_active(self):
        event = classify_gumroad_event(
            {
                "resource_name": "subscription_updated",
                "license_key": "KEY-1",
                "cancelled": False,
                "subscription_ended_at": None,
                "status": "active",
            },
            TEST_PRODUCT_ID,
        )
        assert event.event == "subscription_updated"

    def test_cancellation_event_keeps_access_until_period_end(self):
        event = classify_gumroad_event(
            {
                "resource_name": "cancellation",
                "license_key": "KEY-1",
                "subscription_id": "sub_123",
                "recurrence": "monthly",
                "cancelled": "true",
                "cancelled_at": "2027-01-22T00:00:00Z",
                "cancelled_by_buyer": "true",
            },
            TEST_PRODUCT_ID,
        )
        assert event.event == "cancellation"
        assert event.recurrence == "monthly"
        assert event.billing == "monthly"

    def test_subscription_ended_with_cancelled_reason_revokes(self):
        event = classify_gumroad_event(
            {
                "resource_name": "subscription_ended",
                "license_key": "KEY-1",
                "user_email": "sub@example.com",
                "ended_at": "2027-01-22T00:00:00Z",
                "ended_reason": "cancelled",
                "recurrence": "yearly",
                "subscription_id": "sub_123",
            },
            TEST_PRODUCT_ID,
        )
        assert event.event == "subscription_ended"
        assert event.billing == "yearly"

    def test_sale_ping_billing_type(self):
        one_time = classify_gumroad_event(
            {"resource_name": "sale", "license_key": "K", "refunded": "false"}
        )
        assert one_time.event == "sale"
        assert one_time.billing == "one_time"

        membership = classify_gumroad_event(
            {
                "resource_name": "sale",
                "license_key": "K",
                "refunded": "false",
                "subscription_id": "sub_1",
                "recurrence": "yearly",
                "is_recurring_charge": "true",
            }
        )
        assert membership.event == "sale"
        assert membership.billing == "yearly"
        assert membership.recurrence == "yearly"

        membership_no_interval = classify_gumroad_event(
            {"resource_name": "sale", "license_key": "K", "subscription_id": "sub_1"}
        )
        assert membership_no_interval.billing == "subscription"

    def test_subscription_restarted_restores_access(self):
        event = classify_gumroad_event(
            {
                "resource_name": "subscription_restarted",
                "license_key": "KEY-1",
                "subscription_id": "sub_123",
                "recurrence": "yearly",
                "restarted_at": "2026-12-01",
            },
            TEST_PRODUCT_ID,
        )
        assert event.event == "subscription_updated"
        assert event.billing == "yearly"

    def test_dispute_and_chargeback_revoke_and_dispute_won_restores(self):
        assert classify_gumroad_event({"resource_name": "dispute", "license_key": "K"}).event == "refund"
        assert classify_gumroad_event({"resource_name": "chargeback", "license_key": "K"}).event == "refund"
        assert classify_gumroad_event({"resource_name": "dispute_won", "license_key": "K"}).event == "subscription_updated"

    @pytest.mark.parametrize(
        ("payload", "expected"),
        [
            ({"event": "sale", "license_key": "K"}, "sale"),
            ({"type": "sale", "license_key": "K"}, "sale"),
            ({"event": "refund", "license_key": "K"}, "refund"),
            ({"action": "refund", "license_key": "K"}, "refund"),
            ({"event": "subscription_updated", "license_key": "K"}, "subscription_updated"),
            ({"event": "subscription_ended", "license_key": "K"}, "subscription_ended"),
            ({"event": "subscription.ended", "license_key": "K"}, "subscription_ended"),
            ({"event": "cancellation", "license_key": "K"}, "cancellation"),
            ({"event": "subscription.cancelled", "license_key": "K"}, "cancellation"),
            ({"resource_name": "payout", "license_key": "K"}, "unknown"),
            ({}, "unknown"),
            ({"email": "nobody@example.com"}, "unknown"),
        ],
    )
    def test_event_name_variants(self, payload, expected):
        assert classify_gumroad_event(payload).event == expected

    def test_email_field_variants(self):
        for field in ("email", "purchase_email", "user_email", "subscriber_email", "buyer_email"):
            event = classify_gumroad_event({"event": "sale", field: "x@example.com"})
            assert event.email == "x@example.com"

    def test_product_mismatch_detection(self):
        mismatch = classify_gumroad_event(
            {"resource_name": "sale", "product_id": "other", "license_key": "K"}, TEST_PRODUCT_ID
        )
        assert mismatch.product_mismatch is True

        match = classify_gumroad_event(
            {"resource_name": "sale", "product_id": TEST_PRODUCT_ID, "license_key": "K"}, TEST_PRODUCT_ID
        )
        assert match.product_mismatch is False

        no_product = classify_gumroad_event({"resource_name": "sale", "license_key": "K"}, TEST_PRODUCT_ID)
        assert no_product.product_mismatch is False

    def test_test_flag(self):
        assert classify_gumroad_event({"resource_name": "sale", "test": "true"}).is_test is True
        assert classify_gumroad_event({"resource_name": "sale", "test": True}).is_test is True
        assert classify_gumroad_event({"resource_name": "sale", "test": "false"}).is_test is False
