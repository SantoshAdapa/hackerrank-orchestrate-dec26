"""Single presentation-rounding rule; authorization stays at exact precision."""

from decimal import Decimal, ROUND_HALF_EVEN, localcontext
from fractions import Fraction


def decimal(value):
    if isinstance(value, Decimal):
        return value
    if isinstance(value, Fraction):
        with localcontext() as ctx:
            ctx.prec = 60
            return Decimal(value.numerator) / Decimal(value.denominator)
    return Decimal(str(value))


def half_even(value, places=2):
    return decimal(value).quantize(Decimal(1).scaleb(-places), rounding=ROUND_HALF_EVEN)


def number(value, places=2):
    return None if value is None else float(half_even(value, places))


def text(value, places=2):
    return format(half_even(value, places), "f")
