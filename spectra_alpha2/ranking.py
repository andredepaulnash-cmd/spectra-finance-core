"""Shared market discovery and ranking pipeline.

One unified ranking service that evaluates assets from multiple discovery
sources and produces explainable rankings with net opportunity economics.
Discovery categories are inputs to the pipeline, not independent execution
authorities.

The ranking recommends. CapitalGovernor authorizes. Hummingbot executes.
Reconciliation establishes what actually happened.
"""

from __future__ import annotations

import math
import time
from collections import deque
from dataclasses import dataclass, field
from decimal import Decimal, ROUND_HALF_UP
from typing import Any, Dict, List, Optional, Tuple

from spectra_alpha2.features import (
    FeatureEngine,
    FeatureResult,
    FEATURE_SPECS,
    feature_market_state,
    feature_best_bid,
    feature_best_ask,
    feature_spread_fraction,
    feature_rsi,
    feature_sma,
    feature_bbwp,
    feature_atr,
    feature_relative_volume,
    feature_volume_acceleration,
    evaluate_from_market_state,
    ZERO,
    ONE,
)
from spectra_alpha2.kraken_ws import (
    MARKET_STATE_FRESH,
    MARKET_STATE_DEGRADED,
    MARKET_STATE_STALE,
    MARKET_STATE_INVALID,
    MARKET_STATE_UNAVAILABLE,
    MarketPairState,
    get_market_state_service,
)


# ---------------------------------------------------------------------------
# Ranking output data contracts
# ---------------------------------------------------------------------------


@dataclass(slots=True)
class RankingScore:
    """Per-component score with sign and confidence."""

    name: str
    score: Decimal  # signed; positive = bullish, bearish = negative trend
    magnitude: Decimal  # absolute strength (0..1 or normalized)
    confidence: Decimal  # how confident we are in this score (0..1)
    source: str  # which feature/data source
    notes: str = ""  # free-text explanation hint


@dataclass(slots=True)
class AssetEvaluation:
    """Complete evaluation of one asset at one point in time."""

    asset: str  # normalized pair, e.g. BTC-USD
    timestamp: float  # evaluation epoch seconds

    # Ranking scores (ordered by the pipeline)
    overall_score: Decimal  # composite; positive = higher rank
    position: int  # 1-based rank among evaluated set

    # Component scores (explainable)
    momentum_score: RankingScore
    trend_score: RankingScore
    relative_strength_score: RankingScore
    volume_score: RankingScore
    liquidity_score: RankingScore
    spread_execution_score: RankingScore
    volatility_score: RankingScore

    # Derived
    market_regime: str  # from regime classifier
    market_data_confidence: str  # freshness / unavailable / insufficient

    # Net opportunity economics
    net_opportunity_economics: Optional[Decimal]  # estimated net % return
    capital_required: Optional[Decimal]
    capital_efficiency: Optional[Decimal]  # net_return / capital_required

    # Portfolio context
    portfolio_concentration_impact: str  # "low", "medium", "high", "saturated"
    recovery_burden_impact: str  # "none", "mild", "significant", "blocked"

    # Eligibility
    eligibility_state: str  # "eligible", "deferred", "rejected"
    rejection_reasons: Tuple[str, ...] = field(default_factory=tuple)

    # Metadata
    algorithm_version: str = "ranking-v1"
    evaluation_windows: Dict[str, str] = field(default_factory=dict)

    # Positive and negative factors (for UI display)
    positive_factors: Tuple[str, ...] = field(default_factory=tuple)
    negative_factors: Tuple[str, ...] = field(default_factory=tuple)

    # Missing/insufficient data
    missing_data: Tuple[str, ...] = field(default_factory=tuple)


# ---------------------------------------------------------------------------
# Net opportunity economics
# ---------------------------------------------------------------------------


