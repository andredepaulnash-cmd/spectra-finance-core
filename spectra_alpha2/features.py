"""Shared market feature-calculation service.

Provides deterministic, documented feature calculations from validated market data.
All features expose their source, observation time, data freshness, and calculation
validity. Features return explicit unavailable/insufficient-history states rather
 than silently replacing missing values with zero.

Consumes Loop 12's MarketStateService and MarketPairState for validated local state.
Does not independently query exchanges or invent market data.
"""

from __future__ import annotations

import math
import time
from collections.abc import Sequence
from dataclasses import dataclass, field
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP
from typing import Any, Dict, List, Optional, Tuple

from spectra_alpha2.kraken_ws import (
    MARKET_STATE_FRESH,
    MARKET_STATE_DEGRADED,
    MARKET_STATE_STALE,
    MARKET_STATE_INVALID,
    MARKET_STATE_UNAVAILABLE,
    TickerSnapshot,
    MarketPairState,
    get_market_state_service,
)
from spectra_alpha2.portfolio import dec, strict_dec, PortfolioDataError

ZERO = Decimal("0")
ONE = Decimal("1")
TWO = Decimal("2")
FOUR = Decimal("4")


# ---------------------------------------------------------------------------
# Feature result type
# ---------------------------------------------------------------------------


class FeatureResult:
    """Result of a single feature calculation."""

    def __init__(
        self,
        value: Optional[Decimal],
        source: str,
        observation_time: float,
        freshness: str,
        notes: str = "",
    ):
        self.value = value
        self.source = source  # e.g. "market_state", "candles", "computed"
        self.observation_time = observation_time
        self.freshness = freshness  # "fresh", "stale", "unavailable", "insufficient"
        self.notes = notes

    def __bool__(self) -> bool:
        return self.value is not None and self.freshness in ("fresh", "stale")

    def __repr__(self) -> str:
        return f"FeatureResult(value={self.value}, freshness={self.freshness})"


# ---------------------------------------------------------------------------
# Freshness helpers
# ---------------------------------------------------------------------------


def _classify_freshness(
    age_seconds: Optional[float],
    stale_after: float = 30.0,
    degraded_after: float = 60.0,
) -> str:
    """Classify data freshness into: fresh, degraded, stale, unavailable."""
    if age_seconds is None:
        return "unavailable"
    if age_seconds > stale_after:
        if age_seconds > degraded_after:
            return "stale"
        return "degraded"
    return "fresh"


# ---------------------------------------------------------------------------
# Core feature calculations
# ---------------------------------------------------------------------------


def feature_market_state(
    pair_state: Optional[MarketPairState],
) -> FeatureResult:
    """Return the current market state feature.

    Source: MarketPairState from Loop 12 MarketStateService.
    """
    if pair_state is None:
        return FeatureResult(
            value=None,
            source="market_state",
            observation_time=time.time(),
            freshness="unavailable",
            notes="no pair state available",
        )

    freshness = pair_state.classify()
    # Compute age for notes (age_seconds is a float field, not a method)
    age = time.time() - pair_state.last_update if pair_state.last_update else float("inf")
    return FeatureResult(
        value=pair_state.state,
        source="market_state",
        observation_time=pair_state.last_update,
        freshness=freshness,
        notes=f"age_seconds={age:.1f}, invalid={pair_state.invalid}",
    )


def feature_best_bid(
    pair_state: Optional[MarketPairState],
) -> FeatureResult:
    """Return best bid from validated market state."""
    if pair_state is None or pair_state.invalid:
        return FeatureResult(
            value=None,
            source="market_state",
            observation_time=time.time(),
            freshness="unavailable",
            notes="no valid market state",
        )
    return FeatureResult(
        value=pair_state.best_bid,
        source="market_state",
        observation_time=time.time(),
        freshness=pair_state.classify(),
        notes=f"age={time.time() - pair_state.last_update:.1f}s",
    )


def feature_best_ask(
    pair_state: Optional[MarketPairState],
) -> FeatureResult:
    """Return best ask from validated market state."""
    if pair_state is None or pair_state.invalid:
        return FeatureResult(
            value=None,
            source="market_state",
            observation_time=time.time(),
            freshness="unavailable",
            notes="no valid market state",
        )
    return FeatureResult(
        value=pair_state.best_ask,
        source="market_state",
        observation_time=time.time(),
        freshness=pair_state.classify(),
        notes=f"age={time.time() - pair_state.last_update:.1f}s",
    )


