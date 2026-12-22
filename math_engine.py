"""Pure, unit-testable risk, alert and position-sizing math.

Conventions (also documented in README):
* Money is in account currency (assumed USD-style, displayed with ``$``).
* Forex: 1 pip = 0.0001 price units by default, so 1.0850 -> 1.0835 is 15 pips.
  JPY-style or other pairs can pass ``pip_size=0.01`` (etc.) explicitly.
* Forex lots are rounded DOWN to ``lot_step`` (default 0.01). Never up.
* Crypto/futures quantity is rounded DOWN to ``step`` (default 0.000001).
* Drawdown is measured from peak equity: ``dd = peak_equity - current_equity``.
* Daily loss only counts losing days: ``abs(min(daily_pnl, 0))``.

All computations use :class:`decimal.Decimal` built from string
representations of the inputs so that "round down" never loses a step to
binary floating point noise (e.g. 0.29 * 100 == 28.999999999999996).
"""
from __future__ import annotations

import math
import re
from dataclasses import dataclass
from decimal import ROUND_DOWN, ROUND_HALF_UP, Decimal, InvalidOperation, localcontext
from enum import Enum

# ---------------------------------------------------------------------------
# Constants
# ---------------------------------------------------------------------------

MAX_MONEY = 1e12
MAX_PRICE = 1e12
MAX_RISK_PCT = 100.0
MAX_PIP_VALUE = 1e9
MAX_PIP_SIZE = 100.0
MIN_PIP_SIZE = 1e-8
MAX_CRYPTO_STEP = 1e6
MIN_CRYPTO_STEP = 1e-8
# Sanity cap on a raw position size (lots or units). Anything larger comes from
# absurd inputs (e.g. a 1e-300 pip value) and would overflow display math.
MAX_POSITION_SIZE = 1e15

MODES = ("forex", "crypto")
FOREX_LOT_STEP = 0.01
CRYPTO_DEFAULT_STEP = 0.000001
DEFAULT_PIP_VALUE_PER_LOT = 10.0
DEFAULT_PIP_SIZE = 0.0001

ALERT_WARNING_THRESHOLD = 0.8
ALERT_STOP_THRESHOLD = 1.0

_NUMBER_RE = re.compile(r"^[+-]?(?:\d+(?:\.\d*)?|\.\d+)(?:[eE][+-]?\d+)?$")
_ECHO_RE = re.compile(r"[^\x20-\x7e]")


class InputError(ValueError):
    """User-facing validation error. The message is safe to show in Telegram."""


class AlertLevel(str, Enum):
    NONE = "none"
    WARNING = "warning"
    STOP = "stop"


# ---------------------------------------------------------------------------
# Parsing, formatting and validation helpers
# ---------------------------------------------------------------------------


def safe_echo(raw: object, limit: int = 24) -> str:
    """Return a short printable version of user input for error messages."""
    text = _ECHO_RE.sub("?", str(raw)).strip()
    if len(text) > limit:
        return text[:limit] + "..."
    return text


def parse_number(raw: str, label: str) -> float:
    """Parse a strict decimal/scientific-notation number from a command arg."""
    if raw is None:
        raise InputError(f"{label} is required.")
    text = str(raw).strip()
    if not text:
        raise InputError(f"{label} is required.")
    if len(text) > 64:
        raise InputError(f"{label} is too long to be a valid number.")
    if not _NUMBER_RE.match(text):
        raise InputError(f"{label} must be a number (got '{safe_echo(text)}').")
    try:
        value = float(text)
    except ValueError:  # pragma: no cover - regex already guards this
        raise InputError(f"{label} must be a number (got '{safe_echo(text)}').") from None
    if not math.isfinite(value):
        raise InputError(f"{label} must be a finite number (no NaN or infinity).")
    return value


def _require_finite(value: float, label: str) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise InputError(f"{label} must be a number.")
    number = float(value)
    if not math.isfinite(number):
        raise InputError(f"{label} must be a finite number (no NaN or infinity).")
    return number


