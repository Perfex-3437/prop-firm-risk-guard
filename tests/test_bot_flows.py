"""End-to-end command-flow tests through RiskGuardBot (Telegram + Gumroad faked)."""
from __future__ import annotations

from datetime import datetime, timezone

import pytest

from bot import DISCLAIMER, RateLimiter, parse_command, wat_day_key, with_disclaimer
from conftest import CHAT_ID, TEST_PRODUCT_URL, FakeClock, make_harness
from gumroad import GumroadEvent, LicenseResult

FAST = {"rate_limit_max_commands": 100}


# ---------------------------------------------------------------------------
# Pure helpers
# ---------------------------------------------------------------------------


class TestHelpers:
    def test_parse_command_variants(self):
        assert parse_command("/setup 10000 1 500 1000 forex") == (
            "setup",
            ["10000", "1", "500", "1000", "forex"],
        )
        assert parse_command("/Size@MyRiskGuardBot 1.0850 1.0835") == ("size", ["1.0850", "1.0835"])
        assert parse_command("  /PNL@bot -400  ") == ("pnl", ["-400"])
        assert parse_command("hello") == ("", [])
        assert parse_command("/") == ("", [])
        assert parse_command("/bad-cmd x") == ("", [])

    def test_wat_day_key_boundary(self):
        # 22:30 UTC = 23:30 WAT (same day); 23:30 UTC = 00:30 WAT (next day).
        assert wat_day_key(datetime(2026, 12, 22, 22, 30, tzinfo=timezone.utc)) == "2026-12-22"
        assert wat_day_key(datetime(2026, 12, 22, 23, 30, tzinfo=timezone.utc)) == "2026-12-23"
        assert wat_day_key(datetime(2026, 12, 31, 23, 0, tzinfo=timezone.utc)) == "2027-01-01"

    def test_disclaimer_helper(self):
        assert with_disclaimer("hello").endswith(DISCLAIMER)
        assert with_disclaimer("hello\n\n").count(DISCLAIMER) == 1

    def test_rate_limiter_sliding_window(self):
        now = [100.0]
        limiter = RateLimiter(3, 60.0, clock=lambda: now[0])
        assert limiter.check(1) == (True, 0.0)
        now[0] = 110.0
        assert limiter.check(1) == (True, 0.0)
        now[0] = 120.0
        assert limiter.check(1) == (True, 0.0)
        allowed, retry = limiter.check(1)
        assert allowed is False
        assert retry == pytest.approx(40.0)  # first hit at t=100 expires at t=160
        # other chats are unaffected
        assert limiter.check(2) == (True, 0.0)
        now[0] = 160.0
        assert limiter.check(1) == (True, 0.0)


# ---------------------------------------------------------------------------
# /start, /help, unknown commands, non-text updates
# ---------------------------------------------------------------------------


class TestBasics:
    def test_start_intro_free_tier_link_and_restart_note(self, env):
        reply = env.send("/start")
        assert "Prop-Firm Risk Guard" in reply
        assert "3 /size calculations per calendar day" in reply
        assert "unlimited /size calculations" in reply
        assert TEST_PRODUCT_URL in reply
        assert "/unlock <LICENSE_KEY>" in reply
        assert "No exchange API keys" in reply
        assert "restarts" in reply
        assert reply.endswith(DISCLAIMER)

    def test_help_lists_every_command(self, env):
        reply = env.send("/help")
        for token in ("/setup", "/size", "/pnl", "/resetday", "/status", "/unlock", "/help"):
            assert token in reply
        assert "0.0001" in reply
        assert "Not financial advice" in reply

    def test_unknown_command(self, env):
        reply = env.send("/frobnicate")
        assert "Unknown command /frobnicate" in reply
        assert "/help" in reply

    def test_non_command_private_chat_gets_hint(self, env):
        reply = env.send_update("hello there")
        assert "I only understand commands" in reply

    def test_group_non_command_and_bot_messages_are_ignored(self, env):
        assert env.send_update("hello", chat_type="group") == ""
        assert env.send_update("/help", is_bot=True) == ""
        assert env.send_update("", chat_id=CHAT_ID) == ""
        # Commands in groups still work.
        reply = env.send_update("/help", chat_id=-100123, chat_type="supergroup")
        assert "/setup" in reply
        assert env.telegram.messages[-1][0] == -100123

    def test_update_without_text_or_chat_is_ignored(self, env):
        import asyncio

        for update in (
            {"update_id": 1},
            {"update_id": 2, "message": {"chat": {"id": 1}, "from": {"is_bot": False}}},
            {"update_id": 3, "message": {"chat": {"id": 1}, "from": {"is_bot": False}, "photo": []}},
            {"update_id": 4, "callback_query": {"id": "x"}},
            "not-a-dict",
        ):
            asyncio.run(env.bot.handle_update(update))  # type: ignore[arg-type]
        # No non-text / non-message update triggered a reply.
        assert env.telegram.messages == []

    def test_bot_username_suffix_and_case_insensitive_commands(self, env):
        reply = env.send("/SETUP@MyRiskGuardBot 10000 1 500 1000 forex")
        assert "Setup saved" in reply
        reply = env.send("/Size@MyRiskGuardBot 1.0850 1.0835")
        assert "TRADE ALLOWED" in reply

    def test_every_reply_carries_the_disclaimer(self, env):
        commands = [
            "/start",
            "/help",
            "/size 1.0850 1.0835",
            "/setup 10000 1 500 1000 forex",
            "/setup bad",
            "/status",
            "/size 1.0850 1.0835",
            "/size bad stop",
            "/pnl -400",
            "/pnl nope",
            "/unlock INVALID",
            "/resetday",
            "/unknown",
        ]
        for command in commands:
            reply = env.send(command)
            assert reply.rstrip().endswith(DISCLAIMER), command
        # plain text in private chat too
        assert env.send("hi").rstrip().endswith(DISCLAIMER)


# ---------------------------------------------------------------------------
# /setup
# ---------------------------------------------------------------------------


