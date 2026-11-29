"""Governed mean-reversion recovery (DCA/VCAP/FAT/SKINNY) for Alpha 2.0.

The engine plans only; CapitalGovernor authorizes and Hummingbot executes.
Activation requires an explicit approved policy with a confirmed gross amount
for every step. Unknown amounts remain ``None`` and produce a fail-closed block,
never an invented ladder value.
"""
from __future__ import annotations

import json
import os
from dataclasses import dataclass
from decimal import Decimal
from pathlib import Path
from typing import Any, Iterable

from .policy import (MAX_ACTIVE_VCAP_SHARDS_PER_ASSET, MAX_ASSET_GROSS_NOTIONAL,
                     INITIAL_ENTRY_NOTIONAL, BUY_FEE_RATE)

ZERO = Decimal("0")
STRATEGY_VERSION = "alpha2-recovery-v1"
DCA_THRESHOLDS = (Decimal("-0.0177"), Decimal("-0.0277"),
                  Decimal("-0.0477"), Decimal("-0.0677"))
DCA_MULTIPLIERS = (Decimal("1"), Decimal("2"), Decimal("4"), Decimal("8"))
VCAP_THRESHOLDS = (Decimal("-0.0777"), Decimal("-0.0974"), Decimal("-0.1174"),
                   Decimal("-0.1777"), Decimal("-0.1777"))
VCAP_STEP_IDS = ("VCAP_1", "FAT1_2", "SKINNY_1", "SKINNY_END", "FAT2_1")
# Architect-approved aggressive VCAP schedule, in VCAP_STEP_IDS order.
# Total VCAP = 120 + 180 + 240 + 300 + 360 = 1,200 gross.
APPROVED_VCAP_GROSS = tuple(Decimal(v) for v in ("120", "180", "240", "300", "360"))
# Candidate schedules for comparison only (not executable policy).
CANDIDATE_VCAP_SCHEDULES = {
    "conservative_400": ("80", "80", "80", "80", "80"),
    "doubling_900": ("60", "120", "180", "240", "300"),
    "proposed_920": ("80", "120", "160", "240", "320"),
    "aggressive_1200": ("120", "180", "240", "300", "360"),
}


@dataclass(frozen=True, slots=True)
class RecoveryStep:
    step_id: str
    stage: str
    threshold: Decimal
    gross_notional: Decimal | None = None
    description: str = ""

    @property
    def amount_approved(self) -> bool:
        return self.gross_notional is not None and self.gross_notional > ZERO


@dataclass(frozen=True, slots=True)
class RecoveryPolicy:
    enabled: bool
    steps: tuple[RecoveryStep, ...]
    outer_boundary: Decimal = Decimal("-0.24")
    max_active_shards: int = MAX_ACTIVE_VCAP_SHARDS_PER_ASSET
    source: str = "none"
    initial_entry_gross: Decimal = INITIAL_ENTRY_NOTIONAL
    version: str = STRATEGY_VERSION

    @classmethod
    def from_environment(cls, env: dict[str, str] | None = None) -> "RecoveryPolicy":
        env = os.environ if env is None else env
        # Architect-approved paper policy is active by default; an explicit
        # false disables it. Paper-only execution remains separately enforced.
        enabled = str(env.get("SPECTRA_RECOVERY_ENABLED", "true")).strip().lower() != "false"
        path = str(env.get("SPECTRA_RECOVERY_POLICY_FILE", "")).strip()
        raw_initial = str(env.get("SPECTRA_INITIAL_ENTRY_GROSS", str(INITIAL_ENTRY_NOTIONAL))).strip()
        try:
            initial = Decimal(raw_initial)
            if not initial.is_finite() or initial <= ZERO or initial > Decimal("1000"):
                initial = INITIAL_ENTRY_NOTIONAL
        except Exception:
            initial = INITIAL_ENTRY_NOTIONAL
        steps = default_steps(initial)
        if path:
            try:
                payload: dict[str, Any] = json.loads(Path(path).read_text(encoding="utf-8"))
                amounts = payload.get("amounts", {})
                steps = tuple(
                    RecoveryStep(step.step_id, step.stage, step.threshold,
                                 Decimal(str(amounts[step.step_id])) if step.step_id in amounts else None,
                                 step.description)
                    for step in steps
                )
            except (OSError, json.JSONDecodeError, KeyError, ValueError):
                # A malformed approval file must never loosen the policy.
                steps = tuple(RecoveryStep(s.step_id, s.stage, s.threshold, None, s.description)
                              for s in steps)
        return cls(enabled=enabled, steps=steps, source=path or "built-in-thresholds",
                   initial_entry_gross=initial)

    def ready_for(self, stage: str) -> bool:
        needed = [step for step in self.steps
                  if (step.stage == "DCA") == (stage == "DCA")]
        return self.enabled and bool(needed) and all(step.amount_approved for step in needed)

    def audit(self) -> dict:
        return {
            "enabled": self.enabled,
            "version": self.version,
            "initial_entry_gross": str(self.initial_entry_gross),
            "source": self.source,
            "outer_boundary": str(self.outer_boundary),
            "max_active_shards_per_asset": self.max_active_shards,
            "steps": [{
                "step_id": step.step_id, "stage": step.stage,
                "threshold": str(step.threshold),
                "gross_notional": str(step.gross_notional) if step.gross_notional is not None else None,
                "amount_approved": step.amount_approved,
                "description": step.description,
            } for step in self.steps],
            "execution_ready": self.enabled and all(step.amount_approved for step in self.steps),
            "dca_ready": self.ready_for("DCA"),
            "vcap_ready": self.ready_for("VCAP"),
            "capital_pools": {step.step_id: pool_for_stage(step.stage) for step in self.steps},
            "exposure_ceiling": combined_exposure_ceiling(self),
        }