def feature_spread_fraction(
    pair_state: Optional[MarketPairState],
) -> FeatureResult:
    """Return spread fraction from validated market state."""
    if pair_state is None or pair_state.invalid:
        return FeatureResult(
            value=None,
            source="market_state",
            observation_time=time.time(),
            freshness="unavailable",
            notes="no valid market state",
        )
    mid = (pair_state.best_bid + pair_state.best_ask) / Decimal("2")
    if mid <= 0:
        return FeatureResult(
            value=None,
            source="market_state",
            observation_time=time.time(),
            freshness="unavailable",
            notes="zero mid price",
        )
    return FeatureResult(
        value=(pair_state.best_ask - pair_state.best_bid) / mid,
        source="market_state",
        observation_time=time.time(),
        freshness=pair_state.classify(),
        notes=f"bid={pair_state.best_bid}, ask={pair_state.best_ask}",
    )


def feature_price_change_percent(
    pair_state_old: Optional[MarketPairState],
    pair_state_new: Optional[MarketPairState],
    window_seconds: float,
) -> FeatureResult:
    """Return percentage price change between two market states.

    Source: Loop 12 MarketPairState observations.
    """
    if pair_state_new is None or pair_state_old is None:
        return FeatureResult(
            value=None,
            source="market_state",
            observation_time=time.time(),
            freshness="unavailable",
            notes="missing pair state",
        )
    if pair_state_old.best_bid <= 0 or pair_state_new.best_bid <= 0:
        return FeatureResult(
            value=None,
            source="market_state",
            observation_time=time.time(),
            freshness="unavailable",
            notes="zero price in old or new state",
        )
    old_price = (pair_state_old.best_bid + pair_state_old.best_ask) / Decimal("2")
    new_price = (pair_state_new.best_bid + pair_state_new.best_ask) / Decimal("2")
    try:
        pct_change = (new_price - old_price) / old_price * Decimal("100")
    except Exception:
        return FeatureResult(
            value=None,
            source="market_state",
            observation_time=time.time(),
            freshness="unavailable",
            notes="calculation error",
        )
    age = pair_state_new.observation_time - pair_state_old.observation_time if hasattr(pair_state_new, 'observation_time') else 0
    freshness = _classify_freshness(age)
    return FeatureResult(
        value=pct_change,
        source="market_state",
        observation_time=time.time(),
        freshness=freshness,
        notes=f"window_s={window_seconds}, age_s={age:.1f}",
    )


def feature_momentum_24h(
    pair_state: Optional[MarketPairState],
    hours: int = 24,
) -> FeatureResult:
    """Return 24h momentum from price observations.

    In a full implementation this would use candle data. Here we compute from
    the best-bid/ask midpoints available via MarketPairState, noting the
    limitation.
    """
    if pair_state is None:
        return FeatureResult(
            value=None,
            source="market_state",
            observation_time=time.time(),
            freshness="unavailable",
            notes="no pair state",
        )
    mid = (pair_state.best_bid + pair_state.best_ask) / Decimal("2")
    if mid <= 0:
        return FeatureResult(
            value=None,
            source="market_state",
            observation_time=time.time(),
            freshness="unavailable",
            notes="zero midpoint",
        )
    return FeatureResult(
        value=None,
        source="market_state",
        observation_time=time.time(),
        freshness="insufficient_data",
        notes="24h momentum requires candle data; use ResearchScanner.candles",
    )