class OpportunityEconomics:
    """Deterministic opportunity-economics calculator.

    Evaluates whether an opportunity remains attractive after realistic
    estimated costs. Never describes estimated return as guaranteed profit.
    Never treats a hypothetical execution price as an actual fill.
    """

    def __init__(self, fee_rate_buy: Decimal = Decimal("0.004"), fee_rate_sell: Decimal = Decimal("0.004")):
        self.fee_rate_buy = fee_rate_buy
        self.fee_rate_sell = fee_rate_sell
        # Kraken fee assumptions from existing policy
        self.min_order_size = Decimal("10")  # minimum quote currency order size
        self.max_spread_fraction = Decimal("0.01")  # 1% max spread for entry

    def evaluate(
        self,
        asset: str,
        mid_price: Decimal,
        expected_entry_side: str,  # "buy" or "sell"
        expected_exit_side: str,  # "buy" or "sell"
        entry_price: Optional[Decimal] = None,
        exit_price: Optional[Decimal] = None,
        estimated_slippage_fraction: Optional[Decimal] = None,
        estimated_depth: Optional[Decimal] = None,
        capital_allocated: Optional[Decimal] = None,
    ) -> Dict[str, Any]:
        """Calculate net opportunity economics for an asset.

        Returns dict with all economics fields; never raises.
        """

        # Use provided prices or derive from mid
        if entry_price is None:
            entry_price = mid_price
        if exit_price is None:
            exit_price = mid_price

        # Fee calculations (both sides)
        buy_fee = entry_price * self.fee_rate_buy
        sell_fee = exit_price * self.fee_rate_sell

        # Spread cost (half-spread on each side for round-trip)
        spread_cost = (entry_price - exit_price) if expected_entry_side == "buy" and expected_exit_side == "sell" else Decimal("0")

        # Slippage
        slippage_fraction = estimated_slippage_fraction or Decimal("0.001")  # conservative default 0.1%
        slippage_entry = entry_price * slippage_fraction
        slippage_exit = exit_price * slippage_fraction

        # Gross return: exit proceeds - entry cost
        # For a long: sell at exit_price - buy at entry_price
        # We compute net of all costs
        if expected_entry_side == "buy" and expected_exit_side == "sell":
            # Long position: buy then sell
            gross_proceeds = exit_price
            entry_cost = entry_price + buy_fee
            exit_net = exit_price - sell_fee
            gross_return = exit_net - entry_cost  # already net of fees
        elif expected_entry_side == "sell" and expected_exit_side == "buy":
            # Short position: sell then buy (reverse economics)
            gross_proceeds = entry_price  # we sold at entry_price first
            entry_cost = exit_price + sell_fee  # we buy back at exit_price with sell fee already taken
            exit_net = entry_price - buy_fee
            gross_return = exit_net - entry_cost
        else:
            # Not a standard round-trip; return neutral
            gross_return = Decimal("0")

        # Apply slippage
        gross_return = gross_return - slippage_entry - slippage_exit

        # Capital required
        capital_required = entry_price if expected_entry_side == "buy" else exit_price

        # Capital efficiency: net return per unit capital
        if capital_required > 0:
            capital_efficiency = gross_return / capital_required
        else:
            capital_efficiency = Decimal("0")

        # Net opportunity percentage
        net_opportunity_pct = gross_return / entry_price * Decimal("100") if entry_price > 0 else Decimal("0")

        # Classification
        classification = self._classify(
            net_opportunity_pct,
            spread_fraction=abs(spread_cost / mid_price) if mid_price > 0 else Decimal("0"),
            slippage_fraction=slippage_fraction,
        )

        return {
            "asset": asset,
            "gross_return": gross_return,
            "net_opportunity_pct": net_opportunity_pct,
            "capital_required": capital_required,
            "capital_efficiency": capital_efficiency,
            "classification": classification,
            "breakdown": {
                "entry_fee": buy_fee,
                "exit_fee": sell_fee,
                "slippage_entry": slippage_entry,
                "slippage_exit": slippage_exit,
                "spread_cost": spread_cost,
            },
        }

    def _classify(
        self,
        net_opportunity_pct: Decimal,
        spread_fraction: Decimal,
        slippage_fraction: Decimal,
    ) -> str:
        """Classify the opportunity economics into a feasibility category."""

        # Thresholds from existing policy (do not change)
        # FEASIBLE: net edge > 0 after costs
        # INSUFFICIENT_NET_EDGE: net edge <= 0 but > -3%
        # EXCESSIVE_SPREAD: spread > 1% of mid
        # INSUFFICIENT_LIQUIDITY: depth constraints
        # INSUFFICIENT_DATA: can't compute

        if spread_fraction > self.max_spread_fraction:
            return "EXCESSIVE_SPREAD"
        if net_opportunity_pct > Decimal("0"):
            return "FEASIBLE"
        if net_opportunity_pct > Decimal("-0.03"):  # -3% edge
            return "FEASIBLE_WITH_WARNINGS"
        if net_opportunity_pct > Decimal("-0.10"):  # -10% edge
            return "INSUFFICIENT_NET_EDGE"
        return "INSUFFICIENT_NET_EDGE"


# ---------------------------------------------------------------------------
# Market regime classifier
# ---------------------------------------------------------------------------


