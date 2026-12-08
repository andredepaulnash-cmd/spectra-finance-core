"""Canonical instrument model for Spectra Finance Alpha 2.0.

Defines the instrument metadata structure and validation for all asset classes.
This is architectural scaffolding only — no new execution pathways are activated.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from decimal import Decimal
from enum import Enum, auto
from typing import Any, Dict, FrozenSet, Optional, Tuple

# ── Asset Class Enum ───────────────────────────────────────────────────────

class AssetClass(Enum):
    CRYPTO_SPOT = "crypto_spot"
    EQUITY = "equity"
    FUTURES = "futures"
    PERPETUAL = "perpetual"
    OPTION = "option"
    MARGIN = "margin"
    SHORT_SELLING = "short_selling"

    def __str__(self) -> str:
        return self.value

    @classmethod
    def all_classes(cls) -> FrozenSet[str]:
        return frozenset(c.value for c in cls.__members__.values())

# ── Instrument Validation ───────────────────────────────────────────────────

class InstrumentValidationError(RuntimeError):
    """Raised when an instrument definition is incomplete or contradictory."""
    pass

# ── Canonical Instrument Model ─────────────────────────────────────────────

@dataclass(frozen=True, slots=True)
class InstrumentSpec:
    """Canonical specification for a financial instrument.

    This model can represent cryptocurrency spot, tokenized assets,
    equities, futures, perpetuals, options, and margin/short-selling
    capabilities.  Instances are immutable and comparison-ready.

    Important:  Two instruments with similar symbols are NOT assumed
    to be interchangeable.  Tokenized equities are NOT assumed to be
    ordinary shares.  Futures and perpetuals do NOT have equivalent
    economics.
    """
    # Canonical identification
    instrument_id: str              # Unique canonical identifier
    display_symbol: str             # Human-readable ticker symbol
    base_asset: str                 # Base asset (e.g., "BTC", "AAPL")
    quote_asset: str                # Quote asset (e.g., "USD", "EUR")

    # Product type
    asset_class: AssetClass         # AssetClass enum
    product_type: str               # Free-form description (e.g., "spot", "perpetual")

    # Venue and symbol
    venue: str                      # Exchange venue (e.g., "kraken_paper_trade")
    venue_symbol: str               # Venue-specific symbol

    # Contract specifications
    contract_multiplier: Optional[Decimal] = None  # For futures/perpetuals
    tick_size: Optional[Decimal] = None           # Minimum price movement
    quantity_increment: Optional[Decimal] = None  # Minimum order size step
    min_order_quantity: Optional[Decimal] = None  # Minimum order size
    min_notional: Optional[Decimal] = None      # Minimum notional value

    # Precision
    price_precision: int = 2          # Decimal places for price display
    quantity_precision: int = 2     # Decimal places for quantity display

    # Settlement and lifecycle
    settlement_currency: str = "USD"
    trading_sessions: FrozenSet[str] = field(default_factory=frozenset)  # e.g., {"24h", "09:30-16:00"}
    trading_status: str = "open"      # "open", "closed", "halt", "auction"
    expiration: Optional[str] = None  # Expiration date string (for futures/options)

    # Jurisdictional and provenance
    jurisdictional_eligibility: FrozenSet[str] = field(default_factory=frozenset)  # e.g., {"US", "EU"}
    data_source_provenance: str = "unknown"  # "kraken_public", "coinbase", etc.
    last_metadata_verification: str = "never"

    # Derived/conditional fields
    is_perpetual: bool = False
    is_futures: bool = False
    is_option: bool = False
    is_margin: bool = False
    is_shortable: bool = False

    # ── Validation ──────────────────────────────────────────────────────

    def validate(self) -> None:
        """Validate instrument spec; raises InstrumentValidationError if invalid."""

        # Required fields
        if not self.instrument_id:
            raise InstrumentValidationError("instrument_id is required")
        if not self.display_symbol:
            raise InstrumentValidationError("display_symbol is required")
        if not self.base_asset:
            raise InstrumentValidationError("base_asset is required")
        if not self.quote_asset:
            raise InstrumentValidationError("quote_asset is required")
        if not self.asset_class:
            raise InstrumentValidationError("asset_class is required")

        # Logical constraints
        if self.base_asset == self.quote_asset:
            raise InstrumentValidationError("base_asset and quote_asset must differ")

        # Precision non-negative
        if self.price_precision < 0:
            raise InstrumentValidationError("price_precision must be >= 0")
        if self.quantity_precision < 0:
            raise InstrumentValidationError("quantity_precision must be >= 0")

        # Tick size and quantity increment must be positive if set
        if self.tick_size is not None and self.tick_size <= 0:
            raise InstrumentValidationError("tick_size must be > 0 if set")
        if self.quantity_increment is not None and self.quantity_increment <= 0:
            raise InstrumentValidationError("quantity_increment must be > 0 if set")
        if self.min_order_quantity is not None and self.min_order_quantity <= 0:
            raise InstrumentValidationError("min_order_quantity must be > 0 if set")
        if self.min_notional is not None and self.min_notional <= 0:
            raise InstrumentValidationError("min_notional must be > 0 if set")

        # Asset-class consistency checks
        if self.asset_class == AssetClass.CRYPTO_SPOT:
            # Spot: no contract multiplier, no expiration
            if self.contract_multiplier is not None:
                raise InstrumentValidationError("CRYPTO_SPOT should not have contract_multiplier")
            if self.expiration is not None:
                raise InstrumentValidationError("CRYPTO_SPOT should not have expiration")

        if self.asset_class == AssetClass.FUTURES:
            # Futures: must have contract multiplier and expiration
            if self.contract_multiplier is None:
                raise InstrumentValidationError("FUTURES requires contract_multiplier")
            if not self.expiration:
                raise InstrumentValidationError("FUTURES requires expiration")

        if self.asset_class == AssetClass.PERPETUAL:
            # Perpetual: must have contract multiplier
            if self.contract_multiplier is None:
                raise InstrumentValidationError("PERPETUAL requires contract_multiplier")
            # Perpetuals don't have expiration but may have funding
            if self.is_perpetual:
                # Validate funding-related fields are reasonable
                pass

        if self.asset_class == AssetClass.OPTION:
            # Options: expiration is required
            if not self.expiration:
                raise InstrumentValidationError("OPTION requires expiration")

        # Venue symbol must differ from instrument_id
        if self.venue_symbol == self.instrument_id:
            raise InstrumentValidationError("venue_symbol must differ from instrument_id")

    # ── Convenience Properties ──────────────────────────────────────────

    @property
    def is_spot(self) -> bool:
        return self.asset_class == AssetClass.CRYPTO_SPOT

    @property
    def is_equity(self) -> bool:
        return self.asset_class == AssetClass.EQUITY

    @property
    def is_derivative(self) -> bool:
        return self.asset_class in {AssetClass.FUTURES, AssetClass.PERPETUAL, AssetClass.OPTION}

    @property
    def is_perpetual_or_futures(self) -> bool:
        return self.asset_class in {AssetClass.FUTURES, AssetClass.PERPETUAL}

    # ── Normalized Symbol ───────────────────────────────────────────────

    @property
    def normalized_symbol(self) -> str:
        """Return lowercase symbol with underscore normalization."""
        return self.display_symbol.lower().replace("/", "-")

    # ── Human-readable ──────────────────────────────────────────────────

    def __str__(self) -> str:
        parts = [f"{self.display_symbol}"]
        if self.contract_multiplier:
            parts.append(f"mult={self.contract_multiplier}")
        if self.expiration:
            parts.append(f"exp={self.expiration}")
        parts.append(f"[{self.asset_class}]")
        return " ".join(parts)

    def __repr__(self) -> str:
        return f"InstrumentSpec(id={self.instrument_id!r}, symbol={self.display_symbol!r}, class={self.asset_class!r})"


# ── Instrument Registry ─────────────────────────────────────────────────────

class InstrumentRegistry:
    """Registry of canonical instrument specifications.

    Provides lookup by various keys and ensures no duplicate registrations.
    All lookups are case-sensitive unless otherwise noted.
    """

    def __init__(self) -> None:
        self._by_id: Dict[str, InstrumentSpec] = {}
        self._by_symbol: Dict[str, InstrumentSpec] = {}
        self._by_asset_class: Dict[AssetClass, Tuple[InstrumentSpec, ...]] = {}
        self._total = 0

    def register(self, spec: InstrumentSpec) -> InstrumentSpec:
        """Register a new instrument specification.

        Raises InstrumentValidationError if the spec is invalid or a duplicate.
        """
        spec.validate()

        # Check for duplicate instrument_id
        if spec.instrument_id in self._by_id:
            raise InstrumentValidationError(
                f"Duplicate instrument_id: {spec.instrument_id}"
            )

        # Check for duplicate display_symbol (case-sensitive)
        if spec.display_symbol in self._by_symbol:
            raise InstrumentValidationError(
                f"Duplicate display_symbol: {spec.display_symbol}"
            )

        # Store
        self._by_id[spec.instrument_id] = spec
        self._by_symbol[spec.display_symbol] = spec

        # Index by asset class
        if spec.asset_class not in self._by_asset_class:
            self._by_asset_class[spec.asset_class] = ()
        # Replace tuple with new one including this spec
        current = self._by_asset_class[spec.asset_class]
        self._by_asset_class[spec.asset_class] = current + (spec,)

        self._total += 1
        return spec

    def unregister(self, instrument_id: str) -> None:
        """Unregister an instrument by ID."""
        spec = self._by_id.pop(instrument_id, None)
        if spec:
            # Remove from symbol map
            self._by_symbol.pop(spec.display_symbol, None)
            # Remove from asset class index
            cls = spec.asset_class
            current = self._by_asset_class.get(cls, ())
            self._by_asset_class[cls] = tuple(s for s in current if s.instrument_id != instrument_id)
            self._total -= 1

    # ── Lookup Methods ──────────────────────────────────────────────────

    def get_by_id(self, instrument_id: str) -> Optional[InstrumentSpec]:
        return self._by_id.get(instrument_id)

    def get_by_symbol(self, display_symbol: str) -> Optional[InstrumentSpec]:
        return self._by_symbol.get(display_symbol)

    def get_by_asset_class(self, asset_class: AssetClass) -> Tuple[InstrumentSpec, ...]:
        return self._by_asset_class.get(asset_class, ())

    def get_all(self) -> Tuple[InstrumentSpec, ...]:
        return tuple(self._by_id.values())

    def has_id(self, instrument_id: str) -> bool:
        return instrument_id in self._by_id

    def has_symbol(self, display_symbol: str) -> bool:
        return display_symbol in self._by_symbol

    def asset_classes(self) -> FrozenSet[str]:
        return frozenset(self._by_asset_class.keys())

    def total(self) -> int:
        return self._total


# ── Pre-defined Instrument Specs ────────────────────────────────────────────

# Major cryptocurrency spot pairs
btc_usd = InstrumentSpec(
    instrument_id="BTC-USD-SPOT",
    display_symbol="BTC-USD",
    base_asset="BTC",
    quote_asset="USD",
    asset_class=AssetClass.CRYPTO_SPOT,
    product_type="spot",
    venue="kraken_paper_trade",
    venue_symbol="BTC-USD",
    price_precision=2,
    quantity_precision=2,
    is_perpetual=False,
    is_futures=False,
    is_option=False,
    is_margin=False,
    is_shortable=False,
)

eth_usd = InstrumentSpec(
    instrument_id="ETH-USD-SPOT",
    display_symbol="ETH-USD",
    base_asset="ETH",
    quote_asset="USD",
    asset_class=AssetClass.CRYPTO_SPOT,
    product_type="spot",
    venue="kraken_paper_trade",
    venue_symbol="ETH-USD",
    price_precision=2,
    quantity_precision=2,
    is_perpetual=False,
    is_futures=False,
    is_option=False,
    is_margin=False,
    is_shortable=False,
)

# Equity instruments
aapl_usd = InstrumentSpec(
    instrument_id="AAPL-USD-EQUITY",
    display_symbol="AAPL-USD",
    base_asset="AAPL",
    quote_asset="USD",
    asset_class=AssetClass.EQUITY,
    product_type="equity",
    venue="US-EQUITIES",
    venue_symbol="AAPL",
    price_precision=2,
    quantity_precision=2,
    trading_sessions=frozenset({"09:30-16:00 EST"}),
    jurisdictional_eligibility=frozenset({"US"}),
    is_perpetual=False,
    is_futures=False,
    is_option=False,
    is_margin=False,
    is_shortable=True,
)

# Futures instruments
btc_usd_perpetual = InstrumentSpec(
    instrument_id="BTC-USD-PERPETUAL",
    display_symbol="BTC-USD-PERPETUAL",
    base_asset="BTC",
    quote_asset="USD",
    asset_class=AssetClass.PERPETUAL,
    product_type="perpetual",
    venue="kraken_paper_trade",
    venue_symbol="BTC-USD",
    contract_multiplier=Decimal("1"),
    tick_size=Decimal("0.5"),
    quantity_increment=Decimal("0.001"),
    min_order_quantity=Decimal("0.001"),
    min_notional=Decimal("10"),
    price_precision=2,
    quantity_precision=3,
    expiration=None,  # Perpetual has no expiration
    jurisdictional_eligibility=frozenset({"US"}),
    data_source_provenance="kraken_paper_trade",
    is_perpetual=True,
    is_futures=False,
    is_option=False,
    is_margin=False,
    is_shortable=False,
)

# Example with expiration (quarterly futures)
btc_usd_q4_2025 = InstrumentSpec(
    instrument_id="BTC-USD-Q4-2025-FUTURES",
    display_symbol="BTC-USD-Q4-2025",
    base_asset="BTC",
    quote_asset="USD",
    asset_class=AssetClass.FUTURES,
    product_type="futures",
    venue="kraken_paper_trade",
    venue_symbol="BTC-USD-Q4-2025",
    contract_multiplier=Decimal("1"),
    tick_size=Decimal("0.5"),
    quantity_increment=Decimal("0.001"),
    min_order_quantity=Decimal("0.001"),
    min_notional=Decimal("10"),
    price_precision=2,
    quantity_precision=3,
    expiration="2025-12-31",
    jurisdictional_eligibility=frozenset({"US"}),
    is_perpetual=False,
    is_futures=True,
    is_option=False,
    is_margin=False,
    is_shortable=True,
)

# PSSM counterfactual instrument (simulation only)
pssm_shadow = InstrumentSpec(
    instrument_id="PSMM-SHADOW",
    display_symbol="PSMM-SHADOW",
    base_asset="SHADOW",
    quote_asset="USD",
    asset_class=AssetClass.CRYPTO_SPOT,
    product_type="counterfactual",
    venue="simulation",
    venue_symbol="PSMM-SHADOW",
    is_perpetual=False,
    is_futures=False,
    is_option=False,
    is_margin=False,
    is_shortable=False,
    jurisdictional_eligibility=frozenset(),
    data_source_provenance="simulation_only",
    last_metadata_verification="2026-12-02",
)

# ── Module Export ──────────────────────────────────────────────────────────

__all__ = [
    "AssetClass",
    "InstrumentSpec",
    "InstrumentValidationError",
    "InstrumentRegistry",
    "btc_usd",
    "eth_usd",
    "aapl_usd",
    "btc_usd_perpetual",
    "btc_usd_q4_2025",
    "pssm_shadow",
]

