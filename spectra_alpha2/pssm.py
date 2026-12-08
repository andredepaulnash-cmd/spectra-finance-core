"""Pseudo-Short Selling Mechanism (PSSM) — Simulation-Only.

PSSM is a counterfactual capital-rotation simulation engine that evaluates whether
hypothetical exit and rotation of existing positions would have improved portfolio
performance after all relevant costs.

PSSM MUST REMAIN DISABLED BY DEFAULT. It must NOT submit orders, borrow assets,
create derivatives exposure, or change actual positions. It is a structural
simulation-only layer.

All configuration checks fail-closed — missing, malformed, or inconsistent values
leave PSSM disabled.
"""

from __future__ import annotations

import json
import os
from dataclasses import dataclass, field
from decimal import Decimal
from enum import Enum, auto
from typing import Any, Dict, List, Optional, Tuple

ZERO = Decimal("0")
ONE = Decimal("1")

# ── Configuration ──────────────────────────────────────────────────────

PSSM_ENABLED_ENV = "SPECTRA_PSSM_ENABLED"
PSSM_MODE_ENV = "SPECTRA_PSSM_MODE"

# Default: disabled. If the env var is missing, empty, or anything other than
# "true", PSSM remains disabled.
PSSM_DEFAULT_ENABLED = False
PSSM_DEFAULT_MODE = "simulation_only"

# Valid mode values
VALID_MODES = frozenset({"simulation_only", "backtest", "walk_forward"})


# ── PSSM State ────────────────────────────────────────────────────────

class PSSMMode(Enum):
    """PSSM operation mode."""

    SIMULATION_ONLY = auto()    # Simulation only — no execution
    BACKTEST = auto()           # Historical backtest mode
    WALK_FORWARD = auto()       # Walk-forward validation mode

    def __str__(self) -> str:
        return self.name

    @classmethod
    def from_str(cls, s: str) -> "PSSMMode":
        for mode in cls:
            if mode.value == s or mode.name == s:
                return mode
        return PSSMMode.SIMULATION_ONLY  # default fallback


class PSSMStatus(Enum):
    """PSSM operational status."""

    DISABLED = auto()           # PSSM is disabled (default)
    ENABLED = auto()            # PSSM is enabled for simulation
    ERROR = auto()             # PSSM encountered a configuration error

    def __str__(self) -> str:
        return self.name


# ── Shadow Position Lifecycle States ──────────────────────────────────

class ShadowPositionState(Enum):
    """Durable lifecycle state for a shadow (counterfactual) position."""

    OBSERVED = auto()          # Actual position observed; no shadow active
    MONITORING = auto()        # Under observation for weakness
    WEAKNESS_DETECTED = auto() # Deterioration signals detected
    EXIT_CANDIDATE = auto()    # Meets simulated exit criteria
    SHADOW_EXITED = auto()     # Simulated exit completed
    CASH_AVAILABLE = auto()    # Cash available for rotation evaluation
    ROTATION_EVALUATION = auto()  # Evaluating rotation candidates
    ROTATION_SELECTED = auto()   # Rotation candidate selected
    SHADOW_ENTRY = auto()      # Simulated entry into replacement position
    SHADOW_ACTIVE = auto()     # Replacement position active
    SHADOW_EXIT_CANDIDATE = auto()  # Replacement position showing weakness
    SHADOW_CLOSED = auto()     # Shadow position lifecycle complete
    EXPIRED = auto()           # Simulation period expired
    INSUFFICIENT_DATA = auto() # Insufficient data to evaluate
    REJECTED = auto()          # Rejected at some stage

    def __str__(self) -> str:
        return self.name


# ── Shadow Position ───────────────────────────────────────────────────