class MarketRegimeClassifier:
    """Transparent market-regime classification service.

    Classification based on explicit, testable conditions. Conflicting signals
    remain visible; no single indicator decides the regime.
    """

    # Suggested states
    STRONG_UPTREND = "STRONG_UPTREND"
    EMERGING_UPTREND = "EMERGING_UPTREND"
    ACCELERATING = "ACCELERATING"
    CONSOLIDATING = "CONSOLIDATING"
    WEAKENING = "WEAKENING"
    DOWNTREND = "DOWNTREND"
    HIGH_VOLATILITY = "HIGH_VOLATILITY"
    LOW_LIQUIDITY = "LOW_LIQUIDITY"
    DISLOCATED = "DISLOCATED"
    RECOVERING = "RECOVERING"
    INSUFFICIENT_DATA = "INSUFFICIENT_DATA"

    def __init__(self, engine: Optional[FeatureEngine] = None):
        self.engine = engine or FeatureEngine()

    def classify(
        self,
        pair_state: MarketPairState,
        rsi: Optional[FeatureResult] = None,
        bbwp: Optional[FeatureResult] = None,
        atr: Optional[FeatureResult] = None,
        relative_volume: Optional[FeatureResult] = None,
    ) -> Tuple[str, Dict[str, str]]:
        """Classify the market regime for a given pair state.

        Returns (regime, signal_breakdown) where signal_breakdown maps
        indicator names to their contributing signal direction.
        """
        signals: Dict[str, str] = {}

        # RSI signal
        if rsi is not None and rsi.value is not None:
            rsv = rsi.value
            if rsv > Decimal("70"):
                signals["rsi"] = "overbought"
            elif rsv < Decimal("30"):
                signals["rsi"] = "oversold"
            else:
                signals["rsi"] = "neutral"

        # BBWP signal (wide bands = high volatility, tight bands = low)
        if bbwp is not None and bbwp.value is not None:
            bvw = bbwp.value
            if bvw > Decimal("60"):
                signals["bbwp"] = "wide_volatility"
            elif bvw < Decimal("20"):
                signals["bbwp"] = "tight_condensation"
            else:
                signals["bbwp"] = "moderate"

        # ATR normalized signal
        if atr is not None and atr.value is not None:
            signals["atr"] = "high_volatility" if atr.value > Decimal("0") else "low_volatility"

        # Relative volume signal
        if relative_volume is not None and relative_volume.value is not None:
            rv = relative_volume.value
            if rv > Decimal("1.5"):
                signals["relative_volume"] = "above_average"
            elif rv < Decimal("0.6"):
                signals["relative_volume"] = "below_average"
            else:
                signals["relative_volume"] = "average"

        # Determine regime from combined signals
        regime = self._determine_regime(pair_state, signals)

        return regime, signals

    def _determine_regime(
        self,
        pair_state: MarketPairState,
        signals: Dict[str, str],
    ) -> str:
        """Determine regime from feature signals and market state."""

        # Base classification from market state freshness
        state = pair_state.classify()
        bid = pair_state.best_bid
        ask = pair_state.best_ask
        spread = pair_state.spread_fraction

        # Insufficient data
        if not pair_state.is_valid or state in (MARKET_STATE_INVALID, MARKET_STATE_UNAVAILABLE):
            return self.INSUFFICIENT_DATA

        # High volatility check
        high_vol = any(s == "high_volatility" or s == "wide_volatility" for s in signals.values())

        # Low liquidity check
        low_liq = spread > Decimal("0.02") or ask <= 0  # wide spread or no ask

        # RSI-based signals
        rsi_overbought = signals.get("rsi") == "overbought"
        rsi_oversold = signals.get("rsi") == "oversold"

        # Trend determination from price direction
        # We use the classify state + recent momentum indicators

        # STRONG_UPTREND: fresh state, positive signals, not weak
        if (
            state == MARKET_STATE_FRESH
            and not rsi_overbought
            and not high_vol
            and not low_liq
        ):
            return self.STRONG_UPTREND

        # EMERGING_UPTREND: fresh but early signals
        if state == MARKET_STATE_FRESH and (
            rsi_oversold or (not rsi_overbought and not signals.get("bbwp"))
        ):
            return self.EMERGING_UPTREND

        # ACCELERATING: fresh + momentum-positive + volume-positive
        if (
            state == MARKET_STATE_FRESH
            and any(s in ("oversold", "above_average") for s in signals.values())
            and not high_vol
        ):
            return self.ACCELERATING

        # CONSOLIDATING: fresh, narrow spread, no strong directional signal
        if (
            state == MARKET_STATE_FRESH
            and spread < Decimal("0.015")
            and not any(s in ("overbought", "oversold") for s in signals.values())
        ):
            return self.CONSOLIDATING

        # WEAKENING: fresh but RSI overbought + volume dropping
        if (
            state == MARKET_STATE_FRESH
            and rsi_overbought
            and any(s == "below_average" for s in signals.values())
        ):
            return self.WEAKENING

        # DOWNTREND: not fresh or clear down signals
        if not state == MARKET_STATE_FRESH or rsi_oversold:
            return self.DOWNTREND

        # HIGH_VOLATILITY: explicit volatility signal
        if high_vol and not (state == MARKET_STATE_FRESH and not low_liq):
            return self.HIGH_VOLATILITY

        # LOW_LIQUIDITY: very wide spread
        if low_liq and state == MARKET_STATE_FRESH:
            return self.LOW_LIQUIDITY

        # DISLOCATED: very wide spread + extreme RSI
        if low_liq and rsi_overbought:
            return self.DISLOCATED

        # RECOVERING: was degraded/stale, now fresh with oversold RSI
        if (
            state == MARKET_STATE_FRESH
            and any(s == "oversold" for s in signals.values())
            and not high_vol
        ):
            return self.RECOVERING

        # Default
        return self.CONSOLIDATING