def default_steps(initial: Decimal | None = None) -> tuple[RecoveryStep, ...]:
    """Approved thresholds; DCA amounts scale with the configurable initial entry."""
    initial = initial if initial is not None else INITIAL_ENTRY_NOTIONAL
    descriptions = ("first DCA patch (1x)", "second DCA patch (2x)",
                    "third DCA patch (4x)", "fourth DCA patch (8x)")
    dca = tuple(
        RecoveryStep("DCA_%d" % (i + 1), "DCA", threshold, initial * multiplier,
                     descriptions[i])
        for i, (threshold, multiplier) in enumerate(zip(DCA_THRESHOLDS, DCA_MULTIPLIERS)))
    vcap = tuple(
        RecoveryStep(step_id, stage, threshold, amount, description)
        for step_id, stage, threshold, amount, description in zip(
            VCAP_STEP_IDS,
            ("VCAP", "FAT1", "SKINNY", "SKINNY", "FAT2"),
            VCAP_THRESHOLDS,
            APPROVED_VCAP_GROSS,
            ("VCAP entry / FAT 1 start", "FAT 1 next threshold", "SKINNY stage start",
             "SKINNY stage end / FAT 2 start", "FAT 2 stage"),
        )
    )
    return dca + vcap


def pool_for_stage(stage: str) -> str:
    """DCA is INITIAL-pool PRESS; VCAP-family recoveries use the RECOVERY pool."""
    return "INITIAL" if stage == "DCA" else "RECOVERY"


def combined_exposure_ceiling(policy: RecoveryPolicy) -> dict:
    """Derive the per-asset authorization ceiling from approved amounts only.

    The approved ladder is $30 initial + $450 DCA + $1,200 VCAP = $1,680 gross,
    plus the configured 0.40% buy fee = $1,686.72 fee-inclusive ceiling.
    """
    dca_gross = sum((step.gross_notional for step in policy.steps
                     if step.stage == "DCA" and step.gross_notional), ZERO)
    vcap_gross = sum((step.gross_notional for step in policy.steps
                      if step.stage != "DCA" and step.gross_notional), ZERO)
    vcap_approved = all(step.amount_approved for step in policy.steps if step.stage != "DCA")
    approved_gross = policy.initial_entry_gross + dca_gross + vcap_gross
    approved_fees = approved_gross * BUY_FEE_RATE
    hard_ceiling = MAX_ASSET_GROSS_NOTIONAL
    configured = hard_ceiling
    operative = min(configured, hard_ceiling)
    return {
        "initial_gross": str(policy.initial_entry_gross),
        "dca_gross": str(dca_gross),
        "vcap_gross_verified": str(vcap_gross),
        "vcap_amounts_complete": vcap_approved,
        "theoretical_strategy_gross": str(approved_gross),
        "fee_inclusive_strategy_max": str(approved_gross + approved_fees),
        "configured_policy_ceiling": str(configured),
        "hard_governor_ceiling": str(hard_ceiling),
        "operative_ceiling": str(operative),
        "strategy_fits_hard_ceiling": approved_gross + approved_fees <= hard_ceiling,
        "provisional_1400_verified": vcap_approved and approved_gross == Decimal("1400"),
    }


@dataclass(frozen=True, slots=True)
class RecoveryProposal:
    step_id: str
    stage: str
    gross_notional: Decimal
    drawdown: Decimal
    reason: str
    hybrid_option_c: bool = False


@dataclass(frozen=True, slots=True)
class RecoveryBlock:
    asset_id: str
    reason: str
    decision: str


