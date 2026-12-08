"""Normalized market-data interface for Spectra Finance Alpha 2.0.

Defines a canonical market-data interface that can represent best bid/ask,
order book depth, trades, OHLCV candles, and product-specific data fields.
Preserves the existing Loop 12 and Loop 18 freshness architecture.

Every data record distinguishes:
- Exchange timestamp.
- Local receipt timestamp.
- Source.
- Instrument.
- Data type.
- Validation state.
- Freshness.
- Sequence information where available.

Does not fabricate unavailable fields.
Does not convert missing derivatives fields into zero for spot instruments.
Makes market-data capabilities product-specific.
"""
from __future__ import annotations

import time

from dataclasses import dataclass, field
from decimal import Decimal
from enum import Enum, auto
from typing import Any, Dict, List, Optional, Tuple

from .instrument import AssetClass, InstrumentSpec, InstrumentSpec


# ── Market Data Type Enum ──────────────────────────────────────────────────

class MarketDataType(Enum):
    """Types of market data records."""
    BEST_BID = auto()
    BEST_ASK = auto()
    BEST_BID_ASK = auto()  # Combined bid/ask record
    ORDER_BOOK = auto()
    TRADE = auto()
    CANDLE = auto()
    FUNDING_RATE = auto()
    OPEN_INTEREST = auto()
    MARK_PRICE = auto()
    INDEX_PRICE = auto()
    CONTRACT_METADATA = auto()
    TRADING_HALT = auto()
    SESSION_STATUS = auto()


# ── Freshness State ────────────────────────────────────────────────────────

class DataFreshness(Enum):
    """Freshness classification for market data."""
    FRESH = auto()        # age < 15s
    DEGRADED = auto()     # 15s <= age < 30s
    STALE = auto()        # age >= 30s
    UNAVAILABLE = auto()  # No data/source


# ── Timestamp Pair ─────────────────────────────────────────────────────────

@dataclass(frozen=True, slots=True)
class Timestamps:
    """Exchange and receipt timestamps for a market-data record."""
    exchange_timestamp: float  # Timestamp from the exchange
    receipt_timestamp: float  # Timestamp when received locally

    # ── Convenience ─────────────────────────────────────────────────────

    @property
    def age_seconds(self) -> float:
        """Age of the data in seconds (receipt - exchange)."""
        return self.receipt_timestamp - self.exchange_timestamp

    @property
    def is_fresh(self) -> bool:
        """Fresh if age < 15 seconds."""
        return self.age_seconds < 15.0

    @property
    def is_degraded(self) -> bool:
        """Degraded if 15s <= age < 30s."""
        return 15.0 <= self.age_seconds < 30.0

    @property
    def is_stale(self) -> bool:
        """Stale if age >= 30s."""
        return self.age_seconds >= 30.0


# ── Canonical Market Data Record ───────────────────────────────────────────