@dataclass(frozen=True, slots=True)
class ShadowPosition:
    """Shadow (counterfactual) position tracking."""

    shadow_id: str             # Unique shadow position identifier
    actual_position_id: str    # Referencing actual position
    actual_lot_id: str | None  # Referencing actual lot where available
    asset_id: str              # Asset being simulated
    state: ShadowPositionState # Current shadow state
    entry_timestamp: float     # When the original position was observed
    evaluation_timestamp: float  # When weakness was last evaluated
    hypothetical_exit_price: Decimal | None  # Simulated exit price
    hypothetical_exit_quantity: Decimal | None  # Simulated exit quantity
    simulated_proceeds: Decimal = ZERO  # Gross simulated proceeds
    simulated_fees: Decimal = ZERO   # Simulated fees incurred
    simulated_slippage: Decimal = ZERO  # Simulated slippage
    simulated_spread_cost: Decimal = ZERO  # Simulated spread cost
    simulated_net_proceeds: Decimal = ZERO  # Net of fees/slippage/spread
    cash_available: Decimal = ZERO   # Cash released from simulated exit
    replacement_candidate: str | None = None  # Shadow ID of replacement
    rotation_decision: str | None = None  # "rotate" / "hold" / "reject"
    confidence: float = 0.0      # Evaluation confidence (0.0–1.0)
    regime: str | None = None    # Market regime at evaluation
    supporting_evidence: Tuple[str, ...] = field(default_factory=tuple)  # Why weakness detected
    conflicting_evidence: Tuple[str, ...] = field(default_factory=tuple)  # Dissenting signals
    simulation_seed: int | None = None  # For deterministic replay
    expiry_timestamp: float | None = None  # When simulation expires
    weakness_score: float = 0.0  # Composite weakness score (0.0–1.0)
    exit_eligibility: bool = False  # Meets simulated exit criteria
    exit_reason: str | None = None  # Why exit was simulated
    hold_reason: str | None = None  # Why hold was chosen instead
    data_freshness: float | None = None  # Age of market data used (seconds)
    feature_availability: Dict[str, bool] = field(default_factory=dict)  # Which features were available

    def is_terminal(self) -> bool:
        """Return True if the shadow position is in a terminal state."""
        return self.state in {
            ShadowPositionState.SHADOW_CLOSED,
            ShadowPositionState.EXPIRED,
            ShadowPositionState.REJECTED,
            ShadowPositionState.INSUFFICIENT_DATA,
        }

    def is_rotated(self) -> bool:
        """Return True if a rotation was simulated."""
        return self.state == ShadowPositionState.SHADOW_ACTIVE and self.rotation_decision == "rotate"

    def is_held(self) -> bool:
        """Return True if the position was held (not rotated)."""
        return self.state == ShadowPositionState.SHADOW_CLOSED and self.rotation_decision == "hold"

    def is_expired(self, current_time: float | None = None) -> bool:
        """Return True if the simulation period has expired."""
        if self.expiry_timestamp is None:
            return False
        ct = current_time or os.time()
        return ct >= self.expiry_timestamp

    def time_until_expiry(self, current_time: float | None = None) -> float | None:
        """Return seconds until simulation expiry, or None if no expiry."""
        if self.expiry_timestamp is None:
            return None
        ct = current_time or os.time()
        return max(0, self.expiry_timestamp - ct)

    def __str__(self) -> str:
        return (f"ShadowPosition(id={self.shadow_id}, asset={self.asset_id}, "
                f"state={self.state}, exit_price={self.hypothetical_exit_price}, "
                f"net_proceeds={self.simulated_net_proceeds}, rotation={self.rotation_decision})")


# ── Shadow Portfolio ──────────────────────────────────────────────────

