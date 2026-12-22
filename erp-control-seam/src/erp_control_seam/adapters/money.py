"""Exact money and quantities at the edge: text and JSON numbers in, integers out, or a refusal.

Nothing is rounded and nothing is guessed. An amount with more decimals than its currency has, a
currency this module does not know, a number written with a symbol, an exponent or a misplaced
thousands separator: each is refused with a code, so the caller can keep the row in scope as a
violation instead of fixing it quietly.

- `to_minor(amount, currency)`: major-unit decimal -> integer minor units, exact or refused.
- `quantity_e4(value)`: quantity -> integer ten-thousandths (the core's 4-decimal quantities).
- `price_e6(value)`: unit price -> integer millionths of the major unit, for prices finer than a cent.
- `parse_decimal_text(text)`: the only reader of numbers written as text.
"""

from __future__ import annotations

import re
from decimal import Context, Decimal, DivisionByZero, Inexact, InvalidOperation, Overflow, Rounded

# ISO 4217 minor units for the currencies a P2P ledger in the US, UK, Australia or New Zealand
# meets, plus the zero- and three-decimal ones that break a two-decimal assumption.
CURRENCY_EXPONENTS: dict[str, int] = {
    **dict.fromkeys(
        ("USD", "AUD", "NZD", "GBP", "EUR", "CAD", "CHF", "SGD", "HKD", "CNY", "INR", "MXN", "BRL", "ZAR"), 2
    ),
    **dict.fromkeys(("SEK", "NOK", "DKK", "PLN", "CZK", "ILS", "AED", "SAR", "PHP", "THB", "MYR", "IDR"), 2),
    **dict.fromkeys(("JPY", "KRW", "CLP", "ISK", "VND", "PYG", "UGX"), 0),
    **dict.fromkeys(("KWD", "BHD", "OMR", "JOD", "TND", "LYD", "IQD"), 3),
}
QUANTITY_DECIMALS = 4
PRICE_DECIMALS = 6
MAX_DIGITS = 17  # integer digits a scaled value may have: below SQLite's 64-bit integer ceiling
# Decimal's default context rounds to 28 digits without a word; this one refuses to round at all.
_EXACT = Context(prec=100, traps=[InvalidOperation, Overflow, DivisionByZero, Inexact, Rounded])

_NUMBER = re.compile(r"(?P<sign>-?)(?P<int>[0-9]{1,3}(?:,[0-9]{3})+|[0-9]+)(?:\.(?P<frac>[0-9]+))?")


class MoneyError(ValueError):
    """A number or currency that cannot be taken exactly; `code` says why."""

    def __init__(self, code: str, detail: str) -> None:
        super().__init__(f"{code}: {detail}")
        self.code = code
        self.detail = detail


def currency_exponent(currency: str) -> int:
    code = currency.strip().upper() if isinstance(currency, str) else ""
    if not code:
        raise MoneyError("CURRENCY_MISSING", "No currency code.")
    if code not in CURRENCY_EXPONENTS:
        raise MoneyError("CURRENCY_UNKNOWN", f"Currency {currency!r} has no known minor unit here.")
    return CURRENCY_EXPONENTS[code]


def parse_decimal_text(text: str) -> Decimal:
    """`-1,234.5600` -> Decimal('-1234.5600'). Thousands commas must sit every three digits; nothing else is read."""
    if not isinstance(text, str):
        raise MoneyError("NUMBER_NOT_TEXT", f"Expected text, got {type(text).__name__}.")
    match = _NUMBER.fullmatch(text.strip())
    if match is None:
        raise MoneyError("NUMBER_UNREADABLE", f"{text!r} is not a plain decimal number.")
    digits = match["int"].replace(",", "") + (f".{match['frac']}" if match["frac"] is not None else "")
    return Decimal(f"{match['sign']}{digits}")


def _as_decimal(value: object) -> Decimal:
    if isinstance(value, (bool, float)):
        raise MoneyError("FLOAT_REFUSED", f"{value!r}: a float cannot carry an exact amount.")
    if isinstance(value, Decimal):
        number = value
    elif isinstance(value, int):
        number = Decimal(value)
    elif isinstance(value, str):
        number = parse_decimal_text(value)
    else:
        raise MoneyError("NUMBER_UNREADABLE", f"{value!r} is not a number.")
    if not number.is_finite():
        raise MoneyError("NUMBER_NOT_FINITE", f"{value!r} is not a finite number.")
    return number


def _scaled(value: object, decimals: int, code: str) -> int:
    number = _as_decimal(value)
    if number and number.adjusted() + decimals > MAX_DIGITS:
        raise MoneyError("NUMBER_OUT_OF_RANGE", f"{value!r} is beyond what a ledger column holds.")
    try:
        scaled = number.scaleb(decimals, context=_EXACT)
    except ArithmeticError as too_long:  # more significant digits than any ledger field carries
        raise MoneyError("NUMBER_UNREADABLE", f"{value!r} has too many digits to take exactly.") from too_long
    exact = scaled.to_integral_value(context=_EXACT)
    if scaled != exact:
        raise MoneyError(code, f"{value!r} has more than {decimals} decimals; it is not rounded here.")
    return int(exact)


def to_minor(amount: object, currency: str) -> int:
    """Major units -> integer minor units of `currency`, exactly; more decimals than the currency has is refused."""
    return _scaled(amount, currency_exponent(currency), "AMOUNT_PRECISION_EXCEEDED")


def from_minor(amount_minor: int, currency: str) -> Decimal:
    if isinstance(amount_minor, bool) or not isinstance(amount_minor, int):
        raise MoneyError("MINOR_NOT_INTEGER", f"{amount_minor!r} is not an integer amount.")
    return Decimal(amount_minor).scaleb(-currency_exponent(currency), context=_EXACT)


def quantity_e4(value: object) -> int:
    return _scaled(value, QUANTITY_DECIMALS, "QUANTITY_PRECISION_EXCEEDED")


def price_e6(value: object) -> int:
    return _scaled(value, PRICE_DECIMALS, "PRICE_PRECISION_EXCEEDED")