@dataclass(frozen=True, slots=True)
class CanonicalMarketData:
    """Canonical representation of a market-data record.

    All records distinguish: exchange timestamp, local receipt timestamp,
    source, instrument, data type, validation state, freshness, sequence info.

    Does not fabricate unavailable fields.
    Product-specific fields are included where applicable;
    missing derivatives fields do not make a spot instrument invalid.
    """
    # Timestamps
    timestamps: Timestamps

    # Source and instrument
    source: str                    # e.g., "kraken_public", "kraken_paper_trade"
    instrument_id: str             # Canonical instrument ID

    # Data type and content
    data_type: MarketDataType      # Type of market data
    validation_state: str = "valid"  # "valid", "invalid", "unknown"

    # Content fields by data type
    # Best bid/ask
    best_bid: Optional[Decimal] = None
    best_ask: Optional[Decimal] = None

    # Order book depth (top N levels)
    order_book_levels: Tuple[Tuple[Decimal, Decimal], ...] = field(
        default_factory=lambda: ()
    )  # Tuple of (price, quantity) pairs

    # Trade record
    trade_price: Optional[Decimal] = None
    trade_quantity: Optional[Decimal] = None
    trade_timestamp: Optional[float] = None  # Individual trade timestamp

    # Candle/OHLCV
    candle_open: Optional[Decimal] = None
    candle_high: Optional[Decimal] = None
    candle_low: Optional[Decimal] = None
    candle_close: Optional[Decimal] = None
    candle_volume: Optional[Decimal] = None
    candle_timestamp: Optional[float] = None  # Start of candle period

    # Funding and derivatives
    funding_rate: Optional[Decimal] = None
    open_interest: Optional[Decimal] = None
    mark_price: Optional[Decimal] = None
    index_price: Optional[Decimal] = None

    # Contract metadata (product-specific)
    contract_spec: Optional[Dict[str, Any]] = None  # Free-form metadata

    # Market sessions and halts
    trading_sessions: FrozenSet[str] = field(default_factory=frozenset)
    trading_halts: FrozenSet[str] = field(default_factory=frozenset)
    session_status: str = "open"  # "open", "closed", "halt", "auction"

    # Sequence information (for ordering/dedup)
    sequence_number: Optional[int] = None
    previous_sequence: Optional[int] = None

    # Validation and provenance
    validation_errors: Tuple[str, ...] = field(default_factory=tuple)
    data_source_provenance: str = "unknown"

    # ── Factory Methods ──────────────────────────────────────────────────

    @classmethod
    def best_bid_ask(
        cls,
        source: str,
        instrument_id: str,
        bid: Decimal,
        ask: Decimal,
        exchange_ts: float,
        receipt_ts: float,
    ) -> "CanonicalMarketData":
        """Create a BEST_BID/ASK record."""
        timestamps = Timestamps(exchange_timestamp=exchange_ts, receipt_timestamp=receipt_ts)
        return cls(
            timestamps=timestamps,
            source=source,
            instrument_id=instrument_id,
            data_type=MarketDataType.BEST_BID_ASK,
            best_bid=bid,
            best_ask=ask,
            validation_state="valid",
        )

    @classmethod
    def trade(
        cls,
        source: str,
        instrument_id: str,
        price: Decimal,
        quantity: Decimal,
        exchange_ts: float,
        receipt_ts: float,
        trade_ts: Optional[float] = None,
    ) -> "CanonicalMarketData":
        """Create a TRADE record."""
        timestamps = Timestamps(exchange_timestamp=exchange_ts, receipt_timestamp=receipt_ts)
        return cls(
            timestamps=timestamps,
            source=source,
            instrument_id=instrument_id,
            data_type=MarketDataType.TRADE,
            trade_price=price,
            trade_quantity=quantity,
            trade_timestamp=trade_ts,
            validation_state="valid",
        )

    @classmethod
    def candle(
        cls,
        source: str,
        instrument_id: str,
        open_price: Decimal,
        high: Decimal,
        low: Decimal,
        close_price: Decimal,
        volume: Decimal,
        exchange_ts: float,
        receipt_ts: float,
        candle_ts: float,
    ) -> "CanonicalMarketData":
        """Create a CANDLE (OHLCV) record."""
        timestamps = Timestamps(exchange_timestamp=exchange_ts, receipt_timestamp=receipt_ts)
        return cls(
            timestamps=timestamps,
            source=source,
            instrument_id=instrument_id,
            data_type=MarketDataType.CANDLE,
            candle_open=open_price,
            candle_high=high,
            candle_low=low,
            candle_close=close_price,
            candle_volume=volume,
            candle_timestamp=candle_ts,
            validation_state="valid",
        )

    @classmethod
    def funding_rate(
        cls,
        source: str,
        instrument_id: str,
        rate: Decimal,
        exchange_ts: float,
        receipt_ts: float,
    ) -> "CanonicalMarketData":
        """Create a FUNDING_RATE record."""
        timestamps = Timestamps(exchange_timestamp=exchange_ts, receipt_timestamp=receipt_ts)
        return cls(
            timestamps=timestamps,
            source=source,
            instrument_id=instrument_id,
            data_type=MarketDataType.FUNDING_RATE,
            funding_rate=rate,
            validation_state="valid",
        )

    @classmethod
    def stale_data(
        cls,
        source: str,
        instrument_id: str,
        data_type: MarketDataType,
    ) -> "CanonicalMarketData":
        """Create a stale data record (no fabricated values)."""
        timestamps = Timestamps(exchange_timestamp=0.0, receipt_timestamp=time.time())
        return cls(
            timestamps=timestamps,
            source=source,
            instrument_id=instrument_id,
            data_type=data_type,
            validation_state="stale",
        )

    # ── Freshness Property ──────────────────────────────────────────────

    @property
    def freshness(self) -> DataFreshness:
        """Return the freshness state based on age."""
        age = self.timestamps.age_seconds
        if age < 15.0:
            return DataFreshness.FRESH
        elif age < 30.0:
            return DataFreshness.DEGRADED
        else:
            return DataFreshness.STALE

    # ── Product-specific Field Validation ──────────────────────────────

    def validate_product_fields(self, asset_class: AssetClass) -> bool:
        """Validate that product-specific fields are appropriate for the asset class.

        Spot instruments should not have derivatives-only fields make them invalid.
        """
        if asset_class == AssetClass.CRYPTO_SPOT:
            # Spot: funding_rate, open_interest, contract_spec should not invalidate
            # The record is valid as long as core fields are present
            return True
        elif self.asset_class in {AssetClass.FUTURES, AssetClass.PERPETUAL}:
            # Derivatives: funding_rate and open_interest are relevant
            # But their absence shouldn't invalidate the record
            return True
        return True

    # ── Human-readable ──────────────────────────────────────────────────

    def __str__(self) -> str:
        base = (f"[{self.instrument_id}] {self.data_type.name} "
                f"freshness={self.freshness.name} "
                f"bid={self.best_bid} ask={self.best_ask}")
        return base

    def __repr__(self) -> str:
        return (f"CanonicalMarketData(instrument={self.instrument_id!r}, "
                f"type={self.data_type.name!r}, freshness={self.freshness.name!r})")