def drawdown(reference_price: Decimal, current_price: Decimal) -> Decimal:
    if reference_price <= ZERO or current_price <= ZERO:
        raise ValueError("prices must be positive")
    return current_price / reference_price - Decimal("1")


def _completed(steps: Iterable[dict]) -> set[str]:
    return {str(row.get("step_id")) for row in steps
            if str(row.get("status", "")).upper() in {"FILLED", "ACTIVE", "RESOLVED", "RECYCLED"}}


def fee_adjusted_average(lots: Iterable[dict]) -> tuple[Decimal, Decimal]:
    """Return (remaining quantity, fee-inclusive cost basis) over active lots."""
    quantity = ZERO
    basis = ZERO
    for lot in lots:
        if Decimal(str(lot.get("remaining_quantity") or 0)) <= ZERO:
            continue
        quantity += Decimal(str(lot.get("remaining_quantity") or 0))
        basis += Decimal(str(lot.get("remaining_cost_basis_quote") or 0))
    return quantity, basis


def economics_improves(lots: list[dict], current_price: Decimal, gross: Decimal,
                       buy_fee_rate: Decimal = Decimal("0.004")) -> bool:
    """A patch must lower the fee-inclusive average cost of the holding."""
    quantity, basis = fee_adjusted_average(lots)
    if quantity <= ZERO or basis <= ZERO or gross <= ZERO or current_price <= ZERO:
        return False
    acquired = gross / (current_price * (Decimal("1") + buy_fee_rate))
    new_average = (basis + gross + gross * buy_fee_rate) / (quantity + acquired)
    return new_average < basis / quantity


def plan(position: dict, lots: list[dict], shards: list[dict], steps: list[dict],
         current_price: Decimal | None, *, policy: RecoveryPolicy, now: float,
         quarantined: bool = False, uncertain: bool = False, fresh_price: bool = True,
         recovery_available: Decimal = ZERO, asset_exposure: Decimal = ZERO,
         quarantined_exchanged: bool = False,
         initial_available: Decimal | None = None) -> RecoveryProposal | RecoveryBlock:
    """Evaluate one position and return the next eligible governed recovery action."""
    asset = str(position.get("asset_id") or "")
    reference = Decimal(str(position.get("reference_price") or 0))
    if not policy.enabled:
        return RecoveryBlock(asset, "recovery engine disabled", "DISABLED")
    if position.get("manual_review_required"):
        return RecoveryBlock(asset, "manual review already required", "MANUAL_REVIEW")
    if quarantined or uncertain:
        return RecoveryBlock(asset, "position is quarantined or uncertain", "BLOCKED")
    if current_price is None or current_price <= ZERO or not fresh_price:
        return RecoveryBlock(asset, "market price unavailable or stale", "UNAVAILABLE")
    try:
        dd = drawdown(reference, current_price)
    except (ValueError, ArithmeticError):
        return RecoveryBlock(asset, "invalid reference or market price", "UNAVAILABLE")
    if dd <= policy.outer_boundary:
        return RecoveryBlock(asset, "outer boundary reached", "MANUAL_REVIEW")

    completed = _completed(steps)
    active_shards = sum(1 for shard in shards
                        if str(shard.get("asset_id")) == asset
                        and str(shard.get("status", "")).upper() in {"RESERVED", "SUBMITTED", "FILLED", "ACTIVE"})
    next_step = None
    for step in policy.steps:
        if step.step_id in completed:
            continue
        if dd <= step.threshold:
            next_step = step
            break
    if next_step is None:
        return RecoveryBlock(asset, "no eligible threshold reached", "NONE")
    if not next_step.amount_approved:
        return RecoveryBlock(asset, "step gross amount not Architect-approved", "POLICY_INCOMPLETE")
    if next_step.stage != "DCA" and active_shards >= policy.max_active_shards:
        return RecoveryBlock(asset, "per-asset active shard limit reached", "BLOCKED")
    if asset_exposure + next_step.gross_notional > MAX_ASSET_GROSS_NOTIONAL:
        return RecoveryBlock(asset, "per-asset gross exposure ceiling reached", "BLOCKED")
    available = recovery_available
    if next_step.stage == "DCA" and initial_available is not None:
        available = initial_available
    if available < next_step.gross_notional:
        return RecoveryBlock(asset, f"insufficient {pool_for_stage(next_step.stage)} pool capital", "BLOCKED")
    if not economics_improves(lots, current_price, next_step.gross_notional):
        return RecoveryBlock(asset, "patch does not improve fee-adjusted recovery economics", "REJECTED_ECONOMICS")

    hybrid = next_step.stage in {"VCAP", "FAT1", "SKINNY", "FAT2"} and any(
        Decimal(str(lot.get("realized_pnl_quote") or 0)) > ZERO
        and str(lot.get("status", "")).upper() in {"RESOLVED", "RECYCLED"}
        for lot in lots)
    return RecoveryProposal(
        step_id=next_step.step_id, stage=next_step.stage,
        gross_notional=next_step.gross_notional, drawdown=dd,
        reason=(f"{next_step.description} at {dd * 100:+.2f}%"),
        hybrid_option_c=hybrid and not quarantined_exchanged,
    )