class TestSetup:
    def test_acceptance_setup_then_forex_size(self, env):
        reply = env.send("/setup 10000 1 500 1000 forex")
        assert "Setup saved" in reply
        assert "Balance: $10,000.00" in reply
        assert "Risk per trade: 1% ($100.00 at current balance)" in reply
        assert "Daily loss limit: $500.00" in reply
        assert "Max drawdown limit: $1,000.00" in reply

        user = env.db.get_user(CHAT_ID)
        assert user is not None
        assert (user.daily_pnl, user.current_equity, user.peak_equity) == (0.0, 10000.0, 10000.0)
        assert user.mode == "forex" and user.step == pytest.approx(0.01)

        reply = env.send("/size 1.0850 1.0835")
        assert "TRADE ALLOWED" in reply
        assert "Mode: FOREX" in reply
        assert "Stop distance: 15 pips" in reply
        assert "Risk amount: $100.00 (1% of $10,000.00)" in reply
        assert "Pip value per lot: $10.00 | Pip size: 0.0001" in reply
        assert "Position size: 0.66 lots" in reply
        assert "rounded DOWN to 0.01" in reply
        assert "0.67 lots" not in reply
        assert "Remaining daily loss buffer: $500.00 of $500.00 (daily P/L: $0.00)" in reply
        assert "Remaining max drawdown buffer: $1,000.00 of $1,000.00" in reply
        assert "Free plan: 2 of 3 /size calculations left today" in reply

    def test_mode_is_optional_and_defaults_to_forex(self, env):
        reply = env.send("/setup 5000 2 250 500")
        assert "Setup saved" in reply
        assert "Mode: FOREX" in reply
        assert env.db.get_user(CHAT_ID).mode == "forex"

    def test_setup_errors_are_clear_and_do_not_save(self, tmp_path):
        env = make_harness(tmp_path, **FAST)
        cases = [
            ("/setup 10000 1 500", "not enough arguments"),
            ("/setup 10000 1 500 1000 forex 0.1 extra", "too many arguments"),
            ("/setup -100 1 500 1000 forex", "Balance must be greater than 0"),
            ("/setup 0 1 500 1000 forex", "Balance must be greater than 0"),
            ("/setup nan 1 500 1000 forex", "Balance must be a number"),
            ("/setup inf 1 500 1000 forex", "Balance must be a number"),
            ("/setup 10000 abc 500 1000 forex", "Risk % must be a number"),
            ("/setup 10000 nan 500 1000 forex", "Risk % must be a number"),
            ("/setup 10000 1e999 500 1000 forex", "Risk % must be a finite number"),
            ("/setup 10000 0 500 1000 forex", "Risk % must be greater than 0"),
            ("/setup 10000 150 500 1000 forex", "Risk % must be 100 or less"),
            ("/setup 10000 1 0 1000 forex", "Daily loss limit must be greater than 0"),
            ("/setup 10000 1 50000 1000 forex", "Daily loss limit ($50,000.00) cannot exceed the balance"),
            ("/setup 10000 1 500 0 forex", "Max drawdown must be greater than 0"),
            ("/setup 10000 1 500 50000 forex", "Max drawdown ($50,000.00) cannot exceed the balance"),
            ("/setup 10000 1 500 1000 stocks", "Mode must be 'forex' or 'crypto'"),
            ("/setup 10000 1 500 1000 forex 0.1", "crypto mode"),
            ("/setup 10000 1 500 1000 crypto 0", "Step size"),
            ("/setup 10000 1 500 1000 crypto -1", "Step size"),
            ("/setup 10000 1 500 1000 crypto 1e-9", "Step size must be at least"),
            ("/setup 10000 1 500 1000 crypto 0.123456789", "at most 8 decimal places"),
            ("/setup 1e13 1 500 1000 forex", "Balance is too large"),
        ]
        for command, expected in cases:
            reply = env.send(command)
            assert "Could not save setup:" in reply, command
            assert expected in reply, (command, reply)
            assert env.db.get_user(CHAT_ID) is None, command
        env.close()

    def test_crypto_setup_and_default_step(self, env):
        reply = env.send("/setup 10000 1 500 1000 crypto")
        assert "Mode: CRYPTO" in reply
        assert "step 0.000001" in reply
        reply = env.send("/size 50000 49000")
        assert "TRADE ALLOWED" in reply
        assert "Mode: CRYPTO/FUTURES" in reply
        assert "Stop distance: 1000 (price difference per unit)" in reply
        assert "Risk amount: $100.00 (1% of $10,000.00)" in reply
        assert "Position size: 0.100000 units" in reply
        assert "rounded DOWN to step 0.000001" in reply
        assert "Remaining daily loss buffer: $500.00 of $500.00" in reply

    def test_crypto_custom_step_rounds_down(self, env):
        env.send("/setup 10000 1 500 1000 crypto 0.01")
        reply = env.send("/size 50000 48500")
        assert "Position size: 0.06 units" in reply  # 0.0666... -> 0.06, not 0.07
        assert "rounded DOWN to step 0.01" in reply

    def test_setup_twice_resets_tracking_but_keeps_quota(self, env):
        env.send("/setup 10000 1 500 1000 forex")
        env.send("/size 1.0850 1.0835")
        env.send("/size 1.0850 1.0835")
        env.send("/pnl -300")
        assert env.db.get_user(CHAT_ID).daily_pnl == pytest.approx(-300)

        reply = env.send("/setup 5000 2 250 500")
        assert "Setup saved" in reply
        user = env.db.get_user(CHAT_ID)
        assert user.balance == 5000 and user.risk_pct == 2
        assert (user.daily_pnl, user.current_equity, user.peak_equity) == (0.0, 5000.0, 5000.0)

        day = wat_day_key(env.clock.now)
        assert env.db.get_usage(CHAT_ID, day) == 2  # quota is not reset by /setup
        reply = env.send("/size 1.0850 1.0835")  # 3rd and last free calculation
        assert "TRADE ALLOWED" in reply
        assert "Free plan: 0 of 3 /size calculations left today" in reply
        assert "Risk amount: $100.00 (2% of $5,000.00)" in reply
        assert "You've used all 3 free" in env.send("/size 1.0850 1.0835")


# ---------------------------------------------------------------------------
# /size validation, overrides and the risk guard
# ---------------------------------------------------------------------------