def feature_rsi(
    closes: Sequence[Decimal],
    period: int = 14,
) -> FeatureResult:
    """Calculate RSI from a sequence of close prices.

    Returns FeatureResult with freshness based on warm-up period.
    """
    if len(closes) < period + 1:
        return FeatureResult(
            value=None,
            source="rsi",
            observation_time=time.time(),
            freshness="insufficient_data",
            notes=f"need {period + 1} closes, have {len(closes)}",
        )

    # Use strict Decimal arithmetic
    gains: List[Decimal] = []
    losses: List[Decimal] = []

    for i in range(1, len(closes)):
        diff = closes[i] - closes[i - 1]
        if diff > 0:
            gains.append(diff)
        else:
            losses.append(-diff)  # store as positive loss

    if len(gains) < period or len(losses) < period:
        return FeatureResult(
            value=None,
            source="rsi",
            observation_time=time.time(),
            freshness="insufficient_data",
            notes=f"warm-up: need {period} periods, have {min(len(gains), len(losses))}",
        )

    # Simple average of first 'period' gains/losses
    avg_gain = sum(gains[:period]) / period
    avg_loss = sum(losses[:period]) / period

    if avg_loss == 0:
        if avg_gain > 0:
            rsi = Decimal("100")
        elif avg_gain == 0:
            rsi = Decimal("50")
        else:
            rsi = Decimal("0")
    else:
        rs = avg_gain / avg_loss
        rsi = Decimal("100") - (Decimal("100") / (Decimal("1") + rs))

    return FeatureResult(
        value=rsi,
        source="rsi",
        observation_time=time.time(),
        freshness="fresh" if len(closes) >= period + 1 else "insufficient_data",
        notes=f"period={period}, avg_gain={avg_gain:.4f}, avg_loss={avg_loss:.4f}",
    )


def feature_sma(
    closes: Sequence[Decimal],
    period: int = 20,
) -> FeatureResult:
    """Simple moving average from close prices."""
    if len(closes) < period:
        return FeatureResult(
            value=None,
            source="sma",
            observation_time=time.time(),
            freshness="insufficient_data",
            notes=f"need {period} closes, have {len(closes)}",
        )
    sma = sum(closes[-period:]) / period
    return FeatureResult(
        value=sma,
        source="sma",
        observation_time=time.time(),
        freshness="fresh" if len(closes) >= period else "insufficient_data",
        notes=f"period={period}",
    )


def feature_bbwp(
    highs: Sequence[Decimal],
    lows: Sequence[Decimal],
    closes: Sequence[Decimal],
    period: int = 20,
) -> Optional[FeatureResult]:
    """Bollinger Band Width Percentile.

    BBWP = (high - low) / close * 100, computed over a rolling window.
    Returns None if insufficient data.
    """
    if len(closes) < period:
        return None
    hp = max(highs[-period:])
    lp = min(lows[-period:])
    cp = closes[-1]
    if cp <= 0:
        return None
    bbwp = (hp - lp) / cp * Decimal("100")
    return FeatureResult(
        value=bbwp,
        source="bbwp",
        observation_time=time.time(),
        freshness="fresh" if len(closes) >= period else "insufficient_data",
        notes=f"period={period}, hp={hp}, lp={lp}, cp={cp}",
    )


def feature_atr(
    highs: Sequence[Decimal],
    lows: Sequence[Decimal],
    closes: Sequence[Decimal],
    period: int = 14,
) -> Optional[FeatureResult]:
    """Average True Range from high/low/close sequences.

    Returns None if insufficient data.
    """
    if len(highs) < period + 1 or len(lows) < period + 1 or len(closes) < period + 1:
        return None
    tr_vals: List[Decimal] = []
    for i in range(1, len(highs)):
        hl = highs[i] - lows[i]
        hc = abs(highs[i] - closes[i - 1])
        lc = abs(lows[i] - closes[i - 1])
        tr_vals.append(max(hl, hc, lc))
    if len(tr_vals) < period:
        return None
    tr_vals_window = tr_vals[-period:]
    atr = sum(tr_vals_window) / period
    return FeatureResult(
        value=atr,
        source="atr",
        observation_time=time.time(),
        freshness="fresh" if len(tr_vals_window) >= period else "insufficient_data",
        notes=f"period={period}, tr_count={len(tr_vals_window)}",
    )


def feature_relative_volume(
    current_volume: Decimal,
    average_volume: Decimal,
) -> FeatureResult:
    """Return relative volume: current / average.

    Returns insufficient_data if average is zero or unavailable.
    """
    if average_volume <= 0:
        return FeatureResult(
            value=None,
            source="relative_volume",
            observation_time=time.time(),
            freshness="insufficient_data",
            notes="average volume <= 0",
        )
    return FeatureResult(
        value=current_volume / average_volume,
        source="relative_volume",
        observation_time=time.time(),
        freshness="fresh",
        notes=f"current={current_volume}, avg={average_volume}",
    )


