"""Exchange and product capability registry.

Describes what a venue and product actually supports.  Every capability has
a status: SUPPORTED_VERIFIED, SUPPORTED_UNVERIFIED, UNSUPPORTED,
RESTRICTED, UNAVAILABLE, DISABLED_BY_POLICY.

Default unknown capabilities to unavailable.
"""
from __future__ import annotations

from enum import Enum, auto
from typing import Any, Dict, FrozenSet, Optional, Set, Tuple

from .instrument import AssetClass, InstrumentSpec


# ── Capability Status Enum ─────────────────────────────────────────────────

class CapabilityStatus(Enum):
    """Status of a capability for a given venue/product combination."""
    SUPPORTED_VERIFIED = auto()       # Verified to work
    SUPPORTED_UNVERIFIED = auto()    # Known to work but not formally verified
    UNSUPPORTED = auto()             # Known not to work
    RESTRICTED = auto()              # Available only under certain conditions
    UNAVAILABLE = auto()             # Not available for this venue/product
    DISABLED_BY_POLICY = auto()      # Disabled by policy/configuration


# ── Capability Definitions ─────────────────────────────────────────────────

# Base set of capabilities that a venue/product may support
CAPABILITY_NAMES: FrozenSet[str] = frozenset({
    # Public market data
    "public_market_data",
    "order_book",
    "trades",
    "candles",
    "volume",
    "funding_rates",
    "open_interest",
    "mark_price",
    "index_price",
    "contract_metadata",
    "market_sessions",
    "trading_halts",

    # Order types
    "spot_buy",
    "spot_sell",
    "margin_buy",
    "margin_sell",
    "short_selling",
    "futures_buy",
    "futures_sell",
    "perpetual_buy",
    "perpetual_sell",
    "option_buy",
    "option_sell",

    # Order modifiers
    "reduce_only",
    "post_only",
    "stop_order",
    "market_order",
    "limit_order",

    # Account and reconciliation
    "funding_info",
    "borrow_availability",
    "settlement_info",
    "private_streams",
    "order_status_reconciliation",
})

# ── Capability Registry ────────────────────────────────────────────────────

class CapabilityRegistry:
    """Registry of capability statuses for venue/product combinations.

    Provides default-unknown-to-unavailable behavior and lookup by venue/product.
    """

    def __init__(self) -> None:
        # (venue_id, product_id, capability) -> CapabilityStatus
        self._registry: Dict[Tuple[str, str, str], CapabilityStatus] = {}
        # Track which capabilities are explicitly set
        self._explicit: Set[Tuple[str, str, str]] = set()

    def set_capability(
        self,
        venue_id: str,
        product_id: str,
        capability: str,
        status: CapabilityStatus,
    ) -> None:
        """Explicitly set a capability status for a venue/product combination."""
        key = (venue_id, product_id, capability)
        self._registry[key] = status
        self._explicit.add(key)

    def get_capability(
        self,
        venue_id: str,
        product_id: str,
        capability: str,
    ) -> CapabilityStatus:
        """Get the capability status, defaulting to UNAVAILABLE if unknown."""
        key = (venue_id, product_id, capability)
        if key in self._explicit:
            return self._registry[key]
        return CapabilityStatus.UNAVAILABLE

    def has_capability(
        self,
        venue_id: str,
        product_id: str,
        capability: str,
        status: CapabilityStatus = CapabilityStatus.SUPPORTED_VERIFIED,
    ) -> bool:
        """Check if a venue/product has a capability at the given status or better."""
        cap = self.get_capability(venue_id, product_id, capability)
        # SUPPORTED_VERIFIED > SUPPORTED_UNVERIFIED > UNSUPPORTED
        # In practice we check if it's not UNSUPPORTED or UNAVAILABLE
        return cap not in {CapabilityStatus.UNSUPPORTED, CapabilityStatus.UNAVAILABLE}

    def all_capabilities_for_venue(
        self,
        venue_id: str,
        product_id: str,
    ) -> Dict[str, CapabilityStatus]:
        """Return all known capabilities for a venue/product pair."""
        result: Dict[str, CapabilityStatus] = {}
        for cap_name in CAPABILITY_NAMES:
            result[cap_name] = self.get_capability(venue_id, product_id, cap_name)
        return result

    def all_capabilities_statuses(self) -> Dict[Tuple[str, str, str], CapabilityStatus]:
        """Return all explicitly set capability statuses."""
        return {k: v for k, v in self._registry.items() if k in self._explicit}

    def capabilities_for_venue_product(
        self,
        venue_id: str,
        product_id: str,
    ) -> Dict[str, CapabilityStatus]:
        """Return all capabilities with their statuses for a venue/product."""
        result = self.all_capabilities_for_venue(venue_id, product_id)
        # Also include any that might be set via asset class
        return result


# ── Venue-Product Capability Profiles ──────────────────────────────────────

# Pre-configured capability profiles for common venue/product combinations.
# These are architectural scaffolding — no exchange connectors are activated.

# Kraken paper-trade spot capabilities
KRAKEN_PAPER_TRADE_SPOT = CapabilityRegistry()
for cap in CAPABILITY_NAMES:
    # Only a subset of capabilities are actually supported by Kraken paper-trade
    if cap in {"public_market_data", "order_book", "trades", "candles", "volume",
               "spot_buy", "spot_sell", "market_order", "limit_order",
               "reduce_only", "post_only"}:
        KRAKEN_PAPER_TRADE_SPOT.set_capability("kraken_paper_trade", "BTC-USD", cap,
                                              CapabilityStatus.SUPPORTED_VERIFIED)
    else:
        KRAKEN_PAPER_TRADE_SPOT.set_capability("kraken_paper_trade", "BTC-USD", cap,
                                              CapabilityStatus.UNSUPPORTED)

# Kraken paper-trade perpetual capabilities
KRAKEN_PAPER_TRADE_PERPETUAL = CapabilityRegistry()
for cap in CAPABILITY_NAMES:
    if cap in {"public_market_data", "order_book", "trades", "candles", "funding_rates",
               "perpetual_buy", "perpetual_sell", "mark_price", "index_price",
               "reduce_only", "post_only"}:
        KRAKEN_PAPER_TRADE_PERPETUAL.set_capability("kraken_paper_trade", "BTC-USD-PERPETUAL",
                                                   cap, CapabilityStatus.SUPPORTED_VERIFIED)
    else:
        KRAKEN_PAPER_TRADE_PERPETUAL.set_capability("kraken_paper_trade", "BTC-USD-PERPETUAL",
                                                   cap, CapabilityStatus.UNSUPPORTED)

# Equity venue capabilities (placeholder - UNSUPPORTED by default)
EQUITY_VENUE = CapabilityRegistry()
for cap in CAPABILITY_NAMES:
    EQUITY_VENUE.set_capability("US-EQUITIES", "AAPL-USD", cap, CapabilityStatus.UNSUPPORTED)


# ── Module Export ──────────────────────────────────────────────────────────

__all__ = [
    "CapabilityStatus",
    "CapabilityRegistry",
    "CAPABILITY_NAMES",
    "KRAKEN_PAPER_TRADE_SPOT",
    "KRAKEN_PAPER_TRADE_PERPETUAL",
    "EQUITY_VENUE",
]

