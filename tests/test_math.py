"""Unit tests for math_engine: sizing, rounding, daily loss and drawdown rules."""
from __future__ import annotations

import pytest

from math_engine import (
    CRYPTO_DEFAULT_STEP,
    DEFAULT_PIP_SIZE,
    DEFAULT_PIP_VALUE_PER_LOT,
    FOREX_LOT_STEP,
    InputError,
    apply_pnl,
    calculate_crypto_size,
    calculate_forex_size,
    daily_loss,
    drawdown_amount,
    drawdown_pct,
    evaluate_alerts,
    evaluate_trade_risk,
    format_money,
    format_number,
    format_quantity,
    parse_number,
    remaining_daily_loss,
    validate_pnl_amount,
    validate_setup,
)


# ---------------------------------------------------------------------------
# Forex sizing
# ---------------------------------------------------------------------------


class TestForexSizing:
    def test_acceptance_example_10000_1pct_15pips(self):
        result = calculate_forex_size(10000, 1, 1.0850, 1.0835)

        assert result.mode == "forex"
        assert result.stop_distance == pytest.approx(15.0)
        assert result.stop_distance_unit == "pips"
        assert result.risk_amount == pytest.approx(100.0)
        assert result.raw_size == pytest.approx(0.6666666667, abs=1e-9)
        assert result.size == pytest.approx(0.66)
        assert result.size_unit == "lots"
        assert result.step == pytest.approx(FOREX_LOT_STEP)
        assert result.below_minimum is False
        assert result.pip_value_per_lot == pytest.approx(DEFAULT_PIP_VALUE_PER_LOT)
        assert result.pip_size == pytest.approx(DEFAULT_PIP_SIZE)

    def test_pip_direction_does_not_matter(self):
        short = calculate_forex_size(10000, 1, 1.0835, 1.0850)
        assert short.stop_distance == pytest.approx(15.0)
        assert short.size == pytest.approx(0.66)

    @pytest.mark.parametrize(
        ("balance", "risk_pct", "entry", "stop", "expected_lots"),
        [
            # 100 / (30 * 10) = 0.3333 -> 0.33
            (10000, 1, 1.1000, 1.0970, 0.33),
            # 200 / (15 * 10) = 1.3333 -> 1.33
            (10000, 2, 1.0850, 1.0835, 1.33),
            # 10 / (10 * 10) = 0.1 exactly -> 0.10 (never 0.09)
            (1000, 1, 1.1000, 1.0990, 0.10),
        ],
    )
    def test_lots_always_round_down(self, balance, risk_pct, entry, stop, expected_lots):
        result = calculate_forex_size(balance, risk_pct, entry, stop)
        assert result.size == pytest.approx(expected_lots)
        assert result.size <= result.raw_size

    def test_float_noise_does_not_drop_a_cent_lot(self):
        # 29 / (10 * 10) == 0.29 exactly. A naive floor(0.29 * 100) gives 28 -> 0.28.
        result = calculate_forex_size(2900, 1, 1.1000, 1.0990)
        assert result.raw_size == pytest.approx(0.29)
        assert result.size == pytest.approx(0.29)

    def test_below_minimum_lot_is_flagged(self):
        # Risk $1 on a 20 pip stop: 1 / 200 = 0.005 lots -> rounds down to 0.00
        result = calculate_forex_size(100, 1, 1.1000, 1.0980)
        assert result.raw_size == pytest.approx(0.005)
        assert result.size == 0.0
        assert result.below_minimum is True

    def test_custom_pip_value_per_lot(self):
        result = calculate_forex_size(10000, 1, 1.0850, 1.0835, pip_value_per_lot=20)
        assert result.raw_size == pytest.approx(100 / (15 * 20))
        assert result.size == pytest.approx(0.33)
        assert result.pip_value_per_lot == pytest.approx(20)

    def test_jpy_style_pair_with_custom_pip_size_and_value(self):
        # USDJPY: 150.00 -> 149.50 with pip_size 0.01 = 50 pips, $6.70 per pip per lot
        result = calculate_forex_size(
            10000, 1, 150.00, 149.50, pip_value_per_lot=6.7, pip_size=0.01
        )
        assert result.stop_distance == pytest.approx(50.0)
        assert result.raw_size == pytest.approx(100 / (50 * 6.7))
        assert result.size == pytest.approx(0.29)
        assert result.pip_size == pytest.approx(0.01)

    def test_entry_equal_to_stop_is_rejected(self):
        with pytest.raises(InputError, match="different"):
            calculate_forex_size(10000, 1, 1.0850, 1.0850)

    @pytest.mark.parametrize("bad", [0, -1, float("nan"), float("inf"), float("-inf")])
    def test_non_finite_or_non_positive_prices_rejected(self, bad):
        with pytest.raises(InputError):
            calculate_forex_size(10000, 1, bad, 1.0835)

    def test_invalid_pip_value_and_pip_size_rejected(self):
        with pytest.raises(InputError):
            calculate_forex_size(10000, 1, 1.0850, 1.0835, pip_value_per_lot=0)
        with pytest.raises(InputError):
            calculate_forex_size(10000, 1, 1.0850, 1.0835, pip_value_per_lot=-10)
        with pytest.raises(InputError):
            calculate_forex_size(10000, 1, 1.0850, 1.0835, pip_size=0)

    def test_absurdly_small_pip_value_is_rejected_instead_of_crashing(self):
        # A 1e-300 pip value would imply an ~infinitely large lot size; reject it cleanly.
        with pytest.raises(InputError, match="too large"):
            calculate_forex_size(10000, 1, 1.0850, 1.0835, pip_value_per_lot=1e-300)


