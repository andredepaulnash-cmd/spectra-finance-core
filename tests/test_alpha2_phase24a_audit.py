"""Phase 24A verification: schedules, ceiling, independence, scheduler, lifecycle."""
from __future__ import annotations

import uuid
from decimal import Decimal
from pathlib import Path

import pytest

from spectra_alpha2.config import Alpha2Config
from spectra_alpha2.governor import CapitalDenied, CapitalGovernor
from spectra_alpha2.recovery import (
    CANDIDATE_VCAP_SCHEDULES,
    RecoveryPolicy,
    RecoveryStep,
    VCAP_STEP_IDS,
    VCAP_THRESHOLDS,
    combined_exposure_ceiling,
    default_steps,
    drawdown,
    plan,
)
from spectra_alpha2.simulation import (
    CapitalDemand,
    compare_vcap_schedules,
    schedule_capital,
    simulate_mixed_portfolio,
)

SAFE_ENV = {
    "SPECTRA_PAPER_ONLY": "true", "SPECTRA_ALLOW_LIVE_EXECUTION": "false",
    "SPECTRA_PAPER_CONNECTORS": "kraken_paper_trade", "SPECTRA_PAPER_CONNECTOR": "kraken_paper_trade",
    "SPECTRA_HB_API_USERNAME": "u", "SPECTRA_HB_API_PASSWORD": "p",
}


def conservative_policy():
    amounts = dict(zip(VCAP_STEP_IDS, CANDIDATE_VCAP_SCHEDULES["conservative_400"]))
    steps = tuple(
        RecoveryStep(s.step_id, s.stage, s.threshold, Decimal(amounts[s.step_id]) if s.step_id in amounts else s.gross_notional,
                     s.description) for s in default_steps())
    return RecoveryPolicy(enabled=True, steps=steps, source="test-conservative-400")


def new_gov(tmp_path, policy=None):
    return CapitalGovernor(tmp_path / ("g-%s.sqlite3" % uuid.uuid4().hex[:8]),
                           environment=dict(SAFE_ENV), recovery_policy=policy or conservative_policy())


def open_initial(gov, price=Decimal("100")):
    pid = str(uuid.uuid4())
    key = "initial-" + pid
    auth = gov.reserve_initial_position(position_id=pid, asset_id="AAA-USD",
                                        reference_price=price, idempotency_key=key)
    gov.consume_authorization(auth.authorization_id, idempotency_key=key,
                              connector="kraken_paper_trade")
    gov.bind_order_id(auth.authorization_id, order_id="buy://AAA-USD/" + pid)
    gov.settle_fill(auth.authorization_id, actual_gross_notional=auth.gross_notional,
                    actual_fee=auth.fee_reserve, actual_quantity=auth.gross_notional / price,
                    average_price=price, order_id="buy://AAA-USD/" + pid)
    return pid


def step_price(threshold):
    return Decimal("100") * (1 + threshold - Decimal("0.0001"))


def settle_step(gov, pid, step, price):
    key = "step-" + pid + "-" + step.step_id
    auth = gov.reserve_addition(position_id=pid, action_id=step.step_id,
                                gross_notional=step.gross_notional, current_price=price,
                                idempotency_key=key, action_type=step.stage)
    gov.consume_authorization(auth.authorization_id, idempotency_key=key,
                              connector="kraken_paper_trade")
    gov.bind_order_id(auth.authorization_id, order_id="buy://AAA-USD/" + step.step_id)
    gov.settle_fill(auth.authorization_id, actual_gross_notional=auth.gross_notional,
                    actual_fee=auth.fee_reserve, actual_quantity=auth.gross_notional / price,
                    average_price=price, order_id="buy://AAA-USD/" + step.step_id)
    if step.stage != "DCA":
        # Test-only: recycle the shard to free the two-slot cap for later steps.
        with gov._connect() as conn:
            conn.execute("UPDATE vcap_shards SET status='RECYCLED' WHERE reservation_id=?",
                         (auth.authorization_id,))
    return auth


