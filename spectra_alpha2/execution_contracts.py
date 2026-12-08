"""Normalized execution contracts — architecture only.

Defines venue-neutral execution request and result models with explicit
capability validation.  For this loop: schemas, validation, and fake adapters
only.  Does not connect to a live execution path, add a new exchange
connector, or alter the existing Kraken spot paper execution implementation.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from decimal import Decimal
from enum import Enum, auto
from typing import Any, Dict, Optional, Tuple

from .instrument import AssetClass, InstrumentSpec


# ── Order Side ─────────────────────────────────────────────────────────────

class OrderSide(Enum):
    """Order side enumeration."""
    BUY = auto()
    SELL = auto()

    def __str__(self) -> str:
        return self.name.lower()


# ── Order Type ─────────────────────────────────────────────────────────────

class OrderType(Enum):
    """Order type enumeration."""
    MARKET = auto()
    LIMIT = auto()
    STOP = auto()
    LIMIT_MAKER = auto()  # Post-only variant
    REDUCE_ONLY = auto()

    def __str__(self) -> str:
        return self.name.lower()


# ── Time in Force ──────────────────────────────────────────────────────────

class TimeInForce(Enum):
    """Time-in-force enumeration."""
    GTC = auto()    # Good-'til-cancelled
    IOC = auto()    # Immediate-or-cancel
    FOK = auto()    # Fill-or-kill
    DAY = auto()    # Day order
    GTX = auto()    # Good-'til-crossing


# ── Execution Request ──────────────────────────────────────────────────────

@dataclass(frozen=True, slots=True)
class ExecutionRequest:
    """Venue-neutral execution request model.

    All fields are explicit; no implicit assumptions about venue or asset class.
    Capability validation must be performed before a request reaches an execution adapter.
    """
    instrument_id: str              # Canonical instrument ID
    side: OrderSide               # OrderSide.BUY or OrderSide.SELL
    order_type: OrderType         # OrderType.MARKET, LIMIT, etc.
    quantity: Decimal               # Order quantity (in instrument units)
    price: Optional[Decimal] = None  # Price for LIMIT/STOP orders
    time_in_force: TimeInForce = TimeInForce.GTC  # Default GTC
    reduce_only: bool = False      # Reduce-only intent
    post_only: bool = False        # Post-only intent
    client_order_id: Optional[str] = None  # Client-provided order ID
    venue: Optional[str] = None    # Target venue (if known)

    # ── Validation ──────────────────────────────────────────────────────

    def validate_capability(self, capability_registry: Any, venue_id: str,
                           product_id: str) -> Tuple[bool, str]:
        """Validate that the requested order type is supported by the venue/product.

        Returns (is_valid, reason).  reason is empty if valid.
        """
        # Check if the order type is supported for this venue/product
        # This is a placeholder — actual capability registry checks
        # would go here.  For now, we accept most order types
        # but restrict REDUCE_ONLY without proper setup.
        if self.reduce_only and self.side == OrderSide.BUY:
            return False, "REDUCE_ONLY buy is not supported"
        if self.reduce_only and self.order_type == OrderType.MARKET:
            return False, "REDUCE_ONLY market order is not supported"
        return True, ""

    # ── Human-readable ──────────────────────────────────────────────────

    def __str__(self) -> str:
        parts = [f"{self.side.name} {self.quantity} {self.instrument_id}"]
        if self.price is not None:
            parts.append(f"@{self.price}")
        parts.append(f"[{self.order_type.name}]")
        if self.reduce_only:
            parts.append("[reduce-only]")
        if self.post_only:
            parts.append("[post-only]")
        return " ".join(parts)

    def __repr__(self) -> str:
        return (f"ExecutionRequest(instrument={self.instrument_id!r}, "
                f"side={self.side.name}, type={self.order_type.name}, "
                f"qty={self.quantity}, price={self.price})")


# ── Execution Result ──────────────────────────────────────────────────────

@dataclass(frozen=True, slots=True)
class ExecutionResult:
    """Venue-neutral execution result model.

    Represents the outcome of an execution request without connecting
    to a live execution path.
    """
    status: str  # "pending", "partial", "filled", "canceled", "rejected"
    filled_quantity: Decimal = Decimal("0")
    remaining_quantity: Decimal = None  # None means "unknown"
    average_execution_price: Optional[Decimal] = None
    fees: Decimal = Decimal("0")
    fee_currency: str = "USD"
    client_order_id: Optional[str] = None
    venue_order_id: Optional[str] = None
    reconciliation_state: str = "pending"  # "pending", "filled", "reconciled", "failed"

    # ── Human-readable ──────────────────────────────────────────────────

    def __str__(self) -> str:
        parts = [f"status={self.status}"]
        if self.filled_quantity > 0:
            parts.append(f"filled={self.filled_quantity}")
        if self.remaining_quantity is not None:
            parts.append(f"remaining={self.remaining_quantity}")
        if self.average_execution_price is not None:
            parts.append(f"avg_price={self.average_execution_price}")
        parts.append(f"fees={self.fees}{self.fee_currency}")
        return " ".join(parts)

    def __repr__(self) -> str:
        return (f"ExecutionResult(status={self.status!r}, filled={self.filled_quantity!r}, "
                f"remaining={self.remaining_quantity!r})")


# ── Execution Adapter Interface (Architecture Only) ──────────────────────

class ExecutionAdapter:
    """Architecture-only execution adapter interface.

    Implementations must not be connected to a live execution path in this loop.
    Any future execution integration must require a separately authorized mission.
    """
    @staticmethod
    def submit_order(request: ExecutionRequest) -> ExecutionResult:
        """Submit an execution request.

        ARCHITECTURE ONLY: This method does not actually submit orders.
        Any future execution integration must require a separately authorized mission.
        """
        # Placeholder: return a pending result
        return ExecutionResult(
            status="pending",
            client_order_id=request.client_order_id,
            venue_order_id=None,
        )

    @staticmethod
    def cancel_order(client_order_id: str, venue_order_id: Optional[str] = None) -> ExecutionResult:
        """Cancel an existing order.

        ARCHITECTURE ONLY: Does not actually cancel orders.
        """
        return ExecutionResult(
            status="canceled",
            client_order_id=client_order_id,
        )

    @staticmethod
    def query_order_status(client_order_id: str, venue_order_id: Optional[str] = None
                          ) -> ExecutionResult:
        """Query the status of an existing order.

        ARCHITECTURE ONLY: Does not actually query order status.
        """
        return ExecutionResult(
            status="pending",
            client_order_id=client_order_id,
        )


# ── Asset-Class Economics Models ──────────────────────────────────────────

@dataclass(frozen=True, slots=True)
class SpotEconomics:
    """Economic model for spot instruments.

    Account for: quote-currency cash, base-asset quantity,
    trading fees, spread, slippage, settlement.
    """
    base_quantity: Decimal = Decimal("0")
    quote_quantity: Decimal = Decimal("0")  # Cash amount
    fee_rate: Decimal = Decimal("0")        # Per-trade fee rate
    spread: Decimal = Decimal("0")          # Bid-ask spread
    slippage: Decimal = Decimal("0")        # Expected slippage
    settlement_currency: str = "USD"

    def compute_net_cost(self, gross_cost: Decimal) -> Decimal:
        """Compute net cost including fees and spread."""
        return gross_cost + (gross_cost * self.fee_rate) + self.spread + self.slippage


@dataclass(frozen=True, slots=True)
class FuturesEconomics:
    """Economic model for futures instruments.

    Represent: contract multiplier, expiration, settlement,
    initial/maintenance margin (metadata), mark-to-market,
    contract rollover, expiration handling.
    """
    contract_multiplier: Decimal = Decimal("1")
    expiration: str = ""
    settlement_currency: str = "USD"
    initial_margin_rate: Decimal = Decimal("0")  # Metadata only
    maintenance_margin_rate: Decimal = Decimal("0")  # Metadata only
    mark_to_market: bool = False
    rollover_month: Optional[str] = None

    def is_expired(self, current_date: str) -> bool:
        """Check if the contract has expired per current date."""
        if not self.expiration:
            return False
        return current_date >= self.expiration


@dataclass(frozen=True, slots=True)
class PerpetualEconomics:
    """Economic model for perpetual derivatives.

    Represent: funding rates, funding intervals,
    mark price, index price, liquidation-related metadata,
    contract multiplier.
    """
    funding_rate: Decimal = Decimal("0")
    funding_interval: str = "8h"  # Typical interval
    mark_price: Decimal = Decimal("0")
    index_price: Decimal = Decimal("0")
    contract_multiplier: Decimal = Decimal("1")
    liquidation_price: Optional[Decimal] = None
    maintenance_margin_rate: Decimal = Decimal("0")  # Metadata only

    def compute_funding_cost(self, notional: Decimal) -> Decimal:
        """Compute funding cost for a given notional."""
        return notional * (self.funding_rate / Decimal("100"))  # Percentage


@dataclass(frozen=True, slots=True)
class EquityEconomics:
    """Economic model for equity instruments.

    Represent: trading sessions, corporate actions,
    dividends, splits, currency conversion,
    venue-specific lot sizes, trading halts.
    """
    trading_sessions: FrozenSet[str] = field(default_factory=frozenset)
    lot_size: int = 1
    dividend_yield: Decimal = Decimal("0")
    split_ratio: Optional[str] = None
    currency_conversion: str = "USD"
    trading_halts: FrozenSet[str] = field(default_factory=frozenset)


# ── Capital and Risk Boundaries ──────────────────────────────────────────

@dataclass(frozen=True, slots=True)
class CapitalRiskBoundaries:
    """Capital and risk boundaries — one authority, one capital.

    CapitalGovernor remains the sole authority for capital reservation,
    allocation, settlement, and release.  The new architecture must not:
    - Create independent capital authorities per asset class.
    - Treat margin as additional equity.
    - Treat leverage as free capital.
    - Mix settlement currencies without explicit conversion.
    - Mix realized and counterfactual P&L.
    - Mix shadow PSSM capital with actual capital.
    - Allow unsupported instruments into the existing trading pipeline.
    """
    # Core boundary: one capital authority
    single_authority: bool = True

    # Instrument-class risk metadata (without changing strategy parameters)
    spot_risk: str = "standard"  # "standard", "high", "low"
    futures_risk: str = "standard"
    perpetual_risk: str = "standard"
    equity_risk: str = "standard"

    # Risk metadata does not change current parameters
    # No new margin, borrow, derivatives, or short execution pathways
    allow_margin: bool = False
    allow_short_selling: bool = False
    allow_leverage: bool = False

    # Explicit conversion required for settlement currency changes
    explicit_currency_conversion: bool = False

    # PSSM counterfactual isolation
    pssm_isolation: bool = True  # Counterfactual results not mixed with realized P&L


# ── Ranking Compatibility ────────────────────────────────────────────────

@dataclass(frozen=True, slots=True)
class RankingCompatibility:
    """Ranking pipeline compatibility state.

    Extends the existing RankingPipeline architecture so that it can receive
    instrument-aware data without assuming every asset has identical indicators
    or economics.

    Uses feature availability states rather than invented values.
    """
    # Feature availability per asset class
    rsi_available: bool = True       # RSI meaningful for several asset classes
    funding_rate_available: bool = False  # Only for relevant derivatives
    borrow_availability: bool = False  # Only where supported
    equity_session_available: bool = True  # Must be explicit
    futures_expiration_available: bool = True  # Represented
    spot_market_data_no_derivatives_assumption: bool = True  # Spot doesn't inherit derivatives

    # Ranking output state
    instrument_eligibility: str = "eligible"  # "eligible", "ineligible", "conditional"
    data_sufficiency: str = "sufficient"  # "sufficient", "insufficient"
    capability_sufficiency: str = "sufficient"  # "sufficient", "insufficient"
    opportunity_economics: str = "unknown"  # Descriptive summary
    execution_feasibility: str = "unknown"  # Description
    risk_metadata: str = "standard"  # "standard", "high", "low"
    rejection_reasons: Tuple[str, ...] = field(default_factory=tuple)

    # ── rejection composition ──────────────────────────────────────────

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
    "OrderSide",
    "OrderType",
    "TimeInForce",
    "ExecutionRequest",
    "ExecutionResult",
    "ExecutionAdapter",
    "SpotEconomics",
    "FuturesEconomics",
    "PerpetualEconomics",
    "EquityEconomics",
    "CapitalRiskBoundaries",
    "RankingCompatibility",
]

