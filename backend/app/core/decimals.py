"""Rule 2: money, prices and quantities are Decimal, never float. This module
owns the one arithmetic context the whole system uses, so two runs of the same
input produce bit-identical output."""

from decimal import ROUND_DOWN, ROUND_HALF_EVEN, Context, Decimal, InvalidOperation, localcontext
from typing import Final

from app.core.constants import MAX_NUMERIC_CHARS

CTX: Final[Context] = Context(prec=34, rounding=ROUND_HALF_EVEN)

ZERO: Final[Decimal] = Decimal("0")
ONE: Final[Decimal] = Decimal("1")
TWO: Final[Decimal] = Decimal("2")
HUNDRED: Final[Decimal] = Decimal("100")
BPS: Final[Decimal] = Decimal("10000")


class NumericRefused(ValueError):
    """A value that must never be turned into a Decimal."""


def parse(raw: object, field: str = "value") -> Decimal:
    """The only entry point for untrusted numeric input. Refuses NaN, infinity,
    anything longer than MAX_NUMERIC_CHARS, and anything that is not a string
    or an int. Floats are refused on purpose."""
    if isinstance(raw, Decimal):
        value = raw
    elif isinstance(raw, int):
        value = Decimal(raw)
    elif isinstance(raw, str):
        text = raw.strip()
        if not text or len(text) > MAX_NUMERIC_CHARS:
            raise NumericRefused(f"{field}: length out of range")
        try:
            value = Decimal(text)
        except InvalidOperation as exc:
            raise NumericRefused(f"{field}: not a number: {text!r}") from exc
    else:
        raise NumericRefused(f"{field}: refusing {type(raw).__name__}")
    if not value.is_finite():
        raise NumericRefused(f"{field}: not finite")
    return value


def add(a: Decimal, b: Decimal) -> Decimal:
    with localcontext(CTX):
        return a + b


def mul(a: Decimal, b: Decimal) -> Decimal:
    with localcontext(CTX):
        return a * b


def div(a: Decimal, b: Decimal) -> Decimal:
    if b == ZERO:
        raise ZeroDivisionError("refusing to divide by zero")
    with localcontext(CTX):
        return a / b


def sqrt(a: Decimal) -> Decimal:
    if a < ZERO:
        raise NumericRefused("sqrt of a negative number")
    with localcontext(CTX):
        return a.sqrt()


def ln(a: Decimal) -> Decimal:
    if a <= ZERO:
        raise NumericRefused("ln of a non-positive number")
    with localcontext(CTX):
        return a.ln()


def quantize_down(value: Decimal, step: Decimal) -> Decimal:
    """Floor `value` to a multiple of `step`. Always rounds against the trader,
    so a quantised order can never exceed the requested size."""
    if step <= ZERO:
        raise NumericRefused("step must be positive")
    with localcontext(CTX):
        return (value // step) * step


def round_pct(value: Decimal, places: str = "0.01") -> Decimal:
    return value.quantize(Decimal(places), rounding=ROUND_DOWN)


def to_str(value: Decimal) -> str:
    """Plain decimal text, never scientific notation, so JSON and NUMERIC
    columns agree on the representation."""
    return format(value.normalize(), "f")