def _require_range(value: float, label: str, *, minimum: float, maximum: float) -> float:
    number = _require_finite(value, label)
    if number <= minimum:
        raise InputError(f"{label} must be greater than {format_number(minimum)}.")
    if number > maximum:
        raise InputError(f"{label} is too large (maximum {format_number(maximum)}).")
    return number


def _dec(value: float | int | str) -> Decimal:
    return Decimal(str(value))


def _tol(scale: float) -> float:
    """Small tolerance so exact threshold values are not lost to float noise."""
    return max(1e-9, abs(scale) * 1e-12)


def format_money(value: float) -> str:
    """Format money as ``$1,234.56`` / ``-$400.00``."""
    number = float(value)
    sign = "-" if number < 0 else ""
    return f"{sign}${abs(number):,.2f}"


def format_number(value: float, max_decimals: int = 8) -> str:
    """Format a non-money number without scientific notation or trailing zeros."""
    number = float(value)
    if number == 0:
        return "0"
    with localcontext() as ctx:
        ctx.prec = 80
        dec = Decimal(str(number)).quantize(
            Decimal(1).scaleb(-max_decimals), rounding=ROUND_HALF_UP
        )
        text = format(dec, "f")
    if "." in text:
        text = text.rstrip("0").rstrip(".")
    return text or "0"


def step_decimals(step: float) -> int:
    """Number of decimal places used to display a quantity rounded to ``step``."""
    dec = _dec(step).normalize()
    exponent = dec.as_tuple().exponent
    if not isinstance(exponent, int):  # pragma: no cover - step is validated finite
        return 0
    return max(0, -exponent)


def format_quantity(value: float, step: float) -> str:
    """Format lots/qty padded to the precision implied by ``step``."""
    decimals = min(step_decimals(step), 18)
    dec = Decimal(str(value))
    if not dec.is_finite():
        return str(value)
    with localcontext() as ctx:
        ctx.prec = max(80, abs(dec.adjusted()) + decimals + 10)
        dec = dec.quantize(Decimal(1).scaleb(-decimals), rounding=ROUND_DOWN)
        return format(dec, "f")


def _round_down(value: Decimal, step: Decimal) -> Decimal:
    with localcontext() as ctx:
        ctx.prec = 80
        units = (value / step).to_integral_value(rounding=ROUND_DOWN)
        return units * step


# ---------------------------------------------------------------------------
# Setup validation
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class SetupParams:
    balance: float
    risk_pct: float
    daily_loss_limit: float
    max_drawdown: float
    mode: str
    step: float


def validate_setup(
    balance: float,
    risk_pct: float,
    daily_loss_limit: float,
    max_drawdown: float,
    mode: str = "forex",
    step: float | None = None,
) -> SetupParams:
    """Validate ``/setup`` inputs. Raises :class:`InputError` on bad input."""
    mode_norm = (mode or "forex").strip().lower()
    if mode_norm not in MODES:
        raise InputError("Mode must be 'forex' or 'crypto'.")

    balance = _require_range(balance, "Balance", minimum=0.0, maximum=MAX_MONEY)
    risk_pct = _require_finite(risk_pct, "Risk %")
    if risk_pct <= 0:
        raise InputError("Risk % must be greater than 0.")
    if risk_pct > MAX_RISK_PCT:
        raise InputError(f"Risk % must be {format_number(MAX_RISK_PCT)} or less.")

    daily_loss_limit = _require_finite(daily_loss_limit, "Daily loss limit")
    if daily_loss_limit <= 0:
        raise InputError("Daily loss limit must be greater than 0.")
    if daily_loss_limit > balance + _tol(balance):
        raise InputError(
            f"Daily loss limit ({format_money(daily_loss_limit)}) cannot exceed the balance "
            f"({format_money(balance)})."
        )

    max_drawdown = _require_finite(max_drawdown, "Max drawdown")
    if max_drawdown <= 0:
        raise InputError("Max drawdown must be greater than 0.")
    if max_drawdown > balance + _tol(balance):
        raise InputError(
            f"Max drawdown ({format_money(max_drawdown)}) cannot exceed the balance "
            f"({format_money(balance)})."
        )

    if mode_norm == "forex":
        if step is not None:
            raise InputError(
                "A custom step is only supported in crypto mode (forex lots always round "
                "down to 0.01)."
            )
        final_step = FOREX_LOT_STEP
    else:
        if step is None:
            final_step = CRYPTO_DEFAULT_STEP
        else:
            step = _require_finite(step, "Step size")
            if step <= 0:
                raise InputError("Step size must be greater than 0.")
            if step < MIN_CRYPTO_STEP:
                raise InputError(
                    f"Step size must be at least {format_number(MIN_CRYPTO_STEP)} "
                    "(8 decimal places)."
                )
            if step > MAX_CRYPTO_STEP:
                raise InputError(
                    f"Step size is too large (maximum {format_number(MAX_CRYPTO_STEP)})."
                )
            if step_decimals(step) > 8:
                raise InputError("Step size can have at most 8 decimal places.")
            final_step = step

    return SetupParams(
        balance=balance,
        risk_pct=risk_pct,
        daily_loss_limit=daily_loss_limit,
        max_drawdown=max_drawdown,
        mode=mode_norm,
        step=final_step,
    )