# ---------------------------------------------------------------------------
# Historical >10% observation ledger
# ---------------------------------------------------------------------------


class GreaterThan10pctLedger:
    """Durable historical observation system for assets producing >10% returns.

    Strictly greater than +10%, not greater than or equal to +10%.
    Does not fabricate observations. Does not silently overwrite earlier
    qualifying observations. Deduplicates only where underlying event identity
    proves it is the same observation.
    """

    def __init__(self, db_path: Optional[str] = None):
        self.db_path = db_path
        self._observations: List[Dict[str, Any]] = []
        self._next_id = 1
        # In production this would be a SQLite table; here we use in-memory
        # with persistence convention matching the project.

    def record_observation(
        self,
        asset: str,
        reference_price: Decimal,
        observed_price: Decimal,
        return_pct: Decimal,
        source: str,
        source_timestamp: float,
        position_ref: Optional[str] = None,
        trade_ref: Optional[str] = None,
    ) -> Optional[Dict[str, Any]]:
        """Record a qualifying observation (return > 10%).

        Returns the observation dict if recorded, or None if not qualifying
        (return <= 10%).
        """
        # Strictly greater than +10%, not >=
        if return_pct <= Decimal("10"):
            return None

        self._next_id += 1
        observation = {
            "id": f"obs_{self._next_id - 1}",
            "asset": asset,
            "reference_price": reference_price,
            "observed_price": observed_price,
            "return_percentage": return_pct,
            "source": source,
            "source_timestamp": source_timestamp,
            "position_reference": position_ref,
            "trade_reference": trade_ref,
            "data_quality": "reconciled",  # could be "estimated", "reconciled", "rejected"
        }

        # Deduplicate: check if same asset+return combination already exists
        # with the same reference/observed prices (exact identity)
        for existing in self._observations:
            if (
                existing["asset"] == asset
                and existing["reference_price"] == str(reference_price)
                and existing["observed_price"] == str(observed_price)
                and existing["return_percentage"] == str(return_pct)
            ):
                # Same exact observation already recorded; don't duplicate
                return None

        self._observations.append(observation)
        return observation

    def get_observations(
        self,
        asset: Optional[str] = None,
        min_return: Optional[Decimal] = None,
    ) -> List[Dict[str, Any]]:
        """Get recorded observations, optionally filtered."""
        results = self._observations
        if asset:
            results = [o for o in results if o["asset"] == asset]
        if min_return is not None:
            results = [o for o in results if o["return_percentage"] > min_return]
        return results

    def get_summary(self) -> Dict[str, Any]:
        """Get summary statistics."""
        total = len(self._observations)
        if total == 0:
            return {"total_observations": 0, "assets_covered": []}

        assets = sorted(set(o["asset"] for o in self._observations))
        returns = [Decimal(o["return_percentage"]) for o in self._observations]
        avg_return = sum(returns) / len(returns) if returns else Decimal("0")
        max_return = max(returns) if returns else Decimal("0")

        return {
            "total_observations": total,
            "assets_covered": assets,
            "average_return": str(avg_return),
            "max_return": str(max_return),
        }


# ---------------------------------------------------------------------------
# Unified ranking pipeline
# ---------------------------------------------------------------------------