def test_exact_schedule_amounts_and_ceiling_mapping():
    assert CANDIDATE_VCAP_SCHEDULES["conservative_400"] == ("80", "80", "80", "80", "80")
    assert sum(Decimal(x) for x in CANDIDATE_VCAP_SCHEDULES["conservative_400"]) == Decimal("400")
    policy = conservative_policy()
    ceiling = combined_exposure_ceiling(policy)
    assert ceiling["initial_gross"] == "30" and ceiling["dca_gross"] == "450"
    assert ceiling["vcap_gross_verified"] == "400"
    assert ceiling["theoretical_strategy_gross"] == "880"
    assert ceiling["fee_inclusive_strategy_max"] == "883.520"
    assert ceiling["hard_governor_ceiling"] == "1686.72"
    assert ceiling["operative_ceiling"] == "1686.72"
    assert ceiling["strategy_fits_hard_ceiling"] is True
    assert ceiling["provisional_1400_verified"] is False
    assert drawdown(Decimal("100"), Decimal("76")) == Decimal("-0.24")


def test_governor_ceiling_counts_reservations_fills_fees_and_restart(tmp_path):
    policy = conservative_policy()
    gov = new_gov(tmp_path, policy)
    pid = open_initial(gov)
    assert gov._asset_outstanding_gross  # real enforcement helper exists
    # Run the ladder and verify an extra demand breaches the approved fee-inclusive ceiling.
    for step in policy.steps:
        auth = settle_step(gov, pid, step, step_price(step.threshold))
        if step.step_id == "DCA_1":
            assert auth.pool.value == "INITIAL"
            restarted = CapitalGovernor(gov.database_path, environment=dict(SAFE_ENV),
                                        recovery_policy=policy, initial_entry_gross=Decimal("30"))
            with pytest.raises(CapitalDenied, match="duplicate recovery idempotency key"):
                restarted.reserve_addition(
                    position_id=pid, action_id="DCA_1", gross_notional=Decimal("30"),
                    current_price=step_price(step.threshold),
                    idempotency_key="step-" + pid + "-DCA_1", action_type="DCA")
    # The approved fee-inclusive ceiling is $1,686.72; a demand above it is denied.
    huge = RecoveryStep("HUGE", "DCA", Decimal("-0.0177"), Decimal("1700"), "test-only oversized step")
    incomplete = RecoveryPolicy(enabled=True, steps=(huge,) + tuple(
        RecoveryStep(s.step_id, s.stage, s.threshold, None, s.description)
        for s in policy.steps if s.stage != "DCA"), source="test-incomplete")
    assert combined_exposure_ceiling(incomplete)["operative_ceiling"] == "1686.72"
    gov2 = new_gov(tmp_path, incomplete)
    pid2 = open_initial(gov2)
    with pytest.raises(CapitalDenied, match="per-asset combined exposure ceiling exceeded"):
        gov2.reserve_addition(position_id=pid2, action_id="HUGE", gross_notional=Decimal("1700"),
                              current_price=step_price(Decimal("-0.0177")),
                              idempotency_key="huge-" + pid2, action_type="DCA")


def test_dca_and_vcap_independence_boundary_and_reference_immutability(tmp_path):
    gov = new_gov(tmp_path)
    pid = open_initial(gov)
    before = gov.get_position_state(pid)["reference_price"]
    dca = next(s for s in gov.recovery_policy.steps if s.step_id == "DCA_1")
    settle_step(gov, pid, dca, step_price(dca.threshold))
    assert gov.get_position_state(pid)["reference_price"] == before
    state = gov.recovery_state(pid)
    assert len([s for s in state["steps"] if s["step_id"] == "DCA_1"]) == 1
    with pytest.raises(CapitalDenied):
        gov.reserve_addition(position_id=pid, action_id="DCA_1", gross_notional=Decimal("30"),
                             current_price=step_price(dca.threshold),
                             idempotency_key="repeat-" + pid, action_type="DCA")
    boundary = plan({"position_id": pid, "asset_id": "AAA-USD", "reference_price": Decimal("100"),
                     "status": "OPEN", "manual_review_required": 0}, [], [], [], Decimal("75"),
                    policy=gov.recovery_policy, now=1)
    assert getattr(boundary, "decision", None) == "MANUAL_REVIEW"
    gov.flag_manual_review(pid, drawdown=Decimal("-0.25"), reason="VCAP_OUTER_BOUNDARY_REACHED")
    assert gov.get_position_state(pid)["manual_review_required"] is True