def validate_pnl_amount(amount: float) -> float:
    """Validate a ``/pnl`` amount (non-zero, finite, not absurd)."""
    number = _require_finite(amount, "P/L amount")
    if abs(number) < 1e-9:
        raise InputError("P/L amount must not be zero.")
    if abs(number) > MAX_MONEY:
        raise InputError(f"P/L amount is too large (maximum {format_number(MAX_MONEY)}).")
    return number


# ---------------------------------------------------------------------------
# Position sizing
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class SizeResult:
    mode: str
    entry: float
    stop: float
    balance: float
    risk_pct: float
    risk_amount: float
    stop_distance: float
    stop_distance_unit: str  # "pips" for forex, "quote" for crypto
    raw_size: float
    size: float
    size_unit: str  # "lots" for forex, "units" for crypto
    step: float
    below_minimum: bool
    pip_value_per_lot: float | None = None
    pip_size: float | None = None


def _validate_prices(entry: float, stop: float) -> tuple[float, float]:
    entry = _require_range(entry, "Entry", minimum=0.0, maximum=MAX_PRICE)
    stop = _require_range(stop, "Stop", minimum=0.0, maximum=MAX_PRICE)
    if _dec(entry) == _dec(stop):
        raise InputError("Entry and stop must be different (stop distance is zero).")
    return entry, stop