# ---------------------------------------------------------------------------
# Crypto sizing
# ---------------------------------------------------------------------------


class TestCryptoSizing:
    def test_default_step_six_decimals(self):
        result = calculate_crypto_size(10000, 1, 50000, 49000)
        assert result.mode == "crypto"
        assert result.stop_distance == pytest.approx(1000.0)
        assert result.risk_amount == pytest.approx(100.0)
        assert result.size == pytest.approx(0.1)
        assert result.size_unit == "units"
        assert result.step == pytest.approx(CRYPTO_DEFAULT_STEP)
        assert result.below_minimum is False
        assert format_quantity(result.size, result.step) == "0.100000"

    def test_rounds_down_to_six_decimals(self):
        # 100 / 1500 = 0.0666666... -> 0.066666 (never 0.066667)
        result = calculate_crypto_size(10000, 1, 50000, 48500)
        assert result.raw_size == pytest.approx(100 / 1500)
        assert result.size == pytest.approx(0.066666)
        assert format_quantity(result.size, result.step) == "0.066666"

    def test_short_position_uses_absolute_distance(self):
        result = calculate_crypto_size(10000, 1, 49000, 50000)
        assert result.stop_distance == pytest.approx(1000.0)
        assert result.size == pytest.approx(0.1)

    def test_user_step_rounds_down(self):
        # 100 / 1500 = 0.066666... with step 0.01 -> 0.06 (not 0.07)
        result = calculate_crypto_size(10000, 1, 50000, 48500, step=0.01)
        assert result.size == pytest.approx(0.06)
        assert format_quantity(result.size, result.step) == "0.06"

        # step 0.001 -> 0.066
        result = calculate_crypto_size(10000, 1, 50000, 48500, step=0.001)
        assert result.size == pytest.approx(0.066)

        # integer step (e.g. shares/contracts) -> 0
        result = calculate_crypto_size(10000, 1, 50000, 48500, step=1)
        assert result.size == 0.0
        assert result.below_minimum is True

    def test_below_minimum_step_is_flagged(self):
        # Risk $0.01 on a 20,000 move = 0.0000005 -> rounds to 0.000000
        result = calculate_crypto_size(100, 0.01, 50000, 30000)
        assert result.raw_size == pytest.approx(5e-7)
        assert result.size == 0.0
        assert result.below_minimum is True

    def test_entry_equal_to_stop_is_rejected(self):
        with pytest.raises(InputError, match="different"):
            calculate_crypto_size(10000, 1, 50000, 50000)

    @pytest.mark.parametrize("bad_step", [0, -0.01, 1e-9, 1e7, 0.000000001])
    def test_invalid_step_rejected(self, bad_step):
        with pytest.raises(InputError):
            calculate_crypto_size(10000, 1, 50000, 49000, step=bad_step)

    def test_absurdly_small_price_difference_is_rejected_instead_of_crashing(self):
        with pytest.raises(InputError, match="too large"):
            calculate_crypto_size(10000, 1, 1e-300, 2e-300)

    def test_oversized_quantity_is_rejected(self):
        # Risk $1e12 over a 1e-4 move would be 1e16 units: beyond the sanity cap.
        with pytest.raises(InputError, match="too large"):
            calculate_crypto_size(1e12, 100, 1e6, 1e6 - 1e-4)

    def test_quantity_at_the_cap_still_formats(self):
        result = calculate_crypto_size(100, 100, 1e-13, 2e-13)  # 100 / 1e-13 = 1e15 units
        assert result.raw_size == pytest.approx(1e15)
        assert result.size == pytest.approx(1e15)
        assert result.below_minimum is False
        assert format_quantity(result.size, result.step) == "1000000000000000.000000"