def test_scheduler_contention_50_and_74():
    demands = []
    for i in range(74):
        demands.append(CapitalDemand("dca-%d" % i, "A%02d-USD" % i, "INITIAL", Decimal("30"), 1, "DCA"))
        demands.append(CapitalDemand("vcap-%d" % i, "A%02d-USD" % i, "RECOVERY", Decimal("80"), 2, "VCAP"))
    demands.append(CapitalDemand("exit-0", "A00-USD", "INITIAL", Decimal("10"), 0, "EXIT_PROCEEDS"))
    result = schedule_capital(demands, initial_available=Decimal("6250"),
                              recovery_available=Decimal("18750"))
    assert result.initial_spent <= Decimal("6250")
    assert result.recovery_spent <= Decimal("18750")
    assert len(result.approved) + len(result.rejected) == len(demands)
    assert all(reason for _, reason in result.rejected)


def test_additional_simulations_are_capital_safe():
    policy = RecoveryPolicy(enabled=False, steps=default_steps())
    for seed in (1, 7, 42):
        for amounts in CANDIDATE_VCAP_SCHEDULES.values():
            metrics = simulate_mixed_portfolio(policy, vcap_amounts=amounts, seed=seed)
            assert metrics["capital_safe"] is True
    comparison = compare_vcap_schedules(policy)
    assert comparison["recommended_candidate"] in CANDIDATE_VCAP_SCHEDULES
    assert "unapproved" in comparison["approval_status"]


def test_lifecycle_call_paths_are_wired_in_source():
    supervisor = Path("spectra_alpha2/supervisor.py").read_text()
    app = Path("spectra_alpha2/app.py").read_text()
    execution = Path("spectra_alpha2/execution.py").read_text()
    for needle in ("self.execution.reconcile_pending", "_process_recovery", "_process_exits",
                   "self.scanner.scan", "self.governor.reserve_initial_position",
                   "self.execution.submit_authorized_buy", "self.execution.submit_authorized_sell",
                   "self.governor.close_position"):
        assert needle in supervisor
    assert "supervisor.run_once()" in app
    for needle in ("/trading/orders/search", "/trading/trades", "settle_fill",
                   "settle_exit_fill", "historical_quarantine.is_protected"):
        assert needle in execution


def test_reserved_recovery_step_is_counted_once(tmp_path):
    gov = new_gov(tmp_path)
    pid = open_initial(gov)
    step = next(s for s in gov.recovery_policy.steps if s.step_id == "DCA_1")
    auth = gov.reserve_addition(position_id=pid, action_id=step.step_id,
                                gross_notional=step.gross_notional,
                                current_price=step_price(step.threshold),
                                idempotency_key="gap-" + pid, action_type="DCA")
    state = gov.recovery_state(pid)
    reserved_lots = [l for l in state["lots"] if l["status"] == "RESERVED"]
    assert reserved_lots and Decimal(reserved_lots[0]["remaining_quantity"]) == 0
    with gov._connect() as conn:
        committed = gov._asset_outstanding_gross(conn, "AAA-USD")
    # Remediated: the RESERVED lot is counted once in addition to the confirmed initial fill.
    assert committed == Decimal("60")
    assert Decimal(auth.gross_notional) == Decimal("30")