class TestSize:
    def test_size_requires_setup_first(self, env):
        reply = env.send("/size 1.0850 1.0835")
        assert "Run /setup first" in reply
        assert env.db.get_usage(CHAT_ID, wat_day_key(env.clock.now)) == 0

    def test_bad_size_inputs_do_not_consume_quota(self, tmp_path):
        env = make_harness(tmp_path, **FAST)
        env.send("/setup 10000 1 500 1000 forex")
        cases = [
            ("/size 1.0850", "Usage (forex)"),
            ("/size 1.0850 1.0835 10 0.0001 9", "Usage (forex)"),
            ("/size abc 1.0835", "Entry must be a number"),
            ("/size 1.0850 xyz", "Stop must be a number"),
            ("/size -1 1.0835", "Entry must be greater than 0"),
            ("/size 1.0850 1.0850", "Entry and stop must be different"),
            ("/size 1.0850 1.0835 0", "Pip value per lot must be greater than 0"),
            ("/size 1.0850 1.0835 10 0", "Pip size must be greater than 0"),
            ("/size 1.0850 1.0835 1e-300", "Calculated position size is too large"),
            ("/size nan 1.0835", "Entry must be a number"),
        ]
        for command, expected in cases:
            reply = env.send(command)
            assert expected in reply, (command, reply)
            if expected != "Usage (forex)":
                assert "Could not calculate position size:" in reply, command
        assert env.db.get_usage(CHAT_ID, wat_day_key(env.clock.now)) == 0
        # A valid call still has the full quota.
        assert "Free plan: 2 of 3" in env.send("/size 1.0850 1.0835")
        env.close()

    def test_forex_pip_value_and_pip_size_overrides(self, env):
        env.send("/setup 10000 1 500 1000 forex")
        reply = env.send("/size 1.0850 1.0835 20")
        assert "Pip value per lot: $20.00" in reply
        assert "Position size: 0.33 lots" in reply  # 100 / (15 * 20) = 0.3333
        reply = env.send("/size 1.0850 1.0835 10 0.0001")
        assert "Position size: 0.66 lots" in reply
        reply = env.send("/size 150.00 149.50 6.7 0.01")
        assert "Stop distance: 50 pips" in reply
        assert "Pip size: 0.01" in reply
        assert "Position size: 0.29 lots" in reply  # 100 / (50 * 6.7) = 0.2985

    def test_crypto_size_rejects_extra_args(self, env):
        env.send("/setup 10000 1 500 1000 crypto")
        reply = env.send("/size 50000 49000 0.01")
        assert "Usage (crypto)" in reply

    def test_absurd_crypto_inputs_are_rejected_cleanly_and_do_not_consume_quota(self, env):
        env.send("/setup 10000 1 500 1000 crypto")
        reply = env.send("/size 1e-300 2e-300")
        assert "Could not calculate position size: Calculated position size is too large." in reply
        assert env.db.get_usage(CHAT_ID, wat_day_key(env.clock.now)) == 0

    def test_blocked_when_risk_exceeds_remaining_daily_buffer(self, env):
        env.send("/setup 10000 1 500 1000 forex")
        warn = env.send("/pnl -450")
        assert "WARNING ALERT" in warn

        reply = env.send("/size 1.0850 1.0835")
        assert "TRADE BLOCKED" in reply
        assert "TRADE ALLOWED" not in reply
        assert "Risk amount $100.00 exceeds your remaining daily loss buffer of $50.00." in reply
        assert "Position size: NOT ISSUED (trade blocked)" in reply
        assert "0.66 lots" not in reply
        assert "Remaining daily loss buffer: $50.00 of $500.00 (daily P/L: -$450.00)" in reply
        # The calculation still counted against the free quota.
        assert "Free plan: 2 of 3 /size calculations left today" in reply

    def test_blocked_when_daily_limit_already_breached(self, env):
        env.send("/setup 10000 1 500 1000 forex")
        env.send("/pnl -500")
        reply = env.send("/size 1.0850 1.0835")
        assert "TRADE BLOCKED" in reply
        assert "Daily loss limit breached — stop trading today." in reply
        assert "Position size: NOT ISSUED (trade blocked)" in reply
        assert "Remaining daily loss buffer: $0.00 of $500.00" in reply

    def test_risk_equal_to_remaining_buffer_is_allowed(self, env):
        env.send("/setup 10000 1 150 1000 forex")
        env.send("/pnl -50")  # remaining daily buffer $100, risk is exactly $100
        reply = env.send("/size 1.0850 1.0835")
        assert "TRADE ALLOWED" in reply
        assert "Remaining daily loss buffer: $100.00 of $150.00 (daily P/L: -$50.00)" in reply

    def test_blocked_by_max_drawdown_room_and_breach(self, env):
        env.send("/setup 10000 1 1000 500 forex")
        env.send("/pnl -400")  # drawdown 400/500 = warning; daily 400/1000 = 40%
        reply = env.send("/size 1.0850 1.0835")
        # $100 risk fits the daily buffer ($600) but would breach the remaining $100? No: room is $100.
        assert "TRADE ALLOWED" in reply
        assert "Remaining max drawdown buffer: $100.00 of $500.00 (drawdown used: 80.0%)" in reply

        env.send("/pnl -150")  # drawdown 550 >= 500 -> breached; daily loss 550 < 1000
        reply = env.send("/size 1.0850 1.0835")
        assert "TRADE BLOCKED" in reply
        assert "Max drawdown limit breached — stop trading today." in reply
        assert "Remaining max drawdown buffer: $0.00 of $500.00 (drawdown used: 110.0%)" in reply
        assert "Remaining daily loss buffer: $450.00 of $1,000.00" in reply

    def test_blocked_by_insufficient_drawdown_room_only(self, env):
        env.send("/setup 10000 1 500 1000 forex")
        env.send("/pnl -900")  # daily breached + drawdown 900/1000
        env.send("/resetday")  # new day: daily buffer full, drawdown room only $100
        env.send("/pnl -50")  # daily buffer $450, drawdown $950 -> room $50
        reply = env.send("/size 1.0850 1.0835")
        assert "TRADE BLOCKED" in reply
        assert "Risk amount $100.00 exceeds your remaining max drawdown buffer of $50.00." in reply
        assert "Remaining daily loss buffer: $450.00 of $500.00" in reply

    def test_below_minimum_lot_is_never_rounded_up(self, env):
        env.send("/setup 100 1 50 100 forex")  # risk $1 on a 20 pip stop -> 0.005 lots
        reply = env.send("/size 1.1000 1.0980")
        assert "SIZE TOO SMALL" in reply
        assert "TRADE ALLOWED" not in reply
        assert "TRADE BLOCKED" not in reply
        assert "Stop distance: 20 pips" in reply
        assert "Position size: 0.00 lots" in reply
        assert "below the 0.01 lots minimum step" in reply
        assert "Do not round up" in reply


# ---------------------------------------------------------------------------
# Free tier limit (3/day, WAT calendar day) and upgrade prompt
# ---------------------------------------------------------------------------


class TestFreeTier:
    def test_fourth_size_call_gets_friendly_upgrade_message(self, env):
        env.send("/setup 10000 1 500 1000 forex")
        assert "Free plan: 2 of 3 /size calculations left today" in env.send("/size 1.0850 1.0835")
        assert "Free plan: 1 of 3 /size calculations left today" in env.send("/size 1.0850 1.0835")
        assert "Free plan: 0 of 3 /size calculations left today" in env.send("/size 1.0850 1.0835")

        reply = env.send("/size 1.0850 1.0835")
        assert "TRADE ALLOWED" not in reply
        assert "You've used all 3 free /size calculations for today" in reply
        assert "resets at midnight WAT" in reply
        assert TEST_PRODUCT_URL in reply
        assert "/unlock <LICENSE_KEY>" in reply
        assert "wiped on restarts/redeploys" in reply
        assert reply.rstrip().endswith(DISCLAIMER)

        # Further calls stay blocked and do not increment usage beyond the limit.
        again = env.send("/size 1.0850 1.0835")
        assert "You've used all 3 free /size calculations for today" in again
        assert env.db.get_usage(CHAT_ID, "2026-12-22") == 3

    def test_quota_resets_at_midnight_wat(self, tmp_path):
        clock = FakeClock(datetime(2026, 12, 22, 22, 30, tzinfo=timezone.utc))  # 23:30 WAT
        env = make_harness(tmp_path, clock=clock, **FAST)
        env.send("/setup 10000 1 500 1000 forex")
        for _ in range(3):
            assert "TRADE ALLOWED" in env.send("/size 1.0850 1.0835")
        assert "You've used all 3 free" in env.send("/size 1.0850 1.0835")
        assert env.db.get_usage(CHAT_ID, "2026-12-22") == 3

        clock.advance(minutes=30)  # 23:00 UTC = 00:00 WAT on 2026-12-23
        reply = env.send("/size 1.0850 1.0835")
        assert "TRADE ALLOWED" in reply
        assert "Free plan: 2 of 3 /size calculations left today" in reply
        assert env.db.get_usage(CHAT_ID, "2026-12-23") == 1
        env.close()

    def test_quota_is_per_chat(self, env):
        env.send("/setup 10000 1 500 1000 forex", chat_id=1)
        env.send("/setup 10000 1 500 1000 forex", chat_id=2)
        for _ in range(3):
            env.send("/size 1.0850 1.0835", chat_id=1)
        assert "You've used all 3 free" in env.send("/size 1.0850 1.0835", chat_id=1)
        assert "TRADE ALLOWED" in env.send("/size 1.0850 1.0835", chat_id=2)

    def test_missing_upgrade_link_is_handled_gracefully(self, tmp_path):
        env = make_harness(tmp_path, gumroad_product_permalink="", **FAST)
        env.send("/setup 10000 1 500 1000 forex")
        for _ in range(3):
            env.send("/size 1.0850 1.0835")
        reply = env.send("/size 1.0850 1.0835")
        assert "You've used all 3 free /size calculations" in reply
        assert "Subscription link is not configured on this deployment yet." in reply
        assert "https://" not in reply
        env.close()


# ---------------------------------------------------------------------------
# /pnl alerts
# ---------------------------------------------------------------------------


