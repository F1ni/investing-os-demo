"""Compare independently observed monetary totals using the existing rounding allowance."""

from decimal import Decimal, localcontext

ROUNDING_UNIT = Decimal("0.005")


def residual_within_rounding(reported, observed, count):
    with localcontext() as context:
        context.prec = 256
        residual = Decimal(reported) - sum((Decimal(value) for value in observed), Decimal(0))
        return residual, residual.copy_abs() <= ROUNDING_UNIT * (count + 1)
