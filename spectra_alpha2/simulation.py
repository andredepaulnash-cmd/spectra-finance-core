"""Deterministic paper-strategy simulation and capital scheduling.

Nothing here can authorize capital or submit orders. Results are simulations,
never production evidence.
"""
from __future__ import annotations

import random
from dataclasses import dataclass
from decimal import Decimal
from typing import Iterable

from .policy import (BUY_FEE_RATE, INITIAL_ENTRY_BUDGET, PORTFOLIO_EQUITY,
                     VCAP_RECOVERY_POOL, MAX_ASSET_GROSS_NOTIONAL)
from .recovery import CANDIDATE_VCAP_SCHEDULES, VCAP_STEP_IDS, RecoveryPolicy, RecoveryStep, combined_exposure_ceiling

ZERO = Decimal("0")


@dataclass(frozen=True, slots=True)
class CapitalDemand:
    demand_id: str
    asset_id: str
    pool: str
    gross: Decimal
    priority: int
    kind: str

    @property
    def fee(self) -> Decimal:
        return self.gross * BUY_FEE_RATE

    @property
    def total(self) -> Decimal:
        return self.gross + self.fee


@dataclass(frozen=True, slots=True)
class CapitalAllocation:
    approved: tuple[CapitalDemand, ...]
    rejected: tuple[tuple[CapitalDemand, str], ...]
    initial_spent: Decimal
    recovery_spent: Decimal
    exposure_by_asset: dict[str, Decimal]


def schedule_capital(demands: Iterable[CapitalDemand], *, initial_available: Decimal,
                     recovery_available: Decimal,
                     exposure_by_asset: dict[str, Decimal] | None = None,
                     per_asset_ceiling: Decimal = MAX_ASSET_GROSS_NOTIONAL) -> CapitalAllocation:
    """Allocate scarce paper capital by priority without ever overcommitting."""
    initial = Decimal(initial_available)
    recovery = Decimal(recovery_available)
    exposure = dict(exposure_by_asset or {})
    approved: list[CapitalDemand] = []
    rejected: list[tuple[CapitalDemand, str]] = []
    for demand in sorted(demands, key=lambda d: (d.priority, d.demand_id)):
        pool_left = initial if demand.pool == "INITIAL" else recovery
        if pool_left < demand.total:
            rejected.append((demand, f"{demand.pool} pool exhausted"))
            continue
        if exposure.get(demand.asset_id, ZERO) + demand.gross > per_asset_ceiling:
            rejected.append((demand, "per-asset gross ceiling"))
            continue
        if demand.pool == "INITIAL":
            initial -= demand.total
        else:
            recovery -= demand.total
        exposure[demand.asset_id] = exposure.get(demand.asset_id, ZERO) + demand.gross
        approved.append(demand)
    return CapitalAllocation(tuple(approved), tuple(rejected),
                             Decimal(initial_available) - initial,
                             Decimal(recovery_available) - recovery, exposure)