# ---------------------------------------------------------------------------
# Setup validation
# ---------------------------------------------------------------------------


class TestValidateSetup:
    def test_valid_forex_defaults(self):
        params = validate_setup(10000, 1, 500, 1000)
        assert params.mode == "forex"
        assert params.step == pytest.approx(0.01)
        assert (params.balance, params.risk_pct, params.daily_loss_limit, params.max_drawdown) == (
            10000.0,
            1.0,
            500.0,
            1000.0,
        )

    def test_valid_crypto_default_step(self):
        params = validate_setup(10000, 1, 500, 1000, " Crypto ")
        assert params.mode == "crypto"
        assert params.step == pytest.approx(0.000001)

    def test_valid_crypto_custom_step(self):
        params = validate_setup(10000, 1, 500, 1000, "crypto", 0.001)
        assert params.step == pytest.approx(0.001)

    @pytest.mark.parametrize(
        ("kwargs", "match"),
        [
            (dict(balance=0), "Balance"),
            (dict(balance=-100), "Balance"),
            (dict(balance=float("nan")), "finite"),
            (dict(balance=float("inf")), "finite"),
            (dict(balance=1e13), "too large"),
            (dict(risk_pct=0), "Risk %"),
            (dict(risk_pct=-1), "Risk %"),
            (dict(risk_pct=150), "Risk %"),
            (dict(risk_pct=float("nan")), "finite"),
            (dict(daily_loss_limit=0), "Daily loss limit"),
            (dict(daily_loss_limit=-5), "Daily loss limit"),
            (dict(daily_loss_limit=20000), "cannot exceed"),
            (dict(max_drawdown=0), "Max drawdown"),
            (dict(max_drawdown=-5), "Max drawdown"),
            (dict(max_drawdown=20000), "cannot exceed"),
            (dict(mode="stocks"), "forex.*crypto"),
            (dict(mode="crypto", step=0), "Step size"),
            (dict(mode="crypto", step=-1), "Step size"),
            (dict(mode="crypto", step=1e-9), "Step size"),
            (dict(mode="crypto", step=1e9), "Step size"),
            (dict(mode="crypto", step=0.123456789), "decimal places"),
        ],
    )
    def test_invalid_setup_rejected(self, kwargs, match):
        values = dict(balance=10000, risk_pct=1, daily_loss_limit=500, max_drawdown=1000, mode="forex", step=None)
        values.update(kwargs)
        with pytest.raises(InputError, match=match):
            validate_setup(
                values["balance"],
                values["risk_pct"],
                values["daily_loss_limit"],
                values["max_drawdown"],
                values["mode"],
                values["step"],
            )

    def test_step_not_allowed_for_forex(self):
        with pytest.raises(InputError, match="crypto mode"):
            validate_setup(10000, 1, 500, 1000, "forex", 0.1)