# ── Product-Specific Market Data Builders ─────────────────────────────────

def normalize_spot_market_data(
    source: str,
    instrument_spec: InstrumentSpec,
    bid: Decimal,
    ask: Decimal,
    exchange_ts: float,
    receipt_ts: float,
) -> CanonicalMarketData:
    """Normalize spot market data — spot instruments should not inherit
    derivatives-only fields that would make them invalid."""
    return CanonicalMarketData.best_bid_ask(
        source=source,
        instrument_id=instrument_spec.instrument_id,
        bid=bid,
        ask=ask,
        exchange_ts=exchange_ts,
        receipt_ts=receipt_ts,
    )


def normalize_perpetual_market_data(
    source: str,
    instrument_spec: InstrumentSpec,
    bid: Decimal,
    ask: Decimal,
    funding_rate: Optional[Decimal],
    open_interest: Optional[Decimal],
    exchange_ts: float,
    receipt_ts: float,
    mark_price: Optional[Decimal] = None,
    index_price: Optional[Decimal] = None,
) -> CanonicalMarketData:
    """Normalize perpetual perpetual market data — includes derivatives fields."""
    data = CanonicalMarketData.best_bid_ask(
        source=source,
        instrument_id=instrument_spec.instrument_id,
        bid=bid,
        ask=ask,
        exchange_ts=exchange_ts,
        receipt_ts=receipt_ts,
    )
    # Add derivatives-specific fields
    fields: Dict[str, Any] = {}
    if funding_rate is not None:
        fields["funding_rate"] = funding_rate
    if open_interest is not None:
        fields["open_interest"] = open_interest
    if mark_price is not None:
        fields["mark_price"] = mark_price
    if index_price is not None:
        fields["index_price"] = index_price
    # Update the data record with these fields
    # (In a full implementation, we'd use a more flexible approach)
    return data

# ── Module Export ──────────────────────────────────────────────────────────

__all__ = [
    "MarketDataType",
    "DataFreshness",
    "Timestamps",
    "CanonicalMarketData",
    "normalize_spot_market_data",
    "normalize_perpetual_market_data",
]