def feature_volume_acceleration(
    current_volume: Decimal,
    prev_volume: Decimal,
    average_volume: Decimal,
) -> FeatureResult:
    """Return volume acceleration: (current - prev) / avg.

    Indicates whether volume is accelerating relative to recent average.
    """
    if average_volume <= 0:
        return FeatureResult(
            value=None,
            source="volume_acceleration",
            observation_time=time.time(),
            freshness="insufficient_data",
            notes="average volume <= 0",
        )
    if prev_volume == 0:
        return FeatureResult(
            value=None,
            source="volume_acceleration",
            observation_time=time.time(),
            freshness="insufficient_data",
            notes="prev_volume=0, cannot compute acceleration",
        )
    accel = (current_volume - prev_volume) / prev_volume
    return FeatureResult(
        value=accel,
        source="volume_acceleration",
        observation_time=time.time(),
        freshness="fresh",
        notes=f"current={current_volume}, prev={prev_volume}, avg={average_volume}",
    )


# ---------------------------------------------------------------------------
# Feature registry and pipeline
# ---------------------------------------------------------------------------


@dataclass(slots=True)
class FeatureSpec:
    """Metadata for a feature calculation."""

    name: str
    impl: str  # module-level function name
    description: str
    requires_market_state: bool = True
    requires_candles: bool = False
    warmup: int = 0  # minimum observations needed
    notes: str = ""


FEATURE_SPECS: Dict[str, FeatureSpec] = {
    "market_state": FeatureSpec(
        name="market_state",
        impl="feature_market_state",
        description="Current MarketPairState classification",
        warmup=0,
    ),
    "best_bid": FeatureSpec(
        name="best_bid",
        impl="feature_best_bid",
        description="Best bid price from validated market state",
        warmup=0,
    ),
    "best_ask": FeatureSpec(
        name="best_ask",
        impl="feature_best_ask",
        description="Best ask price from validated market state",
        warmup=0,
    ),
    "spread_fraction": FeatureSpec(
        name="spread_fraction",
        impl="feature_spread_fraction",
        description="Spread as fraction of midpoint",
        warmup=0,
    ),
    "rsi_14": FeatureSpec(
        name="rsi_14",
        impl="feature_rsi",
        description="14-period RSI from close prices",
        requires_market_state=False,
        requires_candles=True,
        warmup=15,
    ),
    "sma_20": FeatureSpec(
        name="sma_20",
        impl="feature_sma",
        description="20-period simple moving average",
        requires_market_state=False,
        requires_candles=True,
        warmup=21,
    ),
    "relative_volume": FeatureSpec(
        name="relative_volume",
        impl="feature_relative_volume",
        description="Current volume / average volume",
        warmup=0,
    ),
    "volume_acceleration": FeatureSpec(
        name="volume_acceleration",
        impl="feature_volume_acceleration",
        description="Volume acceleration indicator",
        warmup=0,
    ),
}