# ---------------------------------------------------------------------------
# Parsing, P/L validation and formatting
# ---------------------------------------------------------------------------


class TestParsingAndFormatting:
    @pytest.mark.parametrize(
        ("raw", "expected"),
        [
            ("10000", 10000.0),
            ("1.5", 1.5),
            ("+200", 200.0),
            ("-300.25", -300.25),
            (".5", 0.5),
            ("1e3", 1000.0),
            ("  42  ", 42.0),
        ],
    )
    def test_parse_number_accepts_valid(self, raw, expected):
        assert parse_number(raw, "Amount") == pytest.approx(expected)

    @pytest.mark.parametrize("raw", ["", "   ", "abc", "nan", "NaN", "inf", "-inf", "1_000", "0x10", "1,000", "1e999", "12abc"])
    def test_parse_number_rejects_invalid(self, raw):
        with pytest.raises(InputError):
            parse_number(raw, "Amount")

    def test_parse_number_error_mentions_label_and_is_single_line(self):
        with pytest.raises(InputError) as excinfo:
            parse_number("abc\ndef", "Entry")
        message = str(excinfo.value)
        assert message.startswith("Entry must be a number")
        assert "\n" not in message

    def test_pnl_amount_validation(self):
        assert validate_pnl_amount(-400) == pytest.approx(-400)
        assert validate_pnl_amount(250.5) == pytest.approx(250.5)
        for bad in (0, 1e-12, float("nan"), float("inf"), 1e13, -1e13):
            with pytest.raises(InputError):
                validate_pnl_amount(bad)

    def test_money_formatting(self):
        assert format_money(10000) == "$10,000.00"
        assert format_money(-400) == "-$400.00"
        assert format_money(0) == "$0.00"
        assert format_money(1234.5) == "$1,234.50"
        assert format_money(0.005) == "$0.01"

    def test_number_and_quantity_formatting(self):
        assert format_number(1.0850, 10) == "1.085"
        assert format_number(50000.0) == "50000"
        assert format_quantity(0.66, 0.01) == "0.66"
        assert format_quantity(0.1, 0.000001) == "0.100000"
        assert format_quantity(0.0, 0.000001) == "0.000000"
        assert format_quantity(2.0, 1.0) == "2"


# ---------------------------------------------------------------------------
# Daily loss, equity and drawdown primitives
# ---------------------------------------------------------------------------


class TestAccountMath:
    def test_daily_loss_only_counts_negative_pnl(self):
        assert daily_loss(0) == 0
        assert daily_loss(350) == 0
        assert daily_loss(-1) == pytest.approx(1)
        assert daily_loss(-400) == pytest.approx(400)

    def test_remaining_daily_loss(self):
        assert remaining_daily_loss(500, 0) == pytest.approx(500)
        assert remaining_daily_loss(500, 300) == pytest.approx(500)  # profit does not add buffer
        assert remaining_daily_loss(500, -400) == pytest.approx(100)
        assert remaining_daily_loss(500, -500) == pytest.approx(0)
        assert remaining_daily_loss(500, -900) == pytest.approx(0)  # clamped, never negative

    def test_apply_pnl_tracks_peak_equity(self):
        daily, current, peak = apply_pnl(0, 10000, 10000, 250)
        assert (daily, current, peak) == (250, 10250, 10250)

        daily, current, peak = apply_pnl(daily, current, peak, -500)
        assert daily == pytest.approx(-250)
        assert current == pytest.approx(9750)
        assert peak == pytest.approx(10250)  # peak unchanged on a loss

        daily, current, peak = apply_pnl(daily, current, peak, 100)
        assert daily == pytest.approx(-150)
        assert current == pytest.approx(9850)
        assert peak == pytest.approx(10250)  # still below the old peak

    def test_drawdown_amount_and_percent(self):
        assert drawdown_amount(10000, 9600) == pytest.approx(400)
        assert drawdown_amount(10000, 10500) == 0  # above peak -> no drawdown
        assert drawdown_pct(10000, 9600) == pytest.approx(4.0)
        assert drawdown_pct(11000, 10500) == pytest.approx(500 / 11000 * 100)
        assert drawdown_pct(0, 0) == 0