class TestPnl:
    def test_acceptance_80_percent_warning_then_100_percent_stop(self, env):
        env.send("/setup 10000 1 500 1000 forex")

        first = env.send("/pnl -400")
        assert "WARNING ALERT" in first
        assert "STOP ALERT" not in first
        assert "WARNING: Daily loss is at 80%+ of your daily loss limit — $400.00 of $500.00 used (80.0%)." in first
        assert "Remaining buffer: $100.00." in first
        assert "Logged P/L: -$400.00" in first
        assert "Daily P/L: -$400.00 (80.0% of the $500.00 daily loss limit used)" in first
        assert "Remaining daily buffer: $100.00" in first
        assert "Equity: $9,600.00 | Peak equity: $10,000.00" in first
        assert "Drawdown: $400.00 (4.00% of peak) — 40.0% of the $1,000.00 max drawdown limit" in first
        assert "Drawdown is at 80%+" not in first  # no drawdown alert: 400/1000 is only 40%
        assert env.db.get_user(CHAT_ID).daily_pnl == pytest.approx(-400.0)

        second = env.send("/pnl -100")
        assert "STOP ALERT" in second
        assert "STOP: Daily loss limit breached — stop trading today. Loss: $500.00 of $500.00 (100.0%)." in second
        assert "Logged P/L: -$100.00" in second
        assert "Daily P/L: -$500.00 (100.0% of the $500.00 daily loss limit used)" in second
        assert "Remaining daily buffer: $0.00" in second
        assert "Equity: $9,500.00 | Peak equity: $10,000.00" in second

        user = env.db.get_user(CHAT_ID)
        assert (user.daily_pnl, user.current_equity, user.peak_equity) == (-500.0, 9500.0, 10000.0)

    def test_profit_updates_peak_and_loss_from_peak_is_drawdown(self, env):
        env.send("/setup 10000 1 500 1000 forex")
        up = env.send("/pnl 300")
        assert "ALERT" not in up
        assert "Logged P/L: +$300.00" in up
        assert "Daily P/L: $300.00 (0.0% of the $500.00 daily loss limit used)" in up
        assert "Equity: $10,300.00 | Peak equity: $10,300.00" in up

        down = env.send("/pnl -200")
        assert "ALERT" not in down
        user = env.db.get_user(CHAT_ID)
        assert user.daily_pnl == pytest.approx(100.0)
        assert user.current_equity == pytest.approx(10100.0)
        assert user.peak_equity == pytest.approx(10300.0)
        assert "Drawdown: $200.00 (1.94% of peak) — 20.0% of the $1,000.00 max drawdown limit" in down

    def test_drawdown_warning_then_stop(self, env):
        env.send("/setup 10000 1 1000 500 forex")  # daily 1000, max drawdown 500
        first = env.send("/pnl -400")
        assert "WARNING ALERT" in first
        assert "WARNING: Drawdown is at 80%+ of your max drawdown — $400.00 of $500.00 (80.0%)." in first
        assert "Daily loss is at 80%" not in first

        second = env.send("/pnl -100")
        assert "STOP ALERT" in second
        assert "STOP: Max drawdown limit breached — stop trading and review your plan. Drawdown: $500.00 of $500.00 (100.0%)." in second
        assert "Daily loss limit breached" not in second  # daily loss is only 50% of its limit
        assert "Daily P/L: -$500.00 (50.0% of the $1,000.00 daily loss limit used)" in second

    def test_both_daily_warning_and_drawdown_warning(self, env):
        env.send("/setup 10000 1 500 500 forex")
        reply = env.send("/pnl -400")
        assert "WARNING ALERT" in reply
        assert "Daily loss is at 80%+" in reply
        assert "Drawdown is at 80%+" in reply
        assert "STOP" not in reply

    def test_pnl_input_validation(self, env):
        env.send("/setup 10000 1 500 1000 forex")
        for command, expected in [
            ("/pnl", "send exactly one amount"),
            ("/pnl -100 200", "send exactly one amount"),
            ("/pnl abc", "P/L amount must be a number"),
            ("/pnl nan", "P/L amount must be a number"),
            ("/pnl 0", "P/L amount must not be zero"),
            ("/pnl 1e14", "P/L amount is too large"),
        ]:
            reply = env.send(command)
            assert "Could not log P/L:" in reply, command
            assert expected in reply, (command, reply)
        user = env.db.get_user(CHAT_ID)
        assert (user.daily_pnl, user.current_equity, user.peak_equity) == (0.0, 10000.0, 10000.0)

    def test_pnl_requires_setup(self, env):
        assert "Run /setup first" in env.send("/pnl -50")


# ---------------------------------------------------------------------------
# /resetday
# ---------------------------------------------------------------------------


class TestResetDay:
    def test_resetday_restores_daily_buffer_and_keeps_drawdown(self, env):
        env.send("/setup 10000 1 500 1000 forex")
        env.send("/pnl -500")
        reply = env.send("/resetday")
        assert "daily P/L reset to $0.00" in reply
        assert "Daily loss buffer restored: $500.00." in reply
        assert "Max drawdown tracking is unchanged: drawdown $500.00 of $1,000.00 (50.0%)." in reply
        assert "Equity: $9,500.00 | Peak equity: $10,000.00" in reply

        user = env.db.get_user(CHAT_ID)
        assert user.daily_pnl == 0.0
        assert (user.current_equity, user.peak_equity) == (9500.0, 10000.0)

        size = env.send("/size 1.0850 1.0835")
        assert "TRADE ALLOWED" in size
        assert "Remaining daily loss buffer: $500.00 of $500.00 (daily P/L: $0.00)" in size
        assert "Remaining max drawdown buffer: $500.00 of $1,000.00 (drawdown used: 50.0%)" in size

    def test_resetday_does_not_clear_a_drawdown_breach(self, env):
        env.send("/setup 10000 1 1000 500 forex")
        env.send("/pnl -500")  # drawdown breached, daily limit not reached
        reply = env.send("/resetday")
        assert "max drawdown is still breached" in reply
        size = env.send("/size 1.0850 1.0835")
        assert "TRADE BLOCKED" in size
        assert "Max drawdown limit breached — stop trading today." in size
        assert "Remaining daily loss buffer: $1,000.00 of $1,000.00" in size
        assert "Remaining max drawdown buffer: $0.00 of $500.00 (drawdown used: 100.0%)" in size

    def test_resetday_requires_setup_and_no_args(self, env):
        assert "Run /setup first" in env.send("/resetday")
        env.send("/setup 10000 1 500 1000 forex")
        assert "Usage: /resetday" in env.send("/resetday now")


# ---------------------------------------------------------------------------
# /status
# ---------------------------------------------------------------------------