def calculate_forex_size(
    balance: float,
    risk_pct: float,
    entry: float,
    stop: float,
    *,
    pip_value_per_lot: float = DEFAULT_PIP_VALUE_PER_LOT,
    pip_size: float = DEFAULT_PIP_SIZE,
    lot_step: float = FOREX_LOT_STEP,
) -> SizeResult:
    """Forex position size:

    ``risk_amount = balance * risk_pct / 100``
    ``stop_pips   = abs(entry - stop) / pip_size``
    ``lots        = risk_amount / (stop_pips * pip_value_per_lot)`` (rounded DOWN)
    """
    balance = _require_range(balance, "Balance", minimum=0.0, maximum=MAX_MONEY)
    risk_pct = _require_finite(risk_pct, "Risk %")
    if risk_pct <= 0 or risk_pct > MAX_RISK_PCT:
        raise InputError(f"Risk % must be greater than 0 and at most {format_number(MAX_RISK_PCT)}.")
    entry, stop = _validate_prices(entry, stop)

    pip_value_per_lot = _require_range(
        pip_value_per_lot, "Pip value per lot", minimum=0.0, maximum=MAX_PIP_VALUE
    )
    pip_size = _require_finite(pip_size, "Pip size")
    if pip_size <= 0:
        raise InputError("Pip size must be greater than 0.")
    if pip_size < MIN_PIP_SIZE:
        raise InputError(f"Pip size must be at least {format_number(MIN_PIP_SIZE)}.")
    if pip_size > MAX_PIP_SIZE:
        raise InputError(f"Pip size is too large (maximum {format_number(MAX_PIP_SIZE)}).")
    lot_step = _require_finite(lot_step, "Lot step")
    if lot_step <= 0 or lot_step > 1:
        raise InputError("Lot step must be greater than 0 and at most 1.")

    with localcontext() as ctx:
        ctx.prec = 80
        d_balance = _dec(balance)
        d_risk_pct = _dec(risk_pct)
        risk_amount = d_balance * d_risk_pct / Decimal(100)
        stop_pips = abs(_dec(entry) - _dec(stop)) / _dec(pip_size)
        raw_lots = risk_amount / (stop_pips * _dec(pip_value_per_lot))
        if raw_lots > Decimal(str(MAX_POSITION_SIZE)):
            raise InputError(
                "Calculated position size is too large. Check the pip value per lot, pip size "
                "and entry/stop distance."
            )
        step_dec = _dec(lot_step)
        lots = _round_down(raw_lots, step_dec)
        below_minimum = lots < step_dec or lots <= 0

        return SizeResult(
            mode="forex",
            entry=entry,
            stop=stop,
            balance=balance,
            risk_pct=risk_pct,
            risk_amount=float(risk_amount),
            stop_distance=float(stop_pips),
            stop_distance_unit="pips",
            raw_size=float(raw_lots),
            size=float(lots),
            size_unit="lots",
            step=float(step_dec),
            below_minimum=below_minimum,
            pip_value_per_lot=pip_value_per_lot,
            pip_size=pip_size,
        )


def calculate_crypto_size(
    balance: float,
    risk_pct: float,
    entry: float,
    stop: float,
    *,
    step: float = CRYPTO_DEFAULT_STEP,
) -> SizeResult:
    """Crypto/futures position size:

    ``risk_amount = balance * risk_pct / 100``
    ``qty         = risk_amount / abs(entry - stop)`` (rounded DOWN to ``step``)
    """
    balance = _require_range(balance, "Balance", minimum=0.0, maximum=MAX_MONEY)
    risk_pct = _require_finite(risk_pct, "Risk %")
    if risk_pct <= 0 or risk_pct > MAX_RISK_PCT:
        raise InputError(f"Risk % must be greater than 0 and at most {format_number(MAX_RISK_PCT)}.")
    entry, stop = _validate_prices(entry, stop)

    step = _require_finite(step, "Step size")
    if step <= 0:
        raise InputError("Step size must be greater than 0.")
    if step < MIN_CRYPTO_STEP:
        raise InputError(f"Step size must be at least {format_number(MIN_CRYPTO_STEP)}.")
    if step > MAX_CRYPTO_STEP:
        raise InputError(f"Step size is too large (maximum {format_number(MAX_CRYPTO_STEP)}).")

    with localcontext() as ctx:
        ctx.prec = 80
        d_balance = _dec(balance)
        d_risk_pct = _dec(risk_pct)
        risk_amount = d_balance * d_risk_pct / Decimal(100)
        stop_distance = abs(_dec(entry) - _dec(stop))
        raw_qty = risk_amount / stop_distance
        if raw_qty > Decimal(str(MAX_POSITION_SIZE)):
            raise InputError(
                "Calculated position size is too large. Check the entry/stop distance or use "
                "a larger step."
            )
        step_dec = _dec(step)
        qty = _round_down(raw_qty, step_dec)
        below_minimum = qty < step_dec or qty <= 0

        return SizeResult(
            mode="crypto",
            entry=entry,
            stop=stop,
            balance=balance,
            risk_pct=risk_pct,
            risk_amount=float(risk_amount),
            stop_distance=float(stop_distance),
            stop_distance_unit="quote",
            raw_size=float(raw_qty),
            size=float(qty),
            size_unit="units",
            step=float(step_dec),
            below_minimum=below_minimum,
        )