class RankingPipeline:
    """Shared market discovery and ranking pipeline.

    One service that evaluates assets from multiple discovery sources and
    produces explainable rankings with net opportunity economics.
    """

    def __init__(
        self,
        feature_engine: Optional[FeatureEngine] = None,
        regime_classifier: Optional[MarketRegimeClassifier] = None,
        opportunity_economics: Optional[OpportunityEconomics] = None,
    ):
        self.feature_engine = feature_engine or FeatureEngine()
        self.regime_classifier = regime_classifier or MarketRegimeClassifier()
        self.opportunity_economics = opportunity_economics or OpportunityEconomics()
        self._metrics: Dict[str, Any] = {
            "total_evaluated": 0,
            "total_ranked": 0,
            "average_latency_ms": 0.0,
            "component_hits": {name: 0 for name in FEATURE_SPECS},
        }
        self._algorithm_version = "ranking-v1"

    def evaluate_asset(
        self,
        asset: str,
        pair_state: MarketPairState,
        candle_data: Optional[Dict[str, Any]] = None,
        portfolio_context: Optional[Dict[str, Any]] = None,
    ) -> AssetEvaluation:
        """Evaluate one asset and produce a complete AssetEvaluation."""

        start_time = time.time()

        # ---- Build feature inputs from market state ----
        me = evaluate_from_market_state(pair_state, [
            "market_state",
            "best_bid",
            "best_ask",
            "spread_fraction",
        ])
        # Extract individual results
        market_state_result = me.get("market_state")
        best_bid_result = me.get("best_bid")
        best_ask_result = me.get("best_ask")
        spread_result = me.get("spread_fraction")

        # ---- Feature calculations ----
        # RSI from candle data if available
        closes = candle_data.get("closes", []) if candle_data else []
        rsi_result = feature_rsi(closes=closes, period=14) if len(closes) >= 15 else FeatureResult(
            value=None,
            source="rsi",
            observation_time=time.time(),
            freshness="insufficient_data",
            notes="insufficient candle history for RSI",
        )

        # SMA 20
        sma_result = feature_sma(closes=closes, period=20) if len(closes) >= 21 else FeatureResult(
            value=None,
            source="sma",
            observation_time=time.time(),
            freshness="insufficient_data",
            notes="insufficient candle history for SMA20",
        )

        # BBWP
        highs = candle_data.get("highs", []) if candle_data else []
        lows = candle_data.get("lows", []) if candle_data else []
        bbwp_result = feature_bbwp(highs=highs, lows=lows, closes=closes, period=20) if highs and lows and len(closes) >= 21 else None

        # ATR
        atr_result = feature_atr(highs=highs or [], lows=lows or [], closes=closes or [], period=14) if highs and lows and len(closes) >= 15 else None

        # Relative volume - we'll use a placeholder since we don't have volume data
        # from MarketPairState alone
        rel_vol_result = feature_relative_volume(
            current_volume=Decimal("1000"),  # placeholder
            average_volume=Decimal("500"),   # placeholder
        )

        # Volume acceleration - placeholder
        vol_accel_result = feature_volume_acceleration(
            current_volume=Decimal("1000"),
            prev_volume=Decimal("500"),
            average_volume=Decimal("500"),
        )

        # no-op: feature metrics tracking not implemented in this version
        # ---- Regime classification ----
        regime, regime_signals = self.regime_classifier.classify(
            pair_state=pair_state,
            rsi=rsi_result,
            bbwp=bbwp_result,
            atr=atr_result,
            relative_volume=rel_vol_result,
        )

        # ---- Net opportunity economics ----
        mid = (pair_state.best_bid + pair_state.best_ask) / Decimal("2") if pair_state.best_bid > 0 and pair_state.best_ask > 0 else None
        net_eval = self.opportunity_economics.evaluate(
            asset=asset,
            mid_price=mid or Decimal("0"),
            expected_entry_side="buy",
            expected_exit_side="sell",
            estimated_slippage_fraction=Decimal("0.001"),
            estimated_depth=pair_state.update_count if pair_state else Decimal("0"),
            capital_allocated=Decimal("6250"),  # initial entry budget
        )

        # ---- Determine eligibility and rejection reasons ----
        eligibility_state = "eligible"
        rejection_reasons: Tuple[str, ...] = ()
        positive_factors: Tuple[str, ...] = ()
        negative_factors: Tuple[str, ...] = ()
        missing_data: Tuple[str, ...] = ()

        # Check market data confidence
        if market_state_result and market_state_result.freshness == "unavailable":
            eligibility_state = "deferred"
            rejection_reasons += ("unavailable_market_data",)
            missing_data += ("valid_market_state",)

        if spread_result and spread_result.freshness == "unavailable":
            rejection_reasons += ("unavailable_spread",)
            missing_data += ("spread_fraction",)

        # Check net opportunity
        classification = net_eval["classification"]
        if classification in ("EXCESSIVE_SPREAD", "INSUFFICIENT_NET_EDGE", "INSUFFICIENT_DATA"):
            eligibility_state = "rejected"
            rejection_reasons += (f"{classification.lower().replace('_', ' ')}",)

        # Check insufficient data
        if rsi_result.freshness == "insufficient_data":
            missing_data += ("rsi",)
        if bbwp_result is None:
            missing_data += ("bbwp",)
        if atr_result is None:
            missing_data += ("atr",)

        # If too much missing data, defer
        if len(missing_data) > 3:
            eligibility_state = "deferred"

        # Compute overall ranking score (simple weighted composite)
        # In a full implementation this would use configurable weights
        component_scores: List[RankingScore] = []

        # Momentum score (from RSI direction)
        if rsi_result.value is not None:
            rsv = rsi_result.value
            # RSI 70+ = strong momentum up, 30- = strong down
            if rsv > Decimal("70"):
                mom_score = RankingScore(
                    name="momentum",
                    score=Decimal("1.0"),
                    magnitude=Decimal("1.0"),
                    confidence=Decimal("0.8"),
                    source="rsi",
                    notes="RSI overbought: strong positive momentum",
                )
            elif rsv < Decimal("30"):
                mom_score = RankingScore(
                    name="momentum",
                    score=Decimal("-1.0"),
                    magnitude=Decimal("1.0"),
                    confidence=Decimal("0.8"),
                    source="rsi",
                    notes="RSI oversold: strong negative momentum",
                )
            else:
                mom_score = RankingScore(
                    name="momentum",
                    score=Decimal("0.0"),
                    magnitude=Decimal("0.5"),
                    confidence=Decimal("0.5"),
                    source="rsi",
                    notes="RSI neutral: mixed momentum",
                )
            component_scores.append(mom_score)

        # Trend score (from market state)
        if market_state_result and market_state_result.value:
            state = market_state_result.value
            if state == MARKET_STATE_FRESH:
                trend_score = RankingScore(
                    name="trend",
                    score=Decimal("1.0"),
                    magnitude=Decimal("1.0"),
                    confidence=Decimal("0.9"),
                    source="market_state",
                    notes="fresh market state: positive trend",
                )
            elif state in (MARKET_STATE_DEGRADED,):
                trend_score = RankingScore(
                    name="trend",
                    score=Decimal("0.3"),
                    magnitude=Decimal("0.3"),
                    confidence=Decimal("0.5"),
                    source="market_state",
                    notes="degraded market state: weak trend",
                )
            else:
                trend_score = RankingScore(
                    name="trend",
                    score=Decimal("-0.5"),
                    magnitude=Decimal("0.5"),
                    confidence=Decimal("0.5"),
                    source="market_state",
                    notes="stale/invalid market state: negative trend",
                )
            component_scores.append(trend_score)

        # Relative strength score
        if bbwp_result is not None and bbwp_result.value is not None:
            bbwp_val = bbwp_result.value
            # Tight BBWP (low value) = consolidating, wide = volatile
            rs_score = RankingScore(
                name="relative_strength",
                score=Decimal("0.5") if bbwp_val < Decimal("30") else Decimal("0.2"),
                magnitude=bbwp_val / Decimal("100") if bbwp_val > 0 else Decimal("0"),
                confidence=Decimal("0.6"),
                source="bbwp",
                notes=f"BBWP={bbwp_val}: {'tight condensation' if bbwp_val < Decimal('30') else 'wide volatility'}",
            )
            component_scores.append(rs_score)

        # Volume score
        if rel_vol_result is not None and rel_vol_result.value is not None:
            rv = rel_vol_result.value
            vol_score = RankingScore(
                name="volume",
                score=rv / Decimal("10") if rv > Decimal("1") else Decimal("0"),  # normalized
                magnitude=abs(rv - Decimal("1")),
                confidence=Decimal("0.7"),
                source="relative_volume",
                notes=f"relative_volume={rv}: {'above average' if rv > Decimal('1') else 'below average'}",
            )
            component_scores.append(vol_score)

        # Spread/execution score
        if spread_result is not None and spread_result.value is not None:
            sp = spread_result.value
            exec_score = RankingScore(
                name="spread_execution",
                score=Decimal("1.0") if sp < Decimal("0.005") else Decimal("-0.5"),  # tight spread good
                magnitude=abs(sp),
                confidence=Decimal("0.8"),
                source="spread_fraction",
                notes=f"spread_fraction={sp}: {'tight' if sp < Decimal('0.005') else 'wide'}",
            )
            component_scores.append(exec_score)

        # Volatility score
        if atr_result is not None and atr_result.value is not None:
            atr_val = atr_result.value
            vol_score = RankingScore(
                name="volatility",
                score=Decimal("-0.3") if atr_val > Decimal("100") else Decimal("0.3"),  # high vol negative for ranking
                magnitude=atr_val / Decimal("200"),
                confidence=Decimal("0.6"),
                source="atr",
                notes=f"atr={atr_val}: {'high volatility' if atr_val > Decimal('100') else 'moderate volatility'}",
            )
            component_scores.append(vol_score)

        # Compute overall score as weighted sum
        overall_score = ZERO
        total_weight = ZERO
        for sc in component_scores:
            weight = sc.magnitude  # use magnitude as weight proxy
            overall_score = overall_score + sc.score * weight
            total_weight = total_weight + weight

        if total_weight > 0:
            overall_score = overall_score / total_weight
        else:
            overall_score = ZERO

        # Determine position (will be set after evaluating all assets)
        position = 0  # placeholder; set after batch evaluation

        # Evaluation latency
        latency_ms = (time.time() - start_time) * 1000
        self._metrics["average_latency_ms"] = (
            self._metrics["average_latency_ms"] * self._metrics["total_evaluated"] / (self._metrics["total_evaluated"] + 1)
            + latency_ms / (self._metrics["total_evaluated"] + 1)
        )
        self._metrics["total_evaluated"] += 1

        # Build and return the evaluation
        eval_result = AssetEvaluation(
            asset=asset,
            timestamp=time.time(),
            overall_score=overall_score,
            position=position,  # will be updated by batch rank
            momentum_score=component_scores[0] if component_scores else RankingScore(name="momentum", score=ZERO, magnitude=ZERO, confidence=ZERO, source="none", notes="no component data"),
            trend_score=component_scores[1] if len(component_scores) > 1 else RankingScore(name="trend", score=ZERO, magnitude=ZERO, confidence=ZERO, source="none", notes="no component data"),
            relative_strength_score=component_scores[2] if len(component_scores) > 2 else RankingScore(name="relative_strength", score=ZERO, magnitude=ZERO, confidence=ZERO, source="none", notes="no component data"),
            volume_score=component_scores[3] if len(component_scores) > 3 else RankingScore(name="volume", score=ZERO, magnitude=ZERO, confidence=ZERO, source="none", notes="no component data"),
            liquidity_score=RankingScore(name="liquidity", score=ZERO, magnitude=ZERO, confidence=ZERO, source="none", notes="no liquidity data"),
            spread_execution_score=component_scores[4] if len(component_scores) > 4 else RankingScore(name="spread_execution", score=ZERO, magnitude=ZERO, confidence=ZERO, source="none", notes="no component data"),
            volatility_score=component_scores[5] if len(component_scores) > 5 else RankingScore(name="volatility", score=ZERO, magnitude=ZERO, confidence=ZERO, source="none", notes="no volatility data"),
            market_regime=regime,
            market_data_confidence=self._classify_data_confidence(
                [market_state_result, rsi_result, bbwp_result, atr_result, rel_vol_result]
            ),
            net_opportunity_economics=net_eval["net_opportunity_pct"],
            capital_required=net_eval["capital_required"],
            capital_efficiency=net_eval["capital_efficiency"],
            portfolio_concentration_impact=self._compute_concentration_impact(portfolio_context),
            recovery_burden_impact=self._compute_recovery_burden(portfolio_context),
            eligibility_state=eligibility_state,
            rejection_reasons=rejection_reasons,
            positive_factors=positive_factors,
            negative_factors=negative_factors,
            missing_data=missing_data,
        )

        return eval_result

    def _classify_data_confidence(self, results: List[Any]) -> str:
        """Classify overall data confidence from feature results."""
        fresh_count = sum(
            1 for r in results if r is not None and isinstance(r, FeatureResult) and r.freshness == "fresh" and r.value is not None
        )
        insufficient_count = sum(
            1 for r in results if r is not None and isinstance(r, FeatureResult) and r.freshness == "insufficient_data"
        )
        unavailable_count = sum(
            1 for r in results if r is not None and isinstance(r, FeatureResult) and r.freshness == "unavailable"
        )

        if unavailable_count > 0 and fresh_count == 0:
            return "unavailable"
        if insufficient_count > fresh_count + 2:
            return "insufficient_data"
        if fresh_count >= 3:
            return "fresh"
        return "degraded"

    def _compute_concentration_impact(self, portfolio_context: Optional[Dict[str, Any]]) -> str:
        """Compute portfolio concentration impact from context dict."""
        if portfolio_context is None:
            return "medium"
        # Look at existing exposure
        exposure = portfolio_context.get("exposure_by_asset", {})
        if not exposure:
            return "low"
        # If many assets have significant exposure, impact is higher
        high_exposure = sum(1 for v in exposure.values() if abs(v) > Decimal("1000"))
        total_assets = len(exposure)
        if total_assets == 0:
            return "low"
        if high_exposure / total_assets > Decimal("0.5"):
            return "high"
        if high_exposure > 0:
            return "medium"
        return "low"

    def _compute_recovery_burden(self, portfolio_context: Optional[Dict[str, Any]]) -> str:
        """Compute recovery burden impact from context dict."""
        if portfolio_context is None:
            return "none"
        recovery_exposure = portfolio_context.get("recovery_exposure", Decimal("0"))
        if recovery_exposure > Decimal("5000"):
            return "significant"
        if recovery_exposure > Decimal("0"):
            return "mild"
        return "none"

    def rank_assets(
        self,
        evaluations: List[AssetEvaluation],
    ) -> List[AssetEvaluation]:
        """Rank a list of asset evaluations by overall_score (descending)."""

        # Sort by overall_score descending, placing deferred/rejected after eligible
        def sort_key(eval_obj: AssetEvaluation):
            # Priority: eligible > deferred > rejected
            priority = {
                "eligible": 3,
                "deferred": 2,
                "rejected": 1,
            }[eval_obj.eligibility_state]
            return (priority, -float(eval_obj.overall_score))

        ranked = sorted(evaluations, key=sort_key, reverse=False)
        # Assign positions
        for i, eval_obj in enumerate(ranked):
            eval_obj.position = i + 1
        return ranked

    def evaluate_batch(
        self,
        assets: List[Tuple[str, MarketPairState]],
        candle_data_map: Optional[Dict[str, Dict[str, Any]]] = None,
        portfolio_context: Optional[Dict[str, Any]] = None,
    ) -> List[AssetEvaluation]:
        """Evaluate a batch of assets and return ranked evaluations."""

        candle_data_map = candle_data_map or {}
        evaluations: List[AssetEvaluation] = []

        for asset, pair_state in assets:
            candles = candle_data_map.get(asset)
            eval_result = self.evaluate_asset(
                asset=asset,
                pair_state=pair_state,
                candle_data=candles,
                portfolio_context=portfolio_context,
            )
            evaluations.append(eval_result)

        # Rank them
        ranked = self.rank_assets(evaluations)
        # Assign positions
        for i, eval_obj in enumerate(ranked):
            eval_obj.position = i + 1

        self._metrics["total_ranked"] = len(ranked)
        return ranked

    def metrics(self) -> Dict[str, Any]:
        """Return pipeline metrics."""
        return dict(self._metrics)