# ---------------------------------------------------------------------------
# Alerts: 80% warning / 100% stop
# ---------------------------------------------------------------------------


class TestAlerts:
    def test_no_alert_below_80_percent(self):
        alerts = evaluate_alerts(-399.50, 500, 10000, 9600.50, 1000)
        assert alerts.level == "none"
        assert alerts.daily_alert == "none"
        assert alerts.drawdown_alert == "none"
        assert alerts.messages == ()
        assert alerts.daily_loss_pct == pytest.approx(79.9)

    def test_daily_loss_warning_at_exactly_80_percent(self):
        alerts = evaluate_alerts(-400, 500, 10000, 9600, 1000)
        assert alerts.level == "warning"
        assert alerts.daily_alert == "warning"
        assert alerts.drawdown_alert == "none"
        assert alerts.daily_loss_pct == pytest.approx(80.0)
        assert len(alerts.messages) == 1
        assert alerts.messages[0].startswith("WARNING: Daily loss is at 80%+")
        assert "$400.00" in alerts.messages[0] and "$500.00" in alerts.messages[0]
        assert "$100.00" in alerts.messages[0]

    def test_daily_loss_stop_at_exactly_100_percent(self):
        alerts = evaluate_alerts(-500, 500, 10000, 9500, 1000)
        assert alerts.level == "stop"
        assert alerts.daily_alert == "stop"
        assert alerts.messages[0].startswith("STOP: Daily loss limit breached — stop trading today.")
        assert "100.0%" in alerts.messages[0]

    def test_daily_loss_stop_when_limit_exceeded(self):
        alerts = evaluate_alerts(-650, 500, 10000, 9350, 1000)
        assert alerts.level == "stop"
        assert alerts.daily_alert == "stop"
        assert "130.0%" in alerts.messages[0]

    def test_profit_does_not_trigger_alerts(self):
        alerts = evaluate_alerts(800, 500, 10000, 10800, 1000)
        assert alerts.level == "none"
        assert alerts.daily_loss_pct == 0

    def test_two_step_pnl_sequence_400_then_100(self):
        # Acceptance flow: /pnl -400 -> 80% warning, then /pnl -100 -> 100% stop.
        daily, current, peak = 0.0, 10000.0, 10000.0

        daily, current, peak = apply_pnl(daily, current, peak, -400)
        first = evaluate_alerts(daily, 500, peak, current, 1000)
        assert first.level == "warning"
        assert first.daily_alert == "warning"
        assert "WARNING ALERT" not in first.messages[0]  # header added by the bot formatter
        assert "80%" in first.messages[0]

        daily, current, peak = apply_pnl(daily, current, peak, -100)
        second = evaluate_alerts(daily, 500, peak, current, 1000)
        assert second.level == "stop"
        assert second.daily_alert == "stop"
        assert any("Daily loss limit breached — stop trading today." in m for m in second.messages)

    def test_drawdown_warning_at_80_percent(self):
        # Daily limit 1000, max drawdown 500: a $400 loss is only 40% of daily but 80% of drawdown.
        alerts = evaluate_alerts(-400, 1000, 10000, 9600, 500)
        assert alerts.level == "warning"
        assert alerts.daily_alert == "none"
        assert alerts.drawdown_alert == "warning"
        assert alerts.drawdown_limit_pct == pytest.approx(80.0)
        assert len(alerts.messages) == 1
        assert alerts.messages[0].startswith("WARNING: Drawdown is at 80%+")
        assert "$400.00" in alerts.messages[0] and "$500.00" in alerts.messages[0]

    def test_drawdown_stop_at_100_percent(self):
        alerts = evaluate_alerts(-500, 1000, 10000, 9500, 500)
        assert alerts.level == "stop"
        assert alerts.daily_alert == "none"
        assert alerts.drawdown_alert == "stop"
        assert alerts.messages[0].startswith("STOP: Max drawdown limit breached")
        assert "100.0%" in alerts.messages[0]

    def test_drawdown_is_measured_from_peak_not_initial_balance(self):
        # Equity rises to 11,000 (new peak), then falls to 10,500: drawdown is 500 from the peak.
        daily, current, peak = apply_pnl(0, 10000, 10000, 1000)
        assert peak == pytest.approx(11000)
        daily, current, peak = apply_pnl(daily, current, peak, -500)
        alerts = evaluate_alerts(daily, 2000, peak, current, 500)
        assert alerts.level == "stop"
        assert alerts.drawdown_alert == "stop"
        assert alerts.daily_alert == "none"

    def test_drawdown_breach_persists_after_daily_reset(self):
        # Day 1: -500 (drawdown breached). Day 2: daily_pnl reset to 0, drawdown still 100%.
        alerts = evaluate_alerts(0, 500, 10000, 9500, 500)
        assert alerts.level == "stop"
        assert alerts.daily_alert == "none"
        assert alerts.drawdown_alert == "stop"

    def test_stop_messages_come_before_warnings(self):
        # Daily loss 100% (limit 500) and max drawdown 80% (limit 500) simultaneously.
        alerts = evaluate_alerts(-500, 500, 10000, 9500, 625)
        assert alerts.level == "stop"
        assert alerts.daily_alert == "stop"
        assert alerts.drawdown_alert == "warning"
        assert len(alerts.messages) == 2
        assert alerts.messages[0].startswith("STOP:")
        assert alerts.messages[1].startswith("WARNING:")

    def test_both_warnings_together(self):
        alerts = evaluate_alerts(-400, 500, 10000, 9600, 500)
        assert alerts.level == "warning"
        assert alerts.daily_alert == "warning"
        assert alerts.drawdown_alert == "warning"
        assert all(m.startswith("WARNING:") for m in alerts.messages)

    def test_thresholds_hold_for_awkward_limits(self):
        # 80% of 333.33 is 266.664 -> 267.0 must be a warning; 266.0 must not.
        assert evaluate_alerts(-266.0, 333.33, 10000, 9734, 1000).daily_alert == "none"
        assert evaluate_alerts(-267.0, 333.33, 10000, 9733, 1000).daily_alert == "warning"
        assert evaluate_alerts(-333.33, 333.33, 10000, 9666.67, 1000).daily_alert == "stop"