# ---------------------------------------------------------------------------
# Daily loss, equity and drawdown
# ---------------------------------------------------------------------------


def daily_loss(daily_pnl: float) -> float:
    """Loss counted against the daily limit: ``abs(min(daily_pnl, 0))``."""
    return abs(min(float(daily_pnl), 0.0))


def remaining_daily_loss(daily_loss_limit: float, daily_pnl: float) -> float:
    """Remaining daily loss buffer, never negative."""
    return max(0.0, float(daily_loss_limit) - daily_loss(daily_pnl))


def drawdown_amount(peak_equity: float, current_equity: float) -> float:
    """Peak-to-current equity drop in money, never negative."""
    return max(0.0, float(peak_equity) - float(current_equity))


def drawdown_pct(peak_equity: float, current_equity: float) -> float:
    """Peak-to-current drawdown as a percentage of peak equity."""
    peak = float(peak_equity)
    if peak <= 0:
        return 0.0
    return drawdown_amount(peak, current_equity) / peak * 100.0


def apply_pnl(
    daily_pnl: float,
    current_equity: float,
    peak_equity: float,
    amount: float,
) -> tuple[float, float, float]:
    """Return ``(new_daily_pnl, new_current_equity, new_peak_equity)``."""
    new_daily = float(_dec(daily_pnl) + _dec(amount))
    new_current = float(_dec(current_equity) + _dec(amount))
    new_peak = max(float(peak_equity), new_current)
    return new_daily, new_current, new_peak


# ---------------------------------------------------------------------------
# Alerts
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class AlertStatus:
    level: str  # "none" | "warning" | "stop"
    daily_alert: str  # "none" | "warning" | "stop"
    drawdown_alert: str  # "none" | "warning" | "stop"
    daily_loss_pct: float  # % of the daily loss limit used
    drawdown_limit_pct: float  # % of the max drawdown limit used
    messages: tuple[str, ...] = ()


def _level_for(loss: float, limit: float) -> AlertLevel:
    if limit <= 0:
        return AlertLevel.STOP
    tol = _tol(limit)
    if loss >= limit - tol:
        return AlertLevel.STOP
    if loss >= ALERT_WARNING_THRESHOLD * limit - tol:
        return AlertLevel.WARNING
    return AlertLevel.NONE


def evaluate_alerts(
    daily_pnl: float,
    daily_loss_limit: float,
    peak_equity: float,
    current_equity: float,
    max_drawdown: float,
) -> AlertStatus:
    """Evaluate 80% warning / 100% stop alerts for daily loss and drawdown."""
    loss = daily_loss(daily_pnl)
    dd = drawdown_amount(peak_equity, current_equity)
    remaining = remaining_daily_loss(daily_loss_limit, daily_pnl)
    daily_pct = (loss / daily_loss_limit * 100.0) if daily_loss_limit > 0 else 100.0
    dd_pct = (dd / max_drawdown * 100.0) if max_drawdown > 0 else 100.0

    daily_level = _level_for(loss, daily_loss_limit)
    dd_level = _level_for(dd, max_drawdown)

    stops: list[str] = []
    warnings: list[str] = []
    if daily_level is AlertLevel.STOP:
        stops.append(
            "STOP: Daily loss limit breached — stop trading today. "
            f"Loss: {format_money(loss)} of {format_money(daily_loss_limit)} ({daily_pct:.1f}%)."
        )
    elif daily_level is AlertLevel.WARNING:
        warnings.append(
            "WARNING: Daily loss is at 80%+ of your daily loss limit — "
            f"{format_money(loss)} of {format_money(daily_loss_limit)} used ({daily_pct:.1f}%). "
            f"Remaining buffer: {format_money(remaining)}. Consider reducing size or stopping for today."
        )

    if dd_level is AlertLevel.STOP:
        stops.append(
            "STOP: Max drawdown limit breached — stop trading and review your plan. "
            f"Drawdown: {format_money(dd)} of {format_money(max_drawdown)} ({dd_pct:.1f}%)."
        )
    elif dd_level is AlertLevel.WARNING:
        warnings.append(
            "WARNING: Drawdown is at 80%+ of your max drawdown — "
            f"{format_money(dd)} of {format_money(max_drawdown)} ({dd_pct:.1f}%)."
        )

    if stops:
        level = AlertLevel.STOP.value
    elif warnings:
        level = AlertLevel.WARNING.value
    else:
        level = AlertLevel.NONE.value

    return AlertStatus(
        level=level,
        daily_alert=daily_level.value,
        drawdown_alert=dd_level.value,
        daily_loss_pct=daily_pct,
        drawdown_limit_pct=dd_pct,
        messages=tuple(stops + warnings),
    )