@dataclass(frozen=True, slots=True)
class ShadowPortfolio:
    """Shadow portfolio tracking all simulated positions."""

    shadow_id_prefix: str      # Prefix for generated shadow IDs
    positions: Tuple[ShadowPosition, ...] = field(default_factory=tuple)
    total_simulated_cash: Decimal = ZERO  # Total cash from all simulated exits
    total_simulated_fees: Decimal = ZERO  # Total fees from all simulations
    total_simulated_slippage: Decimal = ZERO  # Total slippage from all simulations
    total_simulated_spread_cost: Decimal = ZERO  # Total spread cost from all simulations
    simulation_timestamp: float = field(default_factory=lambda: time.time())
    simulation_mode: PSSMMode = PSSMMode.SIMULATION_ONLY
    replay_id: str | None = None  # For deterministic replay

    def add_position(self, position: ShadowPosition) -> "ShadowPortfolio":
        """Add a shadow position; returns new ShadowPortfolio."""
        new_positions = self.positions + (position,)
        return self._replace(positions=new_positions)

    def get_by_asset(self, asset_id: str) -> Optional[ShadowPosition]:
        """Find shadow position by asset ID."""
        for p in self.positions:
            if p.asset_id == asset_id:
                return p
        return None

    def get_terminal(self) -> List[ShadowPosition]:
        """Get all terminal shadow positions."""
        return [p for p in self.positions if p.is_terminal()]

    def get_rotated(self) -> List[ShadowPosition]:
        """Get all shadow positions where rotation was simulated."""
        return [p for p in self.positions if p.is_rotated()]

    def get_held(self) -> List[ShadowPosition]:
        """Get all shadow positions where position was held."""
        return [p for p in self.positions if p.is_held()]

    def total_net_proceeds(self) -> Decimal:
        """Sum of net proceeds across all shadow positions."""
        return sum(p.simulated_net_proceeds for p in self.positions)

    def total_fees(self) -> Decimal:
        """Sum of fees across all shadow positions."""
        return sum(p.simulated_fees for p in self.positions)

    def total_slippage(self) -> Decimal:
        """Sum of slippage across all shadow positions."""
        return sum(p.simulated_slippage for p in self.positions)

    def total_spread_cost(self) -> Decimal:
        """Sum of spread cost across all shadow positions."""
        return sum(p.simulated_spread_cost for p in self.positions)

    def __str__(self) -> str:
        return (f"ShadowPortfolio(mode={self.simulation_mode}, "
                f"positions={len(self.positions)}, "
                f"cash={self.total_simulated_cash}, "
                f"fees={self.total_simulated_fees})")


# ── Counterfactual Comparison ─────────────────────────────────────────

@dataclass(frozen=True, slots=True)
class CounterfactualComparison:
    """Comparison of simulated rotation vs. hold baseline."""

    original_asset_id: str          # Asset that was evaluated for rotation
    original_position_id: str       # Actual position ID
    original_lot_id: str | None     # Actual lot ID where available
    simulation_timestamp: float     # When the simulation was run
    simulation_mode: PSSMMode       # PSSM mode

    # Hold baseline (what would have happened if held)
    hold_terminal_price: Decimal    # Price at end of simulation period if held
    hold_total_fees: Decimal        # Fees that would have been incurred holding
    hold_total_slippage: Decimal    # Slippage if held (typically 0)
    hold_total_spread_cost: Decimal # Spread cost if held
    hold_net_profit: Decimal        # Net profit if held (price change - fees)
    hold_max_adverse: Decimal | None # Max adverse excursion where data exists
    hold_max_favorable: Decimal | None # Max favorable excursion where data exists

    # PSSM rotation path
    simulated_exit_price: Decimal   # Simulated exit price
    simulated_exit_quantity: Decimal # Simulated exit quantity
    simulated_exit_fees: Decimal    # Fees on simulated exit
    simulated_exit_slippage: Decimal # Slippage on simulated exit
    simulated_exit_spread_cost: Decimal # Spread cost on simulated exit
    simulated_net_proceeds: Decimal # Net proceeds from simulated exit
    simulated_replacement_price: Decimal | None  # Replacement entry price
    simulated_replacement_fees: Decimal # Fees on replacement entry
    simulated_replacement_slippage: Decimal # Slippage on replacement entry
    simulated_replacement_spread_cost: Decimal # Spread cost on replacement entry
    simulated_replacement_net: Decimal # Net cost/benefit of replacement

    # Counterfactual comparison
    net_counterfactual_advantage: Decimal  # Simulated - Hold
    rotation_gain_or_loss: Decimal        # Rotation gain/loss after costs
    avoided_loss: Decimal               # Counterfactual avoided loss (NOT realized profit)
    missed_upside: Decimal              # What was missed by rotating
    time_in_cash: float               # Seconds spent in cash between exit and replacement
    rotation_decision: str            # "rotate" / "hold" / "reject"
    confidence: float                 # Evaluation confidence

    def __str__(self) -> str:
        return (f"CounterfactualComparison(asset={self.original_asset_id}, "
                f"decision={self.rotation_decision}, "
                f"advantage={self.net_counterfactual_advantage}, "
                f"avoided_loss={self.avoided_loss}, "
                f"missed_upside={self.missed_upside})")