class TestStatus:
    def test_status_before_setup(self, env):
        reply = env.send("/status")
        assert "No account setup yet" in reply
        assert "Plan: FREE — 3 of 3 /size calculations left today" in reply
        assert TEST_PRODUCT_URL in reply

    def test_status_free_plan_fields(self, env):
        env.send("/setup 10000 1 500 1000 forex")
        env.send("/size 1.0850 1.0835")
        env.send("/pnl -400")
        reply = env.send("/status")
        assert "Mode: FOREX" in reply
        assert "Balance: $10,000.00 | Risk per trade: 1% ($100.00)" in reply
        assert "Daily loss limit: $500.00 | Daily P/L: -$400.00" in reply
        assert "Remaining daily buffer: $100.00" in reply
        assert "Equity: $9,600.00 | Peak equity: $10,000.00" in reply
        assert "Current drawdown: 4.00% of peak ($400.00; 40.0% of the $1,000.00 max drawdown limit)" in reply
        assert "Plan: FREE — 2 of 3 /size calculations left today (resets at midnight WAT, UTC+1)." in reply
        assert TEST_PRODUCT_URL in reply
        assert "/unlock <LICENSE_KEY>" in reply
        assert "ephemeral SQLite DB" in reply

    def test_status_shows_guardrail_alerts_when_limits_are_hit(self, env):
        env.send("/setup 10000 1 500 1000 forex")
        env.send("/pnl -400")
        warn = env.send("/status")
        assert "Guardrail alerts:" in warn
        assert "WARNING: Daily loss is at 80%+" in warn
        assert "STOP:" not in warn

        env.send("/pnl -100")
        stop = env.send("/status")
        assert "Guardrail alerts:" in stop
        assert "STOP: Daily loss limit breached — stop trading today." in stop

    def test_status_has_no_alert_section_when_healthy(self, env):
        env.send("/setup 10000 1 500 1000 forex")
        reply = env.send("/status")
        assert "Guardrail alerts" not in reply

    def test_status_paid_plan_fields(self, env):
        env.send("/setup 10000 1 500 1000 forex")
        env.gumroad.set_valid("VALID-TEST-KEY", "paid@example.com")
        env.send("/unlock VALID-TEST-KEY")
        reply = env.send("/status")
        assert "Plan: PAID — unlimited /size calculations. License active; last verified 2026-12-22 10:00 UTC." in reply
        assert "Re-verified with Gumroad at most every 24h" in reply
        assert "Plan: FREE" not in reply
        assert "VALID-TEST-KEY" not in reply

    def test_status_after_refund_shows_license_state(self, env):
        env.send("/setup 10000 1 500 1000 forex")
        env.gumroad.set_valid("VALID-TEST-KEY")
        env.send("/unlock VALID-TEST-KEY")
        env.clock.advance(hours=25)
        env.gumroad.set_result(
            "VALID-TEST-KEY",
            LicenseResult(False, "refunded", "This purchase was refunded."),
        )
        reply = env.send("/status")
        assert "Plan: FREE — 3 of 3 /size calculations left today" in reply
        assert "License on file: refunded (not active)." in reply
        assert "Your paid license is no longer active. This purchase was refunded." in reply
        assert "Plan: PAID" not in reply


# ---------------------------------------------------------------------------
# /unlock and scheduled re-verification
# ---------------------------------------------------------------------------


class TestUnlock:
    def test_acceptance_invalid_then_valid_unlock_unlocks_unlimited(self, tmp_path):
        env = make_harness(tmp_path, **FAST)
        env.send("/setup 10000 1 500 1000 forex")
        for _ in range(3):
            env.send("/size 1.0850 1.0835")
        assert "You've used all 3 free" in env.send("/size 1.0850 1.0835")

        invalid = env.send("/unlock INVALID")
        assert "License not activated." in invalid
        assert "The license key is invalid or does not match this product." in invalid
        assert env.db.get_license(CHAT_ID) is None
        assert "INVALID" not in invalid
        assert "VALID_TEST_KEY" not in "".join(text for _, text in env.telegram.messages)

        # Still free after the failed unlock.
        assert "You've used all 3 free" in env.send("/size 1.0850 1.0835")

        env.gumroad.set_valid("VALID_TEST_KEY", "paid@example.com")
        unlocked = env.send("/unlock VALID_TEST_KEY")
        assert "Paid plan unlocked" in unlocked
        assert "unlimited /size calculations" in unlocked
        assert "VALID_TEST_KEY" not in unlocked  # never echo the key back
        assert "re-run /unlock <LICENSE_KEY>" in unlocked

        licence = env.db.get_license(CHAT_ID)
        assert licence is not None and licence.is_active
        assert licence.license_key == "VALID_TEST_KEY"
        assert licence.email == "paid@example.com"
        assert licence.status == "active"
        assert licence.verified_at == "2026-12-22T10:00:00+00:00"
        assert env.gumroad.calls == ["INVALID", "VALID_TEST_KEY"]

        # Unlimited /size now, and the free quota is not consumed.
        for _ in range(5):
            reply = env.send("/size 1.0850 1.0835")
            assert "TRADE ALLOWED" in reply
            assert "Position size: 0.66 lots" in reply
            assert "Paid plan: unlimited /size calculations." in reply
            assert "Free plan" not in reply
        assert env.db.get_usage(CHAT_ID, "2026-12-22") == 3  # unchanged since the free calls
        status = env.send("/status")
        assert "Plan: PAID" in status
        assert env.gumroad.calls == ["INVALID", "VALID_TEST_KEY"]  # fresh license: no extra calls
        env.close()

    def test_unlock_usage_and_key_format_errors(self, env):
        assert "Send exactly one license key" in env.send("/unlock")
        assert "Send exactly one license key" in env.send("/unlock one two")
        bad = env.send("/unlock bad!key")
        assert "does not look like a Gumroad license key" in bad
        assert env.gumroad.calls == []
        assert env.db.get_license(CHAT_ID) is None

    @pytest.mark.parametrize(
        ("code", "message"),
        [
            ("refunded", "This purchase was refunded."),
            ("cancelled", "This subscription was cancelled."),
            ("ended", "This subscription has ended."),
            ("failed_payment", "The subscription payment failed."),
            ("product_mismatch", "This license key belongs to a different product."),
        ],
    )
    def test_unlock_definitive_rejections(self, env, code, message):
        env.gumroad.set_result("REJECTED-KEY", LicenseResult(False, code, message))
        reply = env.send("/unlock REJECTED-KEY")
        assert "License not activated." in reply
        assert message in reply
        assert env.db.get_license(CHAT_ID) is None

    def test_unlock_not_configured_and_transient_failures(self, env):
        env.gumroad.set_result("SOME-KEY", LicenseResult(False, "not_configured", "not configured"))
        reply = env.send("/unlock SOME-KEY")
        assert "not configured on this deployment" in reply
        assert "GUMROAD_PRODUCT_ID" in reply

        env.gumroad.set_result(
            "SOME-KEY", LicenseResult(False, "network_error", "Gumroad could not be reached.", retryable=True)
        )
        reply = env.send("/unlock SOME-KEY")
        assert "License not activated right now." in reply
        assert "Gumroad could not be reached." in reply
        assert env.db.get_license(CHAT_ID) is None

    def test_unlock_replaces_previous_key_and_keeps_free_usage(self, env):
        env.gumroad.set_valid("FIRST-KEY", "first@example.com")
        env.gumroad.set_valid("SECOND-KEY", "second@example.com")
        env.send("/setup 10000 1 500 1000 forex")
        env.send("/size 1.0850 1.0835")
        env.send("/unlock FIRST-KEY")
        assert env.db.get_license(CHAT_ID).license_key == "FIRST-KEY"
        env.send("/unlock SECOND-KEY")
        licence = env.db.get_license(CHAT_ID)
        assert licence.license_key == "SECOND-KEY" and licence.email == "second@example.com"
        assert env.db.get_usage(CHAT_ID, "2026-12-22") == 1

    @pytest.mark.parametrize("interval", ["monthly", "yearly"])
    def test_unlock_reports_recurring_membership_billing(self, env, interval):
        env.gumroad.set_subscription("SUB-KEY-1234", "member@example.com", interval)
        reply = env.send("/unlock SUB-KEY-1234")
        assert "Paid plan unlocked" in reply
        assert f"Gumroad billing: {interval} membership" in reply
        assert "Gumroad collects the recurring payments" in reply
        assert "one-time purchase" not in reply
        licence = env.db.get_license(CHAT_ID)
        assert licence.status == "active"
        assert licence.billing == interval

        status = env.send("/status")
        assert "Plan: PAID" in status
        assert f"Billing: recurring Gumroad membership (billed {interval})." in status
        assert "one-time" not in status

    def test_unlock_reports_one_time_purchase(self, env):
        env.gumroad.set_valid("ONE-TIME-KEY", "buyer@example.com")
        reply = env.send("/unlock ONE-TIME-KEY")
        assert "Paid plan unlocked" in reply
        assert "Gumroad billing: one-time purchase (not recurring)." in reply
        assert "check that you bought the membership product" in reply
        assert env.db.get_license(CHAT_ID).billing == "one_time"
        status = env.send("/status")
        assert "Billing: one-time Gumroad purchase (not recurring)." in status

    def test_unlock_subscription_without_interval(self, env):
        env.gumroad.set_result(
            "SUB-KEY-1234",
            LicenseResult(True, "ok", "License verified.", email="m@example.com", is_subscription=True),
        )
        reply = env.send("/unlock SUB-KEY-1234")
        assert "Gumroad billing: recurring membership" in reply
        assert env.db.get_license(CHAT_ID).billing == "subscription"
        status = env.send("/status")
        assert "Billing: recurring Gumroad membership (billing interval not reported)." in status


