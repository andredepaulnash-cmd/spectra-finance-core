"""Asset-class economics models — isolated, no real trading pathways.

Represent differences between products explicitly without changing
current strategy parameters or capital allocations.
The existing Kraken spot paper strategy remains unchanged.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from decimal import Decimal
from enum import Enum
from typing import Any, FrozenSet, Optional, Tuple

from .instrument import AssetClass


# ── Spot Economics ─────────────────────────────────────────────────────────

@dataclass(frozen=True, slots=True)
class SpotEconomics:
    """Economic model for spot instruments.

    Account for:
    - Quote-currency cash.
    - Base-asset quantity.
    - Trading fees.
    - Spread.
    - Slippage.
    - Settlement.
    """
    base_quantity: Decimal = Decimal("0")
    quote_quantity: Decimal = Decimal("0")  # Cash amount held
    fee_rate: Decimal = Decimal("0")        # Per-trade fee rate (percentage basis points)
    spread: Decimal = Decimal("0")          # Bid-ask spread in basis points
    slippage: Decimal = Decimal("0")        # Expected slippage in basis points
    settlement_currency: str = "USD"

    def compute_fee(self, gross_notional: Decimal) -> Decimal:
        """Compute trade fee in quote currency."""
        return gross_notional * self.fee_rate

    def compute_net_proceeds(self, gross_proceeds: Decimal) -> Decimal:
        """Compute net proceeds after fees and spread."""
        fees = self.compute_fee(gross_proceeds)
        return gross_proceeds - fees - self.spread - self.slippage

    def compute_net_cost(self, gross_cost: Decimal) -> Decimal:
        """Compute net cost including fees and spread."""
        return gross_cost + self.compute_fee(gross_cost) + self.spread + self.slippage


# ── Futures Economics ─────────────────────────────────────────────────────

@dataclass(frozen=True, slots=True)
class FuturesEconomics:
    """Economic model for futures instruments.

    Represent: contract multiplier, expiration, settlement,
    initial/maintenance margin (metadata only), mark-to-market,
    contract rollover, expiration handling.
    """
    contract_multiplier: Decimal = Decimal("1")
    expiration: str = ""
    settlement_currency: str = "USD"
    initial_margin_rate: Decimal = Decimal("0")  # Metadata only — not actual capital
    maintenance_margin_rate: Decimal = Decimal("0")  # Metadata only
    mark_to_market: bool = False
    rollover_month: Optional[str] = None

    def is_expired(self, current_date: str) -> bool:
        """Check if the contract has expired per current date."""
        if not self.expiration:
            return False
        # Simple date string comparison — "2025-12-31" >= "2025-01-01"
        return current_date >= self.expiration

    def contract_value(self, quantity: Decimal, mark_price: Decimal) -> Decimal:
        """Compute contract value = quantity * mark_price * multiplier."""
        return quantity * mark_price * self.contract_multiplier


# ── Perpetual Economics ───────────────────────────────────────────────────

@dataclass(frozen=True, slots=True)
class PerpetualEconomics:
    """Economic model for perpetual derivatives.

    Represent: funding rates, funding intervals,
    mark price, index price, liquidation-related metadata,
    contract multiplier.
    """
    funding_rate: Decimal = Decimal("0")  # Percentage per funding interval
    funding_interval: str = "8h"  # Typical interval (8h, 1h, 4h)
    mark_price: Decimal = Decimal("0")
    index_price: Decimal = Decimal("0")
    contract_multiplier: Decimal = Decimal("1")
    liquidation_threshold: Decimal = Decimal("0.9")  # 90% of mark = liquidation
    maintenance_margin_rate: Decimal = Decimal("0.05")  # 5% — metadata only

    def compute_funding_cost(self, notional: Decimal) -> Decimal:
        """Compute funding cost for a given notional."""
        return notional * (self.funding_rate / Decimal("100"))

    def is_liquidatable(self, mark_price: Decimal, position_price: Decimal) -> bool:
        """Check if position would be liquidated at given mark price."""
        if self.liquidation_price is None:
            return False
        return mark_price <= self.liquidation_price


# ── Equity Economics ──────────────────────────────────────────────────────

@dataclass(frozen=True, slots=True)
class EquityEconomics:
    """Economic model for equity instruments.

    Represent: trading sessions, corporate actions,
    dividends, splits, currency conversion,
    venue-specific lot sizes, trading halts.
    """
    trading_sessions: FrozenSet[str] = field(default_factory=frozenset)
    lot_size: int = 1  # Shares per lot
    dividend_yield: Decimal = Decimal("0")  # Annual dividend yield
    split_ratio: Optional[str] = None  # e.g., "2-for-1"
    currency_conversion: str = "USD"
    trading_halts: FrozenSet[str] = field(default_factory=frozenset)

    def has_halting(self, session: str) -> bool:
        """Check if this session has a trading halt."""
        return session in self.trading_halts


# ── Capital and Risk Boundaries ──────────────────────────────────────────

@dataclass(frozen=True, slots=True)
class CapitalRiskBoundaries:
    """Capital and risk boundaries — one authority, one capital.

    CapitalGovernor remains the sole authority for capital reservation,
    allocation, settlement, and release.

    The new architecture must not:
    - Create independent capital authorities per asset class.
    - Treat margin as additional equity.
    - Treat leverage as free capital.
    - Mix settlement currencies without explicit conversion.
    - Mix realized and counterfactual P&L.
    - Mix shadow PSSM capital with actual capital.
    - Allow unsupported instruments into the existing trading pipeline.
    """
    # Single capital authority
    single_authority: bool = True

    # Asset-class risk metadata (without changing strategy parameters)
    spot_risk: str = "standard"  # "standard", "high", "low"
    futures_risk: str = "standard"
    perpetual_risk: str = "standard"
    equity_risk: str = "standard"

    # The existing Kraken spot paper strategy remains unchanged
    strategy_unchanged: bool = True

    # PSSM counterfactual isolation
    pssm_isolation: bool = True  # Counterfactual results not mixed with realized P&L

    # No new margin, borrow, derivatives, or short execution pathways
    allow_margin: bool = False
    allow_short_selling: bool = False
    allow_leverage: bool = False

    # Explicit currency conversion required
    explicit_currency_conversion: bool = False

    # No mixing of realized and counterfactual P&L
    no_pnl_mixing: bool = True


# ── Ranking Compatibility ────────────────────────────────────────────────

@dataclass(frozen=True, slots=True)
class RankingCompatibility:
    """Ranking pipeline compatibility state.

    Extends the existing RankingPipeline architecture so that it can receive
    instrument-aware data without assuming every asset has identical indicators
    or economics.

    Uses feature availability states rather than invented values.

    Ranking produces:
    - Instrument eligibility.
    - Data sufficiency.
    - Capability sufficiency.
    - Opportunity economics.
    - Execution feasibility.
    - Risk metadata.
    - Explicit rejection reasons.
    """
    # Feature availability per asset class
    rsi_available: bool = True       # RSI meaningful for several asset classes
    funding_rate_available: bool = False  # Only for relevant derivatives
    borrow_availability: bool = False  # Only where supported
    equity_session_available: bool = True  # Must be explicit
    futures_expiration_available: bool = True  # Represented
    spot_market_data_no_derivatives_assumption: bool = True  # Spot doesn't inherit

    # Ranking output state
    instrument_eligibility: str = "eligible"  # "eligible", "ineligible", "conditional"
    data_sufficiency: str = "sufficient"  # "sufficient", "insufficient"
    capability_sufficiency: str = "sufficient"  # "sufficient", "insufficient"
    opportunity_economics: str = "unknown"  # Descriptive summary
    execution_feasibility: str = "unknown"  # Description
    risk_metadata: str = "standard"  # "standard", "high", "low"
    rejection_reasons: Tuple[str, ...] = field(default_factory=tuple)

    # ── Rejection composition ──────────────────────────────────────────

    def add_rejection_reason(self, reason: str) -> "RankingCompatibility":
        """Add a rejection reason and return new instance."""
        reasons = self.rejection_reasons + (reason,)
        return RankingCompatibility(
            rsi_available=self.rsi_available,
            funding_rate_available=self.funding_rate_available,
            borrow_availability=self.borrow_availability,
            equity_session_available=self.equity_session_available,
            futures_expiration_available=self.futures_expiration_available,
            spot_market_data_no_derivatives_assumption=self.spot_market_data_no_derivatives_assumption,
            instrument_eligibility=self.instrument_eligibility,
            data_sufficiency=self.data_sufficiency,
            capability_sufficiency=self.capability_sufficiency,
            opportunity_economics=self.opportunity_economics,
            execution_feasibility=self.execution_feasibility,
            risk_metadata=self.risk_metadata,
            rejection_reasons=reasons,
        )

    # ── Human-readable ──────────────────────────────────────────────────

    def __str__(self) -> str:
        reasons = ", ".join(self.rejection_reasons) if self.rejection_reasons else "none"
        return (f"RankingCompatibility(eligibility={self.instrument_eligibility}, "
                f"data={self.data_sufficiency}, capability={self.capability_sufficiency}, "
                f"risk={self.risk_metadata}, reasons=[{reasons}])")

    def __repr__(self) -> str:
        return f"RankingCompatibility(reasons={self.rejection_reasons})"


# ── Module Export ──────────────────────────────────────────────────────────

__all__ = [
    "SpotEconomics",
    "FuturesEconomics",
    "PerpetualEconomics",
    "EquityEconomics",
    "CapitalRiskBoundaries",
    "RankingCompatibility",
]