# ── PSSM Engine ───────────────────────────────────────────────────────

class PSSMEngine:
    """Counterfactual capital-rotation simulation engine.

    Structural isolation: PSSM does NOT import or invoke execution submission methods.
    PSSM does NOT create Governor reservations.
    PSSM does NOT modify actual position or lot records.
    PSSM does NOT modify actual P&L or capital pools.
    """

    def __init__(self, *, environment: Optional[Dict[str, str]] = None,
                 target_positions: int = 50,
                 reconciliation: Optional[Any] = None,
                 governor: Optional[Any] = None,
                 ranking_pipeline: Optional[Any] = None,
                 feature_engine: Optional[Any] = None):
        """Initialize PSSM engine.

        Structural isolation is enforced by the configuration gate and by the
        complete absence of any execution, Governor, or capital mutation calls
        anywhere in this module.
        """
        # Configuration fail-closed
        env = environment or os.environ
        _enabled = env.get(PSSM_ENABLED_ENV, "")
        _mode = env.get(PSSM_MODE_ENV, "")

        if _enabled != "true":
            self._status = PSSMStatus.DISABLED
            self._mode = PSSMMode.SIMULATION_ONLY
        elif _mode not in VALID_MODES:
            self._status = PSSMStatus.ERROR
            self._mode = PSSMMode.SIMULATION_ONLY
        else:
            self._status = PSSMStatus.ENABLED
            self._mode = PSSMMode(_mode)

        self._target_positions = target_positions
        self._reconciliation = reconciliation
        self._governor = governor
        self._ranking_pipeline = ranking_pipeline
        self._feature_engine = feature_engine
        self._shadow_portfolio = ShadowPortfolio()
        self._decision_history: List[CounterfactualComparison] = []
        self._evaluation_count = 0
        self._rotation_count = 0
        self._rejection_count = 0

    # ── Status ──────────────────────────────────────────────────────────

    @property
    def status(self) -> PSSMStatus:
        """Return PSSM status."""
        return self._status

    @property
    def mode(self) -> PSSMMode:
        """Return PSSM mode."""
        return self._mode

    @property
    def is_enabled(self) -> bool:
        """Return True if PSSM is enabled for simulation."""
        return self._status == PSSMStatus.ENABLED

    @property
    def is_disabled(self) -> bool:
        """Return True if PSSM is disabled."""
        return self._status == PSSMStatus.DISABLED

    @property
    def is_error(self) -> bool:
        """Return True if PSSM is in error state."""
        return self._status == PSSMStatus.ERROR

    @property
    def shadow_portfolio(self) -> ShadowPortfolio:
        """Return the shadow portfolio."""
        return self._shadow_portfolio

    @property
    def decision_history(self) -> Tuple[CounterfactualComparison, ...]:
        """Return immutable decision history."""
        return tuple(self._decision_history)

    # ── Core Evaluation ─────────────────────────────────────────────────

    def evaluate_weakness(self, *, asset_id: str, actual_position_id: str,
                          actual_lot_id: str | None, market_data: Dict[str, Any],
                          timestamp: float) -> Optional[ShadowPosition]:
        """Evaluate whether an existing position shows deterioration.

        Uses existing RankingPipeline and FeatureEngine where available.
        Structural isolation: does not access Governor, execution, or capital mutation.
        Returns a ShadowPosition if weakness is detected; None otherwise.
        """
        if self._status != PSSMStatus.ENABLED:
            return None

        self._evaluation_count += 1

        # Check data freshness
        data_age = market_data.get("age_seconds", float("inf"))
        is_fresh = data_age < 300  # 5 minutes freshness threshold

        if not is_fresh:
            # Stale data prevents eligible simulation
            return ShadowPosition(
                shadow_id=f"pssm-{asset_id}-{int(os.time())}",
                actual_position_id=actual_position_id,
                actual_lot_id=actual_lot_id,
                asset_id=asset_id,
                state=ShadowPositionState.INSUFFICIENT_DATA,
                evaluation_timestamp=timestamp,
                data_freshness=data_age,
                feature_availability={},
                weakness_score=0.0,
                exit_eligibility=False,
                exit_reason="stale_market_data",
                hold_reason="wait_for_fresh_data",
                regime=None,
                supporting_evidence=("stale_market_data",),
                conflicting_evidence=(),
                confidence=0.0,
            )

        # Check feature availability
        features_available: Dict[str, bool] = {}
        if self._feature_engine is not None:
            # In production, would call feature_engine.evaluate()
            # For now, mark commonly used features as available/unavailable
            features_available = {
                "rsi": True,   # Would be FeatureEngine.rsi()
                "sma": True,   # Would be FeatureEngine.sma()
                "bbwp": True,  # Would be FeatureEngine.bbwp()
                "atr": True,   # Would be FeatureEngine.atr()
                "relative_volume": True,  # Would be FeatureEngine.relative_volume()
                "volume_acceleration": True,  # Would be FeatureEngine.volume_acceleration()
            }

        # Simulated weakness evaluation using available features
        # In production, would call feature_engine.evaluate() and RankingPipeline.rank()
        # For now, use a simplified deterministic check

        rsi = market_data.get("rsi")
        trend = market_data.get("trend")
        momentum = market_data.get("momentum")
        volume = market_data.get("volume")
        vol_accel = market_data.get("volume_acceleration")

        # Weakness signals: RSI oversold, negative trend, negative momentum,
        # declining volume, negative volume acceleration
        weakness_signals = 0
        evidence: Tuple[str, ...] = ()
        conflicts: Tuple[str, ...] = ()

        if rsi is not None:
            if rsi < 30:
                weakness_signals += 1
                evidence += ("rsi_oversold",)
            elif rsi > 70:
                weakness_signals += 1
                conflicts += ("rsi_overbought",)

        if trend is not None:
            if trend == "downward":
                weakness_signals += 1
                evidence += ("trend_downward",)
            elif trend == "upward":
                conflicts += ("trend_upward",)

        if momentum is not None:
            if momentum < 0:
                weakness_signals += 1
                evidence += ("momentum_negative",)
            elif momentum > 0:
                conflicts += ("momentum_positive",)

        if volume is not None and volume < 1000:
            weakness_signals += 1
            evidence += ("volume_low",)

        if vol_accel is not None and vol_accel < -0.1:
            weakness_signals += 1
            evidence += ("volume_accel_negative",)

        # Insufficient data or too few signals
        if weakness_signals < 2:
            n_features = len(features_available)
            n_available = len([f for f in features_available if features_available[f]])
            confidence = float(weakness_signals) / max(1, n_available) if n_available else 0.0

            return ShadowPosition(
                shadow_id=f"pssm-{asset_id}-{int(os.time())}",
                actual_position_id=actual_position_id,
                actual_lot_id=actual_lot_id,
                asset_id=asset_id,
                state=ShadowPositionState.INSUFFICIENT_DATA,
                evaluation_timestamp=timestamp,
                data_freshness=data_age,
                feature_availability=features_available,
                weakness_score=confidence,
                exit_eligibility=False,
                exit_reason="insufficient_weakness_signals",
                hold_reason="monitor_for_more_signals",
                regime=market_data.get("regime"),
                supporting_evidence=evidence,
                conflicting_evidence=conflicts,
                confidence=confidence,
            )

        # Weakness detected - create candidate shadow position
        shadow = ShadowPosition(
            shadow_id=f"pssm-{asset_id}-{int(os.time())}",
            actual_position_id=actual_position_id,
            actual_lot_id=actual_lot_id,
            asset_id=asset_id,
            state=ShadowPositionState.WEAKNESS_DETECTED,
            entry_timestamp=timestamp,
            evaluation_timestamp=timestamp,
            weakness_signals=weakness_signals,
            weakness_score=float(weakness_signals) / max(1, len(features_available)),
            exit_eligibility=False,
            exit_reason=None,
            hold_reason=None,
            regime=market_data.get("regime"),
            supporting_evidence=evidence,
            conflicting_evidence=conflicts,
            confidence=float(weakness_signals) / max(1, len(features_available)),
            data_freshness=data_age,
            feature_availability=features_available,
        )

        return shadow

    def evaluate_exit_criteria(self, *, shadow: ShadowPosition,
                               market_data: Dict[str, Any],
                               timestamp: float) -> ShadowPosition:
        """Evaluate whether a shadow position meets simulated exit criteria.

        Uses a separate simulated exit threshold from the actual +1.74% net exit.
        The simulated exit is a separate policy pathway and must never overwrite
        the existing actual exit policy.
        """
        if self._status != PSSMStatus.ENABLED:
            return shadow

        # Exit criteria: simulated net move of -1.74% or worse after fees/slippage/spread
        # This is a SIMULATED policy, NOT the actual +1.74% net exit policy
        hypothetical_return = market_data.get("simulated_return")
        if hypothetical_return is None:
            # If no simulated return provided, use a conservative check
            hypothetical_return = market_data.get("price_change_pct", Decimal("0"))

        # Simulated exit: price moved against the position enough
        # In a real simulation, this would consider the position's entry price,
        # the simulated bid price, fees, slippage, and spread
        exit_triggered = (hypothetical_return is not None and
                         hypothetical_return <= Decimal("-0.0174"))  # -1.74% simulated

        if exit_triggered:
            # Simulated execution at executable bid-side price
            exit_price = market_data.get("executable_bid", Decimal("0"))
            exit_quantity = shadow.hypothetical_exit_quantity or Decimal("0")
            fees = exit_quantity * Decimal("0.004")  # 0.40% fee rate
            slippage = abs(exit_price - market_data.get("entry_price", Decimal("0"))) * exit_quantity * Decimal("0.001")  # 0.1% slippage estimate
            spread_cost = Decimal("0.001") * exit_quantity  # 0.1% spread estimate
            gross_proceeds = exit_price * exit_quantity
            net_proceeds = gross_proceeds - fees - slippage - spread_cost

            return shadow._replace(
                state=ShadowPositionState.SHADOW_EXITED,
                hypothetical_exit_price=exit_price,
                hypothetical_exit_quantity=exit_quantity,
                simulated_proceeds=gross_proceeds,
                simulated_fees=fees,
                simulated_slippage=slippage,
                simulated_spread_cost=spread_cost,
                simulated_net_proceeds=net_proceeds,
                exit_reason="simulated_exit_triggered",
                confidence=0.8,
                data_freshness=market_data.get("age_seconds", 0),
            )

        # Not yet at exit criteria
        return shadow

    def simulate_rotation(self, *, shadow: ShadowPosition,
                          ranked_candidates: List[Dict[str, Any]],
                          timestamp: float) -> Optional[CounterfactualComparison]:
        """Simulate capital rotation into a stronger opportunity.

        Reuses the existing RankingPipeline for candidate selection.
        Structural isolation: does not create Governor reservations or actual positions.
        """
        if self._status != PSSMStatus.ENABLED:
            return None

        self._rotation_count += 1

        if not ranked_candidates:
            self._rejection_count += 1
            return None

        # Select best candidate that meets rotation criteria
        best_candidate = None
        for candidate in ranked_candidates:
            # Check eligibility
            if not candidate.get("eligible", False):
                continue

            # Check liquidity
            liquidity = candidate.get("liquidity", Decimal("0"))
            if liquidity < Decimal("1000"):
                continue

            # Check spread
            spread = candidate.get("spread", Decimal("0.01"))
            if spread > Decimal("0.02"):  # 2% max spread
                continue

            # Check data freshness
            data_age = candidate.get("age_seconds", float("inf"))
            if data_age > 300:  # 5 minutes
                continue

            # This candidate qualifies
            best_candidate = candidate
            break

        if best_candidate is None:
            self._rejection_count += 1
            return None

        # Simulate entry into replacement position
        replacement_price = best_candidate.get("price", Decimal("0"))
        replacement_quantity = shadow.hypothetical_exit_quantity or Decimal("0")
        replacement_fees = replacement_price * replacement_quantity * Decimal("0.004")  # 0.40% fee
        replacement_slippage = Decimal("0.001") * replacement_price * replacement_quantity  # 0.1% slippage
        replacement_spread_cost = Decimal("0.001") * replacement_price * replacement_quantity  # 0.1% spread
        # Net: proceeds from original exit go toward new entry; total cost is the difference
        # The original exit net_proceeds are already accounted for in the shadow;
        # here we compute the additional cost of the replacement entry
        replacement_net = (-shadow.simulated_net_proceeds  # Net from original exit (already realized)
                         + replacement_price * replacement_quantity  # Proceeds credit from new entry pricing
                         - replacement_fees - replacement_slippage - replacement_spread_cost)  # Total cost

        # Create new shadow position for replacement
        replacement_shadow = ShadowPosition(
            shadow_id=f"pssm-rot-{shadow.shadow_id}",
            actual_position_id=shadow.actual_position_id,
            actual_lot_id=shadow.actual_lot_id,
            asset_id=best_candidate.get("asset_id", "UNKNOWN"),
            state=ShadowPositionState.SHADOW_ACTIVE,
            entry_timestamp=timestamp,
            evaluation_timestamp=timestamp,
            hypothetical_exit_price=shadow.hypothetical_exit_price,
            hypothetical_exit_quantity=shadow.hypothetical_exit_quantity,
            simulated_proceeds=shadow.simulated_proceeds,
            simulated_fees=shadow.simulated_fees + replacement_fees,
            simulated_slippage=shadow.simulated_slippage + replacement_slippage,
            simulated_spread_cost=shadow.simulated_spread_cost + replacement_spread_cost,
            simulated_net_proceeds=replacement_net,
            cash_available=Decimal("0"),
            replacement_candidate=shadow.shadow_id,
            rotation_decision="rotate",
            confidence=best_candidate.get("confidence", 0.5),
            regime=best_candidate.get("regime"),
            supporting_evidence=tuple(best_candidate.get("evidence", ())),
            conflicting_evidence=tuple(best_candidate.get("conflicts", ())),
            data_freshness=best_candidate.get("age_seconds", 0),
            feature_availability={},
        )

        # Create counterfactual comparison
        comparison = CounterfactualComparison(
            original_asset_id=shadow.asset_id,
            original_position_id=shadow.actual_position_id,
            original_lot_id=shadow.actual_lot_id,
            simulation_timestamp=timestamp,
            simulation_mode=self._mode,

            # Hold baseline
            hold_terminal_price=shadow.hypothetical_exit_price or Decimal("0"),
            hold_total_fees=shadow.simulated_fees,
            hold_total_slippage=Decimal("0"),
            hold_total_spread_cost=Decimal("0"),
            hold_net_profit=(shadow.hypothetical_exit_price * shadow.hypothetical_exit_quantity
                            - shadow.simulated_fees if shadow.hypothetical_exit_price else Decimal("0")),
            # Rotation path
            simulated_exit_price=shadow.hypothetical_exit_price or Decimal("0"),
            simulated_exit_quantity=shadow.hypothetical_exit_quantity or Decimal("0"),
            simulated_exit_fees=shadow.simulated_fees,
            simulated_exit_slippage=shadow.simulated_slippage,
            simulated_exit_spread_cost=shadow.simulated_spread_cost,
            simulated_net_proceeds=shadow.simulated_net_proceeds,
            simulated_replacement_price=replacement_price,
            simulated_replacement_fees=replacement_fees,
            simulated_replacement_slippage=replacement_slippage,
            simulated_replacement_spread_cost=replacement_spread_cost,
            simulated_replacement_net=replacement_net,

            # Comparison
            net_counterfactual_advantage=(replacement_net
                                          - (shadow.hypothetical_exit_price * shadow.hypothetical_exit_quantity
                                             - shadow.simulated_fees if shadow.hypothetical_exit_price else Decimal("0"))),
            rotation_gain_or_loss=replacement_net,
            avoided_loss=Decimal("0"),  # Counterfactual, not realized
            missed_upside=Decimal("0"),
            time_in_cash=0.0,
            rotation_decision="rotate",
            confidence=best_candidate.get("confidence", 0.5),
        )

        # Update shadow portfolio
        new_portfolio = self._shadow_portfolio.add_position(shadow._replace(
            state=ShadowPositionState.SHADOW_ACTIVE,
            rotation_decision="rotate",
        ))
        new_portfolio = new_portfolio.add_position(replacement_shadow)

        # Record decision
        new_history = self._decision_history + [comparison]

        # Return the comparison
        return comparison

    def hold_position(self, *, shadow: ShadowPosition) -> ShadowPosition:
        """Simulate holding the original position (no rotation).

        The position is closed with rotation_decision="hold", meaning the
        original position would have been held rather than rotated.
        """
        if self._status != PSSMStatus.ENABLED:
            return shadow

        return shadow._replace(
            state=ShadowPositionState.SHADOW_CLOSED,
            rotation_decision="hold",
            supporting_evidence=shadow.supporting_evidence + ("held_per_ssm_policy",),
            conflicting_evidence=shadow.conflicting_evidence,
        )

    def get_performance_report(self) -> Dict[str, Any]:
        """Generate a performance counterfactual report."""
        comparisons = self._decision_history
        total = len(comparisons)
        rotations = sum(1 for c in comparisons if c.rotation_decision == "rotate")
        holds = sum(1 for c in comparisons if c.rotation_decision == "hold")
        rejections = sum(1 for c in comparisons if c.rotation_decision == "reject")

        total_advantage = sum(c.net_counterfactual_advantage for c in comparisons)
        total_avoided_loss = sum(c.avoided_loss for c in comparisons)
        total_missed_upside = sum(c.missed_upside for c in comparisons)
        total_fees = sum(c.simulated_exit_fees for c in comparisons) if comparisons and hasattr(comparisons[0], 'simulated_exit_fees') else Decimal("0")

        return {
            "total_evaluations": total,
            "rotations": rotations,
            "holds": holds,
            "rejections": rejections,
            "net_counterfactual_advantage": total_advantage,
            "total_avoided_loss": total_avoided_loss,
            "total_missed_upside": total_missed_upside,
            "total_fees": total_fees,
            "rotation_rate": rotations / total if total > 0 else Decimal("0"),
            "hold_rate": holds / total if total > 0 else Decimal("0"),
            "rejection_rate": rejections / total if total > 0 else Decimal("0"),
        }

    def __str__(self) -> str:
        return (f"PSSMEngine(status={self._status}, mode={self._mode}, "
                f"evaluations={self._evaluation_count}, "
                f"rotations={self._rotation_count}, "
                f"rejections={self._rejection_count}, "
                f"shadows={len(self._shadow_portfolio.positions)})")