# ---------------------------------------------------------------------------
# Trade risk guard
# ---------------------------------------------------------------------------


class TestTradeRiskGuard:
    def test_acceptance_example_is_allowed_with_full_buffer(self):
        decision = evaluate_trade_risk(100.0, 0, 500, 10000, 10000, 1000)
        assert decision.allowed is True
        assert decision.reasons == ()
        assert decision.remaining_daily_loss == pytest.approx(500.0)
        assert decision.remaining_drawdown == pytest.approx(1000.0)
        assert decision.daily_breached is False
        assert decision.drawdown_breached is False

    def test_blocked_when_risk_exceeds_remaining_daily_buffer(self):
        # Daily P/L -440 against a $500 limit leaves $60; risking $100 must be blocked.
        decision = evaluate_trade_risk(100.0, -440, 500, 10000, 9560, 1000)
        assert decision.allowed is False
        assert decision.remaining_daily_loss == pytest.approx(60.0)
        assert len(decision.reasons) == 1
        assert "Risk amount $100.00 exceeds your remaining daily loss buffer of $60.00." in decision.reasons[0]

    def test_risk_equal_to_remaining_buffer_is_allowed(self):
        decision = evaluate_trade_risk(60.0, -440, 500, 10000, 9560, 1000)
        assert decision.allowed is True

    def test_risk_one_cent_over_buffer_is_blocked(self):
        decision = evaluate_trade_risk(60.01, -440, 500, 10000, 9560, 1000)
        assert decision.allowed is False

    def test_profit_today_does_not_shrink_daily_buffer(self):
        decision = evaluate_trade_risk(500.0, 300, 500, 10000, 10300, 1000)
        assert decision.remaining_daily_loss == pytest.approx(500.0)
        assert decision.allowed is True

    def test_blocked_when_daily_loss_limit_already_breached(self):
        decision = evaluate_trade_risk(1.0, -500, 500, 10000, 9500, 1000)
        assert decision.allowed is False
        assert decision.daily_breached is True
        assert decision.remaining_daily_loss == 0.0
        assert "Daily loss limit breached — stop trading today." in decision.reasons

    def test_blocked_when_daily_loss_limit_breached_beyond_100_percent(self):
        decision = evaluate_trade_risk(0.01, -700, 500, 10000, 9300, 1000)
        assert decision.allowed is False
        assert decision.daily_breached is True
        assert "Daily loss limit breached — stop trading today." in decision.reasons

    def test_breached_daily_limit_blocks_even_tiny_risk_after_reset_day(self):
        # After /resetday daily_pnl is 0, so a new trade is allowed again unless drawdown is hit.
        fresh_day = evaluate_trade_risk(100.0, 0, 500, 10000, 9500, 1000)
        assert fresh_day.allowed is True
        assert fresh_day.drawdown == pytest.approx(500.0)

    def test_blocked_when_max_drawdown_already_breached_even_on_new_day(self):
        decision = evaluate_trade_risk(10.0, 0, 500, 10000, 9000, 1000)
        assert decision.allowed is False
        assert decision.drawdown_breached is True
        assert decision.remaining_drawdown == 0.0
        assert "Max drawdown limit breached — stop trading today." in decision.reasons
        # Daily buffer is still full, but drawdown blocks the trade.
        assert decision.remaining_daily_loss == pytest.approx(500.0)

    def test_blocked_when_risk_exceeds_remaining_drawdown_buffer(self):
        # New day: today's P/L is -100 (daily buffer $400 of $500), but cumulative drawdown is
        # $950 from the $10,000 peak (max drawdown $1,000) -> only $50 of drawdown room left.
        decision = evaluate_trade_risk(100.0, -100, 500, 10000, 9050, 1000)
        assert decision.allowed is False
        assert decision.remaining_daily_loss == pytest.approx(400.0)
        assert decision.remaining_drawdown == pytest.approx(50.0)
        assert len(decision.reasons) == 1
        assert "remaining max drawdown buffer of $50.00" in decision.reasons[0]

    def test_risk_equal_to_remaining_drawdown_buffer_is_allowed(self):
        decision = evaluate_trade_risk(50.0, -100, 500, 10000, 9050, 1000)
        assert decision.allowed is True

    def test_multiple_reasons_are_all_reported(self):
        # Daily limit 500 breached at -500, drawdown 1000 breached at the same time.
        decision = evaluate_trade_risk(25.0, -500, 500, 10000, 9000, 1000)
        assert decision.allowed is False
        assert len(decision.reasons) == 2

    def test_both_buffer_checks_can_fail_together(self):
        # Daily buffer $20 (limit $100, today -$80); drawdown room $30 (peak 10,000, equity 9,970,
        # max drawdown $60). A $50 risk breaches both buffers.
        decision = evaluate_trade_risk(50.0, -80, 100, 10000, 9970, 60)
        assert decision.allowed is False
        assert len(decision.reasons) == 2
        assert "daily loss buffer of $20.00" in decision.reasons[0]
        assert "max drawdown buffer of $30.00" in decision.reasons[1]
