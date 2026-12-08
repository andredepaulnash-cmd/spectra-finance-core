"""Immutable-reference drawdown and fee-aware exit-threshold calculations."""
from __future__ import annotations

from decimal import Decimal

from .policy import SELL_FEE_RATE


def calculate_drawdown(reference_price: Decimal, current_price: Decimal) -> Decimal:
    """Calculate drawdown from the immutable initial-entry reference price."""
    for value, name in ((reference_price, "reference_price"), (current_price, "current_price")):
        if not isinstance(value, Decimal) or not value.is_finite() or value <= 0:
            raise ValueError(f"{name} must be a finite positive Decimal")
    return current_price / reference_price - Decimal("1")


def estimated_net_exit_value(quantity: Decimal, market_price: Decimal, *, sell_fee_rate: Decimal = SELL_FEE_RATE) -> Decimal:
    """Estimated net exit value for a confirmed remaining quantity.

    Uses a valid current market price and subtracts the applicable estimated
    exit fee. Entry fees are not deducted here; they belong in remaining cost
    basis.
    """
    for value, name in ((quantity, "quantity"), (market_price, "market_price"), (sell_fee_rate, "sell_fee_rate")):
        if not isinstance(value, Decimal) or not value.is_finite():
            raise ValueError(f"{name} must be a finite Decimal")
    if quantity <= 0 or market_price <= 0:
        raise ValueError("quantity and market_price must be positive")
    if sell_fee_rate < 0 or sell_fee_rate >= 1:
        raise ValueError("sell_fee_rate must be in [0, 1)")
    gross = quantity * market_price
    return gross - (gross * sell_fee_rate)


def net_return_pct_after_fees(
    *,
    remaining_quantity: Decimal,
    remaining_cost_basis: Decimal,
    market_price: Decimal,
    sell_fee_rate: Decimal = SELL_FEE_RATE,
) -> Decimal:
    """Net return percent for an independent lot.

    net_return_pct = (estimated_net_exit_value - remaining_cost_basis)
                     / remaining_cost_basis * 100
    """
    for value, name in ((remaining_quantity, "remaining_quantity"), (remaining_cost_basis, "remaining_cost_basis")):
        if not isinstance(value, Decimal) or not value.is_finite():
            raise ValueError(f"{name} must be a finite Decimal")
    if remaining_quantity <= 0:
        raise ValueError("remaining_quantity must be positive")
    if remaining_cost_basis <= 0:
        raise ValueError("remaining_cost_basis must be positive")
    net_value = estimated_net_exit_value(remaining_quantity, market_price, sell_fee_rate=sell_fee_rate)
    return (net_value - remaining_cost_basis) / remaining_cost_basis * Decimal("100")