class TestLicenseReverification:
    def _unlocked(self, tmp_path, **overrides):
        env = make_harness(tmp_path, **{**FAST, **overrides})
        env.send("/setup 10000 1 500 1000 forex")
        env.gumroad.set_valid("VALID-TEST-KEY", "paid@example.com")
        env.send("/unlock VALID-TEST-KEY")
        assert len(env.gumroad.calls) == 1
        return env

    def test_fresh_license_is_cached_for_24h(self, tmp_path):
        env = self._unlocked(tmp_path)
        env.clock.advance(hours=23, minutes=59)
        reply = env.send("/size 1.0850 1.0835")
        assert "Paid plan: unlimited" in reply
        assert env.gumroad.calls == ["VALID-TEST-KEY"]
        env.close()

    def test_stale_license_reverified_on_next_command(self, tmp_path):
        env = self._unlocked(tmp_path)
        env.clock.advance(hours=24, minutes=1)
        reply = env.send("/size 1.0850 1.0835")
        assert "TRADE ALLOWED" in reply
        assert "Paid plan: unlimited /size calculations." in reply
        assert env.gumroad.calls == ["VALID-TEST-KEY", "VALID-TEST-KEY"]
        licence = env.db.get_license(CHAT_ID)
        assert licence.status == "active"
        assert licence.verified_at == "2026-12-23T10:01:00+00:00"  # refreshed

        # The refreshed timestamp restarts the 24h cache.
        env.clock.advance(hours=1)
        env.send("/size 1.0850 1.0835")
        assert len(env.gumroad.calls) == 2
        env.close()

    def test_stale_license_reverified_on_status(self, tmp_path):
        env = self._unlocked(tmp_path)
        env.clock.advance(hours=25)
        reply = env.send("/status")
        assert "Plan: PAID" in reply
        assert "last verified 2026-12-23 11:00 UTC" in reply
        assert env.gumroad.calls == ["VALID-TEST-KEY", "VALID-TEST-KEY"]
        env.close()

    @pytest.mark.parametrize(
        ("code", "message", "status"),
        [
            ("refunded", "This purchase was refunded.", "refunded"),
            ("cancelled", "This subscription was cancelled.", "cancelled"),
            ("ended", "This subscription has ended.", "cancelled"),
            ("invalid_key", "The license key is invalid or does not match this product.", "invalid"),
            ("product_mismatch", "This license key belongs to a different product.", "invalid"),
        ],
    )
    def test_definitive_rejection_downgrades_to_free(self, tmp_path, code, message, status):
        env = self._unlocked(tmp_path)
        env.clock.advance(hours=25)
        env.gumroad.set_result("VALID-TEST-KEY", LicenseResult(False, code, message))

        reply = env.send("/size 1.0850 1.0835")
        assert "TRADE ALLOWED" in reply
        assert "Your paid license is no longer active. " + message in reply
        assert "You are back on the FREE plan (3 /size calculations per day)." in reply
        assert "Free plan: 2 of 3 /size calculations left today" in reply  # counted as a free call

        licence = env.db.get_license(CHAT_ID)
        assert licence.status == status
        assert licence.last_event == f"reverify:{code}"

        env.clock.advance(minutes=1)
        status_reply = env.send("/status")
        assert "Plan: FREE" in status_reply
        assert f"License on file: {status} (not active)." in status_reply
        env.close()

    def test_downgrade_on_pnl_command_still_logs_pnl(self, tmp_path):
        env = self._unlocked(tmp_path)
        env.clock.advance(hours=25)
        env.gumroad.set_result("VALID-TEST-KEY", LicenseResult(False, "refunded", "This purchase was refunded."))
        reply = env.send("/pnl -50")
        assert "Your paid license is no longer active. This purchase was refunded." in reply
        assert "Logged P/L: -$50.00" in reply
        assert env.db.get_user(CHAT_ID).daily_pnl == pytest.approx(-50.0)
        assert env.db.get_license(CHAT_ID).status == "refunded"
        env.close()

    def test_transient_failure_keeps_access_and_retries_later(self, tmp_path):
        env = self._unlocked(tmp_path)
        env.clock.advance(hours=25)
        env.gumroad.set_result(
            "VALID-TEST-KEY", LicenseResult(False, "network_error", "Gumroad could not be reached.", retryable=True)
        )
        reply = env.send("/size 1.0850 1.0835")
        assert "TRADE ALLOWED" in reply
        assert "Paid plan: unlimited /size calculations." in reply
        licence = env.db.get_license(CHAT_ID)
        assert licence.status == "active"
        assert licence.verified_at == "2026-12-22T10:00:00+00:00"  # not refreshed
        assert len(env.gumroad.calls) == 2

        # Gumroad recovers: the next command retries because verified_at is still stale.
        env.gumroad.set_valid("VALID-TEST-KEY", "paid@example.com")
        env.clock.advance(minutes=1)
        reply = env.send("/size 1.0850 1.0835")
        assert "Paid plan: unlimited /size calculations." in reply
        assert len(env.gumroad.calls) == 3
        assert env.db.get_license(CHAT_ID).verified_at == "2026-12-23T11:01:00+00:00"
        env.close()

    def test_inactive_license_is_not_reverified_automatically(self, tmp_path):
        env = self._unlocked(tmp_path)
        env.clock.advance(hours=25)
        env.gumroad.set_result("VALID-TEST-KEY", LicenseResult(False, "refunded", "This purchase was refunded."))
        env.send("/status")  # downgrades
        calls_after_downgrade = len(env.gumroad.calls)
        assert calls_after_downgrade == 2

        env.clock.advance(hours=25)
        env.send("/status")
        env.send("/size 1.0850 1.0835")
        assert len(env.gumroad.calls) == calls_after_downgrade  # no repeated checks while inactive
        # Re-unlocking after renewal works again.
        env.gumroad.set_valid("VALID-TEST-KEY", "paid@example.com")
        reply = env.send("/unlock VALID-TEST-KEY")
        assert "Paid plan unlocked" in reply
        assert env.db.get_license(CHAT_ID).status == "active"
        env.close()


# ---------------------------------------------------------------------------
# Rate limiting and admin /setwebhook
# ---------------------------------------------------------------------------