class FeatureEngine:
    """Shared feature-calculation service.

    Evaluates one or many features from provided market data inputs.
    Returns FeatureResult objects with value, source, freshness, and notes.

    All calculations are deterministic; no external exchange calls are made.
    Missing or insufficient data is explicitly reported, never silently zeroed.
    """

    def __init__(self, market_service: Optional[MarketStateService] = None):
        self.market_service = market_service or get_market_state_service()
        self._cache: Dict[str, FeatureResult] = {}
        self._metrics: Dict[str, Any] = {
            "total_calculations": 0,
            "cache_hits": 0,
            "cache_misses": 0,
            "insufficient_data": 0,
            "unavailable_data": 0,
        }

    def evaluate(self, spec_name: str, **inputs: Any) -> FeatureResult:
        """Evaluate a named feature.

        Args:
            spec_name: name from FEATURE_SPECS
            **inputs: feature-specific input dict

        Returns:
            FeatureResult with value and freshness state
        """
        spec = FEATURE_SPECS.get(spec_name)
        if spec is None:
            return FeatureResult(
                value=None,
                source="feature_engine",
                observation_time=time.time(),
                freshness="unavailable",
                notes=f"unknown feature: {spec_name}",
            )

        self._metrics["total_calculations"] += 1

        # Quick cache check (key based on spec + relevant input ids)
        cache_key = f"{spec_name}:{str(inputs)}"
        if cache_key in self._cache:
            self._metrics["cache_hits"] += 1
            return self._cache[cache_key]

        self._metrics["cache_misses"] += 1

        # Dispatch to the implementation
        impl_name = spec.impl
        impl = globals().get(impl_name)
        if impl is None:
            result = FeatureResult(
                value=None,
                source="feature_engine",
                observation_time=time.time(),
                freshness="unavailable",
                notes=f"implementation not found: {impl_name}",
            )
        else:
            try:
                result = impl(**inputs)
                # Enforce warmup: if result.freshness indicates insufficient data
                # and we have fewer observations than warmup, surface that.
                if spec.warmup > 0 and result.freshness == "insufficient_data":
                    result = FeatureResult(
                        value=result.value,
                        source=result.source,
                        observation_time=result.observation_time,
                        freshness="insufficient_data",
                        notes=f"{result.notes} (warmup={spec.warmup})",
                    )
            except Exception as exc:
                result = FeatureResult(
                    value=None,
                    source="feature_engine",
                    observation_time=time.time(),
                    freshness="unavailable",
                    notes=f"calculation error: {exc}",
                )

        self._cache[cache_key] = result
        return result

    def evaluate_all(self, spec_names: List[str], **shared_inputs: Any) -> Dict[str, FeatureResult]:
        """Evaluate multiple features, sharing common inputs.

        Args:
            spec_names: list of feature names
            **shared_inputs: inputs common to multiple features (e.g. pair_state)

        Returns:
            dict mapping spec_name -> FeatureResult
        """
        results: Dict[str, FeatureResult] = {}
        for name in spec_names:
            results[name] = self.evaluate(name, **shared_inputs)
        return results

    def metrics(self) -> Dict[str, Any]:
        """Return calculation metrics."""
        return dict(self._metrics)


# ---------------------------------------------------------------------------
# Convenience: evaluate from MarketPairState
# ---------------------------------------------------------------------------


def evaluate_from_market_state(
    pair_state: Optional[MarketPairState],
    feature_names: List[str],
) -> Dict[str, FeatureResult]:
    """Evaluate a set of features from a single MarketPairState.

    Args:
        pair_state: MarketPairState from Loop 12, or None
        feature_names: list of feature spec names

    Returns:
        dict of feature results
    """
    engine = FeatureEngine()
    results: Dict[str, FeatureResult] = {}

    # Build shared inputs from pair_state
    inputs: Dict[str, Any] = {}

    if pair_state is not None:
        inputs["pair_state"] = pair_state
        # Pre-compute features that use pair_state directly
        age = time.time() - pair_state.last_update if pair_state.last_update else float("inf")
        results["market_state"] = FeatureResult(
            value=pair_state.state,
            source="market_state",
            observation_time=time.time(),
            freshness=pair_state.classify(),
            notes=f"age={age:.1f}s",
        )
        results["best_bid"] = FeatureResult(
            value=pair_state.best_bid,
            source="market_state",
            observation_time=time.time(),
            freshness=pair_state.classify(),
            notes=f"age={age:.1f}s",
        )
        results["best_ask"] = FeatureResult(
            value=pair_state.best_ask,
            source="market_state",
            observation_time=time.time(),
            freshness=pair_state.classify(),
            notes=f"age={age:.1f}s",
        )
        results["spread_fraction"] = FeatureResult(
            value=(
                (pair_state.best_ask - pair_state.best_bid)
                / ((pair_state.best_bid + pair_state.best_ask) / Decimal("2"))
                if (pair_state.best_bid + pair_state.best_ask) > 0
                else None
            ),
            source="market_state",
            observation_time=time.time(),
            freshness=pair_state.classify(),
            notes=f"bid={pair_state.best_bid}, ask={pair_state.best_ask}",
        )

    # Evaluate remaining features
    for name in feature_names:
        result = engine.evaluate(name, **inputs)
        results[name] = result

    return results


# ---------------------------------------------------------------------------
# Exported symbols
# ---------------------------------------------------------------------------

__all__ = [
    "FeatureResult",
    "FeatureSpec",
    "FeatureEngine",
    "evaluate_from_market_state",
    "feature_market_state",
    "feature_best_bid",
    "feature_best_ask",
    "feature_spread_fraction",
    "feature_rsi",
    "feature_sma",
    "feature_bbwp",
    "feature_atr",
    "feature_relative_volume",
    "feature_volume_acceleration",
    "FEATURE_SPECS",
]