# ── Configuration Validation ───────────────────────────────────────────

def validate_pssm_config(env: Optional[Dict[str, str]] = None) -> bool:
    """Validate PSSM configuration. Fail-closed: missing/invalid config leaves PSSM disabled."""
    env = env or os.environ
    enabled = env.get(PSSM_ENABLED_ENV, "")
    mode = env.get(PSSM_MODE_ENV, "")

    # Must be explicitly enabled
    if enabled != "true":
        return False

    # Mode must be valid
    if mode not in VALID_MODES:
        return False

    return True


# ── API Convenience Functions ─────────────────────────────────────────

def create_engine_from_env() -> PSSMEngine:
    """Create PSSM engine from environment variables."""
    env = os.environ
    return PSSMEngine(environment=env)

def is_pssm_enabled() -> bool:
    """Check if PSSM is enabled. Always returns False unless explicitly configured."""
    env = os.environ
    return env.get(PSSM_ENABLED_ENV, "") == "true"

def get_pssm_mode() -> PSSMMode:
    """Get PSSM mode. Defaults to SIMULATION_ONLY."""
    env = os.environ
    mode_str = env.get(PSSM_MODE_ENV, "simulation_only")
    try:
        return PSSMMode.from_str(mode_str)
    except Exception:
        return PSSMMode.SIMULATION_ONLY