# ---------------------------------------------------------------------------
# Trade risk guard
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class RiskDecision:
    allowed: bool
    reasons: tuple[str, ...]
    risk_amount: float
    daily_pnl: float
    daily_loss: float
    daily_loss_limit: float
    remaining_daily_loss: float
    daily_loss_pct: float
    daily_breached: bool
    drawdown: float
    max_drawdown: float
    remaining_drawdown: float
    drawdown_limit_pct: float
    drawdown_breached: bool


def _exceeds(a: float, b: float) -> bool:
    """``a > b`` with a tiny tolerance so equal amounts are not blocked."""
    return a - b > _tol(max(abs(a), abs(b)))


def evaluate_trade_risk(
    risk_amount: float,
    daily_pnl: float,
    daily_loss_limit: float,
    peak_equity: float,
    current_equity: float,
    max_drawdown: float,
) -> RiskDecision:
    """Decide whether a trade with ``risk_amount`` may be taken right now.

    The trade is BLOCKED when:
    * the daily loss limit is already breached, or
    * the max drawdown limit is already breached, or
    * ``risk_amount`` exceeds the remaining daily loss buffer, or
    * ``risk_amount`` exceeds the remaining max drawdown buffer.
    """
    risk_amount = _require_finite(risk_amount, "Risk amount")
    loss = daily_loss(daily_pnl)
    rem_daily = remaining_daily_loss(daily_loss_limit, daily_pnl)
    dd = drawdown_amount(peak_equity, current_equity)
    rem_dd = max(0.0, float(max_drawdown) - dd)

    daily_breached = loss >= float(daily_loss_limit) - _tol(daily_loss_limit)
    drawdown_breached = dd >= float(max_drawdown) - _tol(max_drawdown)

    reasons: list[str] = []
    if daily_breached:
        reasons.append("Daily loss limit breached — stop trading today.")
    if drawdown_breached:
        reasons.append("Max drawdown limit breached — stop trading today.")
    if not daily_breached and _exceeds(risk_amount, rem_daily):
        reasons.append(
            f"Risk amount {format_money(risk_amount)} exceeds your remaining daily loss "
            f"buffer of {format_money(rem_daily)}."
        )
    if not drawdown_breached and _exceeds(risk_amount, rem_dd):
        reasons.append(
            f"Risk amount {format_money(risk_amount)} exceeds your remaining max drawdown "
            f"buffer of {format_money(rem_dd)}."
        )

    daily_pct = (loss / daily_loss_limit * 100.0) if daily_loss_limit > 0 else 100.0
    dd_limit_pct = (dd / max_drawdown * 100.0) if max_drawdown > 0 else 100.0

    return RiskDecision(
        allowed=not reasons,
        reasons=tuple(reasons),
        risk_amount=risk_amount,
        daily_pnl=float(daily_pnl),
        daily_loss=loss,
        daily_loss_limit=float(daily_loss_limit),
        remaining_daily_loss=rem_daily,
        daily_loss_pct=daily_pct,
        daily_breached=daily_breached,
        drawdown=dd,
        max_drawdown=float(max_drawdown),
        remaining_drawdown=rem_dd,
        drawdown_limit_pct=dd_limit_pct,
        drawdown_breached=drawdown_breached,
    )