def initial_size_comparison(sizes: tuple[Decimal, ...] = (Decimal("30"), Decimal("40"), Decimal("50")),
                            positions: int = 50, initial_pool: Decimal = INITIAL_ENTRY_BUDGET) -> list[dict]:
    out = []
    for size in sizes:
        dca = [size * Decimal(m) for m in (1, 2, 4, 8)]
        entry_total = size * positions * (1 + BUY_FEE_RATE)
        dca_max = sum(dca)
        combined_gross = size + dca_max
        fee_reserve = combined_gross * BUY_FEE_RATE
        out.append({
            "initial_gross": str(size),
            "initial_50_position_requirement": str(entry_total),
            "initial_pool_utilization_pct": str((entry_total / initial_pool * 100).quantize(Decimal("0.01"))),
            "dca_ladder_total": str(dca_max),
            "dca_steps": [str(x) for x in dca],
            "combined_gross_before_vcap": str(combined_gross),
            "fee_reserve": str(fee_reserve),
            "positions_fundable_by_initial_pool": int(initial_pool // (size * (1 + BUY_FEE_RATE))),
            "press_rotation_capacity_note": "INITIAL pool shared by ENTRY/PRESS/ROTATION; scheduler enforces priority",
        })
    return out


def _vcap_policy(base: RecoveryPolicy, amounts: tuple[str, ...]) -> RecoveryPolicy:
    step_map = dict(zip(VCAP_STEP_IDS, amounts))
    steps = tuple(
        RecoveryStep(step.step_id, step.stage, step.threshold,
                     Decimal(step_map[step.step_id]) if step.step_id in step_map else step.gross_notional,
                     step.description)
        for step in base.steps)
    return RecoveryPolicy(enabled=base.enabled, steps=steps, source="candidate-simulation",
                          outer_boundary=base.outer_boundary,
                          max_active_shards=base.max_active_shards,
                          initial_entry_gross=base.initial_entry_gross,
                          version=base.version)


def simulate_mixed_portfolio(policy: RecoveryPolicy, *, positions: int = 50,
                             seed: int = 7,
                             vcap_amounts: tuple[str, ...] | None = None) -> dict:
    """Mixed-outcome simulation: no DCA, partial DCA, full DCA, VCAP, early recovery."""
    rng = random.Random(seed)
    p = _vcap_policy(policy, vcap_amounts) if vcap_amounts else policy
    dca_steps = [step for step in p.steps if step.stage == "DCA"]
    vcap_steps = [step for step in p.steps if step.stage != "DCA"]
    initial = Decimal(p.initial_entry_gross)
    initial_spent = ZERO
    recovery_spent = ZERO
    exposure = ZERO
    asset_exposures: list[Decimal] = []
    fees = ZERO
    realized = ZERO
    recovered = ZERO
    completed_dca = 0
    completed_vcap = 0
    rejected = 0
    outcomes = ["none", "dca1", "partial", "all_dca", "vcap", "early"]
    for i in range(positions):
        outcome = outcomes[i % len(outcomes)]
        if initial_spent + initial * (1 + BUY_FEE_RATE) > INITIAL_ENTRY_BUDGET:
            rejected += 1
            continue
        initial_spent += initial * (1 + BUY_FEE_RATE)
        fees += initial * BUY_FEE_RATE
        asset_exposure = initial
        exposure += initial
        steps = []
        if outcome == "dca1":
            steps = dca_steps[:1]
        elif outcome == "partial":
            steps = dca_steps[:2]
        elif outcome in {"all_dca", "vcap"}:
            steps = list(dca_steps)
        for step in steps:
            amount = step.gross_notional or ZERO
            fee = amount * BUY_FEE_RATE
            if initial_spent + amount + fee > INITIAL_ENTRY_BUDGET or asset_exposure + amount > MAX_ASSET_GROSS_NOTIONAL:
                rejected += 1
                continue
            initial_spent += amount + fee
            fees += fee
            asset_exposure += amount
            exposure += amount
            completed_dca += 1
        if outcome == "vcap":
            for step in vcap_steps:
                amount = step.gross_notional or ZERO
                fee = amount * BUY_FEE_RATE
                if recovery_spent + amount + fee > VCAP_RECOVERY_POOL or asset_exposure + amount > MAX_ASSET_GROSS_NOTIONAL:
                    rejected += 1
                    continue
                recovery_spent += amount + fee
                recovered += amount + fee
                fees += fee
                asset_exposure += amount
                exposure += amount
                realized += amount * Decimal("0.0174") - fee
                completed_vcap += 1
        if outcome in {"early", "vcap"}:
            realized += initial * Decimal("0.0174")
        # Small deterministic variation to avoid uniform outcomes.
        exposure += Decimal(rng.randrange(0, 10)) / Decimal("100")
        asset_exposures.append(asset_exposure)
    total = initial_spent + recovery_spent
    return {
        "positions": positions,
        "initial_spent": str(initial_spent),
        "recovery_spent": str(recovery_spent),
        "total_capital_used": str(total),
        "account_ceiling": str(PORTFOLIO_EQUITY),
        "average_exposure": str((exposure / positions).quantize(Decimal("0.01"))),
        "worst_asset_exposure": str(max(asset_exposures).quantize(Decimal("0.01"))) if asset_exposures else "0",
        "fees": str(fees),
        "recovered": str(recovered),
        "realized_pnl": str(realized),
        "dca_steps_completed": completed_dca,
        "vcap_steps_completed": completed_vcap,
        "rejected_demands": rejected,
        "capital_safe": total <= PORTFOLIO_EQUITY and initial_spent <= INITIAL_ENTRY_BUDGET
                        and recovery_spent <= VCAP_RECOVERY_POOL,
    }


def compare_vcap_schedules(policy: RecoveryPolicy, *, positions: int = 50, seed: int = 7) -> dict:
    results = {}
    for name, amounts in CANDIDATE_VCAP_SCHEDULES.items():
        metrics = simulate_mixed_portfolio(policy, positions=positions, seed=seed, vcap_amounts=amounts)
        gross = sum((Decimal(x) for x in amounts), ZERO)
        capital = Decimal(metrics["total_capital_used"])
        pnl = Decimal(metrics["realized_pnl"])
        metrics["vcap_gross"] = str(gross)
        metrics["capital_efficiency"] = str((pnl / capital * 100).quantize(Decimal("0.01"))) if capital else "0"
        results[name] = metrics
    best = max(results, key=lambda name: (
        Decimal(results[name]["capital_efficiency"]),
        Decimal(results[name]["vcap_steps_completed"]),
        -Decimal(results[name]["worst_asset_exposure"])))
    return {"results": results, "recommended_candidate": best,
            "approval_status": "unapproved candidates only; Architect decision required"}