class RecoveryEngine:
    """Plans, authorizes and submits governed recovery purchases.

    The engine never authorizes capital itself; every action goes through
    CapitalGovernor, and every fill is settled by the existing execution path.
    """

    def __init__(self, governor, execution, *, policy: RecoveryPolicy,
                 max_slippage_fraction: Decimal = Decimal("0.005")):
        self.governor = governor
        self.execution = execution
        self.policy = policy
        self.max_slippage_fraction = max_slippage_fraction
        self.last_decisions: list[dict] = []

    def _record(self, entry: dict) -> None:
        self.last_decisions.append(entry)
        self.last_decisions = self.last_decisions[-50:]

    def propose(self, *, position: dict, candidate, lots: list[dict],
                shards: list[dict], steps: list[dict],
                recovery_available: Decimal, asset_exposure: Decimal,
                quarantined: bool = False, uncertain: bool = False,
                fresh_price: bool = True, initial_available: Decimal | None = None):
        price = Decimal(str(getattr(candidate, "last_price", 0)))
        return plan(position, lots, shards, steps, price,
                    policy=self.policy, now=__import__("time").time(),
                    quarantined=quarantined, uncertain=uncertain,
                    fresh_price=fresh_price,
                    recovery_available=recovery_available,
                    asset_exposure=asset_exposure,
                    initial_available=initial_available)

    async def execute_authorized(self, *, position: dict, candidate, proposal,
                                 authorization, timeout_seconds: float = 60) -> dict:
        from .order_builder import build_buy_market_order
        price = Decimal(str(getattr(candidate, "last_price", 0)))
        draft = build_buy_market_order(
            candidate, gross_quote_budget=authorization.gross_notional,
            max_slippage_fraction=self.max_slippage_fraction,
            strategy_origin=str(position.get("strategy_origin", "TOP_GAINER")))
        result = await self.execution.submit_authorized_buy(
            self.governor, authorization, draft.request_body,
            timeout_seconds=timeout_seconds,
            shard_id=proposal.step_id if proposal.stage != "DCA" else None)
        if proposal.stage != "DCA":
            shard_id = f"{position['position_id']}:{proposal.step_id}"
            try:
                self.governor.activate_vcap_shard(shard_id)
            except Exception:
                pass
        entry = {"asset": position.get("asset_id"), "decision": "AUTHORIZED",
                 "step_id": proposal.step_id, "stage": proposal.stage,
                 "gross": str(proposal.gross_notional), "drawdown": str(proposal.drawdown),
                 "order_id": result.order_id, "status": result.status,
                 "hybrid_option_c": proposal.hybrid_option_c}
        self._record(entry)
        return {"ok": True, "proposal": proposal, "authorization": authorization,
                "result": result, "entry": entry}

    async def run(self, *, position: dict, candidate, lots: list[dict],
                  shards: list[dict], steps: list[dict],
                  recovery_available: Decimal, asset_exposure: Decimal,
                  quarantined: bool = False, uncertain: bool = False,
                  fresh_price: bool = True, initial_available: Decimal | None = None,
                  timeout_seconds: float = 60) -> dict:
        decision = self.propose(
            position=position, candidate=candidate, lots=lots, shards=shards,
            steps=steps, recovery_available=recovery_available,
            asset_exposure=asset_exposure, quarantined=quarantined,
            uncertain=uncertain, fresh_price=fresh_price,
            initial_available=initial_available)
        if isinstance(decision, RecoveryBlock):
            self._record({"asset": position.get("asset_id"), "decision": decision.decision,
                          "reason": decision.reason})
            return {"ok": False, "block": decision.decision, "reason": decision.reason}
        price = Decimal(str(getattr(candidate, "last_price", 0)))
        authorization = self.governor.reserve_addition(
            position_id=position["position_id"], action_id=decision.step_id,
            gross_notional=decision.gross_notional, current_price=price,
            idempotency_key=f"recovery-{position['position_id']}-{decision.step_id}",
            action_type=decision.stage)
        return await self.execute_authorized(
            position=position, candidate=candidate, proposal=decision,
            authorization=authorization, timeout_seconds=timeout_seconds)

    def audit(self) -> dict:
        return {"policy": self.policy.audit(), "recent_decisions": list(self.last_decisions)}