class TestRateLimitAndAdmin:
    def test_more_than_10_commands_per_minute_is_rate_limited(self, env):
        for _ in range(10):
            assert "/help" in env.send("/help")
        limited = env.send("/help")
        assert "Rate limit reached: maximum 10 commands per minute." in limited
        assert "Try again in" in limited
        assert limited.rstrip().endswith(DISCLAIMER)
        assert len(env.telegram.messages) == 11

        env.clock.advance(seconds=30)
        assert "Try again in 30s." in env.send("/help")

        # Other chats are not affected by this chat's limit.
        assert "Rate limit reached" not in env.send("/help", chat_id=CHAT_ID + 1)

        env.clock.advance(seconds=31)  # first hit (t=0) expired at t=60
        assert "Rate limit reached" not in env.send("/help")

    def test_rate_limited_size_does_not_consume_quota(self, env):
        env.send("/setup 10000 1 500 1000 forex")
        for _ in range(8):
            env.send("/help")
        assert "TRADE ALLOWED" in env.send("/size 1.0850 1.0835")  # 10th command allowed
        reply = env.send("/size 1.0850 1.0835")  # 11th command rate-limited
        assert "Rate limit reached" in reply
        assert env.db.get_usage(CHAT_ID, "2026-12-22") == 1
        env.clock.advance(seconds=61)
        assert "Free plan: 1 of 3 /size calculations left today" in env.send("/size 1.0850 1.0835")

    def test_admin_setwebhook_command(self, tmp_path):
        env = make_harness(
            tmp_path,
            rate_limit_max_commands=100,
            admin_chat_id=999,
            telegram_bot_token="123456:FAKE-TOKEN",
            telegram_webhook_secret="hook-secret",
            render_external_url="https://riskguard.onrender.com/",
        )
        denied = env.send("/setwebhook", chat_id=CHAT_ID)
        assert denied.startswith("Admin only.")
        assert env.telegram.calls == []

        reply = env.send("/setwebhook", chat_id=999)
        assert "Telegram webhook set to https://riskguard.onrender.com/telegram/webhook" in reply
        assert env.telegram.calls == [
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
        assert "hook-secret" not in reply
        assert "FAKE-TOKEN" not in reply

        env.telegram.call_result = {"ok": False, "description": "Bad Request: bad webhook"}
        assert "Failed to set webhook: Bad Request: bad webhook" in env.send("/setwebhook", chat_id=999)

        env.telegram.call_result = None
        assert "Failed to set webhook: no response from Telegram" in env.send("/setwebhook", chat_id=999)
        env.close()

    def test_admin_setwebhook_requires_configuration(self, tmp_path):
        env = make_harness(tmp_path, admin_chat_id=999, rate_limit_max_commands=100)
        reply = env.send("/setwebhook", chat_id=999)
        assert "Cannot set webhook" in reply
        assert "RENDER_EXTERNAL_URL" in reply
        assert env.telegram.calls == []
        env.close()

    def test_setwebhook_without_admin_chat_id_is_always_denied(self, env):
        assert env.send("/setwebhook").startswith("Admin only.")
        assert env.telegram.calls == []


# ---------------------------------------------------------------------------
# Gumroad Ping events -> SQLite
# ---------------------------------------------------------------------------


class TestGumroadEvents:
    def _unlocked(self, env, key="VALID-TEST-KEY", email="paid@example.com"):
        env.send("/setup 10000 1 500 1000 forex")
        env.gumroad.set_valid(key, email)
        env.send("/unlock " + key)
        return env.db.get_license(CHAT_ID)

    def test_refund_event_revokes_license_matched_by_key(self, env):
        self._unlocked(env)
        result = env.bot.handle_gumroad_event(
            GumroadEvent(event="refund", license_key="valid-test-key", email="other@example.com"),
            trusted=True,
        )
        assert result == {"ok": True, "event": "refund", "matched": 1}
        licence = env.db.get_license(CHAT_ID)
        assert licence.status == "refunded"
        assert licence.last_event == "refund"
        assert licence.verified_at == "2026-12-22T10:00:00+00:00"  # historical verification kept

        reply = env.send("/status")
        assert "Plan: FREE" in reply
        assert "License on file: refunded (not active)." in reply

    def test_subscription_ended_event_revokes_by_email_case_insensitively(self, env):
        self._unlocked(env)
        result = env.bot.handle_gumroad_event(
            GumroadEvent(event="subscription_ended", license_key=None, email="PAID@EXAMPLE.COM"),
            trusted=True,
        )
        assert result["matched"] == 1
        licence = env.db.get_license(CHAT_ID)
        assert (licence.status, licence.last_event) == ("cancelled", "subscription_ended")

    def test_trusted_sale_event_reactivates_and_refreshes_verified_at(self, env):
        self._unlocked(env)
        env.bot.handle_gumroad_event(GumroadEvent(event="refund", license_key="VALID-TEST-KEY"), trusted=True)
        assert env.db.get_license(CHAT_ID).status == "refunded"

        env.clock.advance(hours=3)
        result = env.bot.handle_gumroad_event(
            GumroadEvent(event="sale", license_key="VALID-TEST-KEY"), trusted=True
        )
        assert result["matched"] == 1
        licence = env.db.get_license(CHAT_ID)
        assert licence.status == "active"
        assert licence.verified_at == "2026-12-22T13:00:00+00:00"
        reply = env.send("/size 1.0850 1.0835")
        assert "Paid plan: unlimited /size calculations." in reply
        assert len(env.gumroad.calls) == 1  # no API re-check needed: trusted ping refreshed it

    def test_untrusted_sale_event_activates_pending_reverify(self, env):
        self._unlocked(env)
        env.bot.handle_gumroad_event(GumroadEvent(event="refund", license_key="VALID-TEST-KEY"), trusted=True)
        result = env.bot.handle_gumroad_event(
            GumroadEvent(event="sale", license_key="VALID-TEST-KEY"), trusted=False
        )
        assert result["matched"] == 1
        licence = env.db.get_license(CHAT_ID)
        assert licence.status == "active"
        assert licence.verified_at is None  # must be confirmed with Gumroad before paid access

        # Gumroad now says invalid -> downgraded; the pending activation never granted paid access.
        env.gumroad.set_result(
            "VALID-TEST-KEY", LicenseResult(False, "refunded", "This purchase was refunded.")
        )
        reply = env.send("/size 1.0850 1.0835")
        assert "Free plan: 2 of 3 /size calculations left today" in reply
        assert "This purchase was refunded." in reply
        assert len(env.gumroad.calls) == 2

    def test_untrusted_sale_event_verified_valid_on_next_use(self, env):
        self._unlocked(env)
        env.bot.handle_gumroad_event(GumroadEvent(event="refund", license_key="VALID-TEST-KEY"), trusted=True)
        env.bot.handle_gumroad_event(GumroadEvent(event="sale", license_key="VALID-TEST-KEY"), trusted=False)
        reply = env.send("/size 1.0850 1.0835")
        assert "Paid plan: unlimited /size calculations." in reply
        assert len(env.gumroad.calls) == 2
        licence = env.db.get_license(CHAT_ID)
        assert licence.status == "active"
        assert licence.verified_at == "2026-12-22T10:00:00+00:00"

    def test_pending_untrusted_activation_never_grants_access_during_outage(self, env):
        self._unlocked(env)
        env.bot.handle_gumroad_event(
            GumroadEvent(event="refund", license_key="VALID-TEST-KEY"), trusted=True
        )
        env.bot.handle_gumroad_event(
            GumroadEvent(event="sale", license_key="VALID-TEST-KEY"), trusted=False
        )
        assert env.db.get_license(CHAT_ID).status == "active"
        assert env.db.get_license(CHAT_ID).verified_at is None

        # Gumroad is unreachable: the pending activation must not unlock paid features.
        env.gumroad.set_result(
            "VALID-TEST-KEY",
            LicenseResult(False, "network_error", "Gumroad could not be reached. Please try again shortly.", retryable=True),
        )
        reply = env.send("/size 1.0850 1.0835")
        assert "TRADE ALLOWED" in reply
        assert "Free plan: 2 of 3 /size calculations left today" in reply
        assert "Your paid access is pending Gumroad verification" in reply
        assert "You remain on the FREE plan" in reply
        assert "Paid plan: unlimited" not in reply
        assert env.db.get_license(CHAT_ID).verified_at is None

        # Once Gumroad responds with a valid license, paid access is granted.
        env.gumroad.set_valid("VALID-TEST-KEY", "paid@example.com")
        reply = env.send("/size 1.0850 1.0835")
        assert "Paid plan: unlimited /size calculations." in reply
        assert "pending Gumroad verification" not in reply
        assert env.db.get_license(CHAT_ID).verified_at == "2026-12-22T10:00:00+00:00"

    def test_subscription_updated_events(self, env):
        self._unlocked(env)
        # Active subscription_updated (trusted) simply refreshes the active license.
        result = env.bot.handle_gumroad_event(
            GumroadEvent(event="subscription_updated", email="paid@example.com"), trusted=True
        )
        assert result == {"ok": True, "event": "subscription_updated", "matched": 1}
        assert env.db.get_license(CHAT_ID).status == "active"

        result = env.bot.handle_gumroad_event(
            GumroadEvent(event="subscription_ended", license_key="VALID-TEST-KEY"), trusted=False
        )
        assert result["matched"] == 1
        assert env.db.get_license(CHAT_ID).status == "cancelled"

    def test_cancellation_keeps_access_until_subscription_ends(self, env):
        self._unlocked(env)
        env.clock.advance(minutes=5)
        result = env.bot.handle_gumroad_event(
            GumroadEvent(
                event="cancellation",
                license_key="VALID-TEST-KEY",
                recurrence="monthly",
                billing="monthly",
            ),
            trusted=True,
        )
        assert result == {"ok": True, "event": "cancellation", "matched": 1}
        licence = env.db.get_license(CHAT_ID)
        assert licence.status == "active"
        assert licence.verified_at == "2026-12-22T10:00:00+00:00"  # untouched: access continues
        assert licence.last_event == "cancellation"

        # Still paid during the paid period. After the 24h TTL the API says valid.
        env.gumroad.set_subscription("VALID-TEST-KEY", "paid@example.com", "monthly")
        env.clock.advance(hours=25)
        reply = env.send("/size 1.0850 1.0835")
        assert "TRADE ALLOWED" in reply
        assert "Paid plan: unlimited /size calculations." in reply
        assert env.db.get_license(CHAT_ID).status == "active"

        # When Gumroad actually ends the membership, access is revoked.
        result = env.bot.handle_gumroad_event(
            GumroadEvent(
                event="subscription_ended",
                license_key="VALID-TEST-KEY",
                recurrence="monthly",
                billing="monthly",
            ),
            trusted=True,
        )
        assert result == {"ok": True, "event": "subscription_ended", "matched": 1}
        licence = env.db.get_license(CHAT_ID)
        assert (licence.status, licence.last_event) == ("cancelled", "subscription_ended")
        status = env.send("/status")
        assert "Plan: FREE" in status
        assert "License on file: cancelled (not active)." in status

    def test_cancelled_membership_downgraded_on_reverify_after_period_end(self, tmp_path):
        env = make_harness(tmp_path, **FAST)
        env.send("/setup 10000 1 500 1000 forex")
        env.gumroad.set_subscription("VALID-TEST-KEY", "paid@example.com", "yearly")
        env.send("/unlock VALID-TEST-KEY")
        env.bot.handle_gumroad_event(
            GumroadEvent(event="cancellation", license_key="VALID-TEST-KEY", recurrence="yearly"),
            trusted=True,
        )
        assert env.db.get_license(CHAT_ID).status == "active"

        # Later, Gumroad's verify API fills subscription_cancelled_at (end timestamp).
        env.clock.advance(hours=25)
        env.gumroad.set_result(
            "VALID-TEST-KEY",
            LicenseResult(False, "cancelled", "This subscription was cancelled."),
        )
        reply = env.send("/size 1.0850 1.0835")
        assert "Your paid license is no longer active. This subscription was cancelled." in reply
        assert "Free plan: 2 of 3 /size calculations left today" in reply
        assert env.db.get_license(CHAT_ID).status == "cancelled"
        env.close()

    def test_renewal_sale_event_keeps_paid_access_and_records_billing(self, env):
        self._unlocked(env)
        env.clock.advance(hours=25)
        result = env.bot.handle_gumroad_event(
            GumroadEvent(event="sale", license_key="VALID-TEST-KEY", recurrence="yearly", billing="yearly"),
            trusted=True,
        )
        assert result == {"ok": True, "event": "sale", "matched": 1}
        licence = env.db.get_license(CHAT_ID)
        assert licence.status == "active"
        assert licence.billing == "yearly"
        assert licence.verified_at == "2026-12-23T11:00:00+00:00"  # trusted renewal refreshes
        reply = env.send("/size 1.0850 1.0835")
        assert "Paid plan: unlimited /size calculations." in reply
        assert "Billing: recurring Gumroad membership (billed yearly)." in env.send("/status")

    def test_reverification_updates_billing_type(self, tmp_path):
        env = make_harness(tmp_path, **FAST)
        env.send("/setup 10000 1 500 1000 forex")
        env.gumroad.set_valid("VALID-TEST-KEY", "paid@example.com")  # initially seen as one-time
        env.send("/unlock VALID-TEST-KEY")
        assert env.db.get_license(CHAT_ID).billing == "one_time"

        env.gumroad.set_subscription("VALID-TEST-KEY", "paid@example.com", "yearly")
        env.clock.advance(hours=25)
        status = env.send("/status")
        assert "Plan: PAID" in status
        assert "Billing: recurring Gumroad membership (billed yearly)." in status
        assert env.db.get_license(CHAT_ID).billing == "yearly"
        env.close()

    def test_product_mismatch_and_unknown_events_are_ignored(self, env):
        self._unlocked(env)
        before = env.db.get_license(CHAT_ID)

        result = env.bot.handle_gumroad_event(
            GumroadEvent(event="sale", license_key="VALID-TEST-KEY", product_mismatch=True), trusted=True
        )
        assert result["matched"] == 0
        assert result["ignored"] == "product_mismatch"

        result = env.bot.handle_gumroad_event(
            GumroadEvent(event="unknown", license_key="VALID-TEST-KEY"), trusted=True
        )
        assert result["matched"] == 0 and result["ignored"] == "unknown_event"

        after = env.db.get_license(CHAT_ID)
        assert after.status == "active" and after.verified_at == before.verified_at

    def test_events_without_matching_identifier_do_nothing(self, env):
        self._unlocked(env)
        for event in (
            GumroadEvent(event="refund"),
            GumroadEvent(event="refund", license_key="UNKNOWN-KEY"),
            GumroadEvent(event="refund", email="nobody@example.com"),
        ):
            result = env.bot.handle_gumroad_event(event, trusted=True)
            assert result["matched"] == 0
        assert env.db.get_license(CHAT_ID).status == "active"

    def test_multiple_chats_sharing_an_email_are_all_updated(self, env):
        env.gumroad.set_valid("VALID-TEST-KEY", "shared@example.com")
        for chat_id in (1, 2, 3):
            env.send("/setup 10000 1 500 1000 forex", chat_id=chat_id)
            env.send("/unlock VALID-TEST-KEY", chat_id=chat_id)
        result = env.bot.handle_gumroad_event(
            GumroadEvent(event="refund", email="SHARED@example.com"), trusted=True
        )
        assert result["matched"] == 3
        for chat_id in (1, 2, 3):
            assert env.db.get_license(chat_id).status == "refunded"

    def test_webhook_events_are_audited(self, env):
        import sqlite3

        self._unlocked(env)
        env.bot.handle_gumroad_event(
            GumroadEvent(event="refund", license_key="VALID-TEST-KEY", is_test=True), trusted=True
        )
        env.close()
        conn = sqlite3.connect(env.settings.db_path)
        rows = conn.execute("SELECT event, matched, detail FROM webhook_events").fetchall()
        conn.close()
        assert rows == [("refund", 1, "refund (test)")]