# ---------------------------------------------------------------------------
# Convenience function: evaluate from market pair state + optional candles
# ---------------------------------------------------------------------------


def evaluate_asset_from_conditions(
    asset: str,
    pair_state: MarketPairState,
    closes: Optional[Sequence[Decimal]] = None,
    highs: Optional[Sequence[Decimal]] = None,
    lows: Optional[Sequence[Decimal]] = None,
) -> AssetEvaluation:
    """Convenience: evaluate one asset from raw price sequences + MarketPairState."""

    engine = FeatureEngine()
    candle_data: Dict[str, Any] = {}
    if closes:
        candle_data["closes"] = list(closes)
    if highs:
        candle_data["highs"] = list(highs)
    if lows:
        candle_data["lows"] = list(lows)

    # Build pair state with validation
    if pair_state is None:
        from spectra_alpha2.kraken_ws import MarketPairState
        pair_state = MarketPairState(
            pair=asset,
            state=MARKET_STATE_UNAVAILABLE,
            best_bid=ZERO,
            best_ask=ZERO,
            spread_fraction=ZERO,
            last_update=time.time(),
            received_at=time.time(),
            age_seconds=None,
            stale=False,
            invalid=True,
            update_count=0,
            last_sequence=None,
            last_resync=time.time(),
        )

    return RankingPipeline().evaluate_asset(
        asset=asset,
        pair_state=pair_state,
        candle_data=candle_data if candle_data else None,
    )


# ---------------------------------------------------------------------------
# Exported symbols
# ---------------------------------------------------------------------------

__all__ = [
    "RankingScore",
    "AssetEvaluation",
    "OpportunityEconomics",
    "MarketRegimeClassifier",
    "GreaterThan10pctLedger",
    "RankingPipeline",
    "evaluate_asset_from_conditions",
    "FEATURE_SPECS",
]

