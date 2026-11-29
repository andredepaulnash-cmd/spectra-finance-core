"""Phase 24B remediation: exposure, cumulative fills, scheduler gate, hard ceiling."""
from __future__ import annotations

import uuid
from decimal import Decimal
from pathlib import Path

import pytest

from spectra_alpha2.governor import CapitalDenied, CapitalGovernor, ReservationStatus
from spectra_alpha2.recovery import (
    CANDIDATE_VCAP_SCHEDULES,
    RecoveryPolicy,
    RecoveryStep,
    VCAP_STEP_IDS,
    combined_exposure_ceiling,
    default_steps,
    plan,
)

SAFE_ENV = {
    "SPECTRA_PAPER_ONLY": "true", "SPECTRA_ALLOW_LIVE_EXECUTION": "false",
    "SPECTRA_PAPER_CONNECTORS": "kraken_paper_trade", "SPECTRA_PAPER_CONNECTOR": "kraken_paper_trade",
    "SPECTRA_HB_API_USERNAME": "u", "SPECTRA_HB_API_PASSWORD": "p",
}


def policy_for(name="conservative_400"):
    amounts = dict(zip(VCAP_STEP_IDS, CANDIDATE_VCAP_SCHEDULES[name]))
    steps = tuple(
        RecoveryStep(s.step_id, s.stage, s.threshold,
                     Decimal(amounts[s.step_id]) if s.step_id in amounts else s.gross_notional,
                     s.description) for s in default_steps())
    return RecoveryPolicy(enabled=True, steps=steps, source="test-" + name)


def gov_at(tmp_path, policy=None):
    return CapitalGovernor(tmp_path / ("g-%s.sqlite3" % uuid.uuid4().hex[:8]),
                           environment=dict(SAFE_ENV), recovery_policy=policy or policy_for())


def exposure(gov, asset="AAA-USD"):
    with gov._connect() as conn:
        return gov._asset_outstanding_gross(conn, asset)


def initial(gov, price=Decimal("100")):
    pid = str(uuid.uuid4())
    key = "init-" + pid
    auth = gov.reserve_initial_position(position_id=pid, asset_id="AAA-USD",
                                        reference_price=price, idempotency_key=key)
    gov.consume_authorization(auth.authorization_id, idempotency_key=key, connector="kraken_paper_trade")
    gov.bind_order_id(auth.authorization_id, order_id="buy://AAA-USD/" + pid)
    return pid, auth


def evidence(trade_id, amount, price, fee_rate=Decimal("0.004")):
    return {"trade_id": trade_id, "amount": amount, "price": price,
            "fee_quote": amount * price * fee_rate, "gross_notional": amount * price}


def fill(gov, auth, items, *, final=False, order_id=None, fee=Decimal("0.12")):
    gross = sum((i["gross_notional"] for i in items), Decimal("0"))
    qty = sum((i["amount"] for i in items), Decimal("0"))
    total_fee = sum((i["fee_quote"] for i in items), Decimal("0"))
    gov.settle_fill(auth.authorization_id, actual_gross_notional=gross, actual_fee=total_fee,
                    actual_quantity=qty, average_price=gross / qty if qty else Decimal("1"),
                    order_id=order_id, fills=items, final=final)


def test_reservations_count_once_and_reread_after_restart(tmp_path):
    gov = gov_at(tmp_path)
    pid, auth = initial(gov)
    assert exposure(gov) == Decimal("30")
    fill(gov, auth, [evidence("initial-1", Decimal("0.3"), Decimal("100"))], final=True)
    assert exposure(gov) == Decimal("30")
    dca = next(s for s in gov.recovery_policy.steps if s.step_id == "DCA_1")
    res = gov.reserve_addition(position_id=pid, action_id=dca.step_id,
                               gross_notional=dca.gross_notional,
                               current_price=Decimal("98.2"),
                               idempotency_key="dca-" + pid, action_type="DCA")
    assert exposure(gov) == Decimal("60")
    restarted = CapitalGovernor(gov.database_path, environment=dict(SAFE_ENV),
                                recovery_policy=policy_for())
    assert exposure(restarted) == Decimal("60")


def test_cumulative_partial_fills_duplicates_late_evidence_and_fees(tmp_path):
    gov = gov_at(tmp_path)
    pid, auth = initial(gov)
    first = evidence("t1", Decimal("0.1"), Decimal("100"))
    fill(gov, auth, [first])
    state = gov.get_position_state(pid)
    assert state["total_quantity"] == Decimal("0.1")
    assert state["total_cost_basis_quote"] == Decimal("10.04")
    with gov._connect() as conn:
        assert conn.execute("SELECT COUNT(*) FROM fill_evidence WHERE authorization_id=?",
                            (auth.authorization_id,)).fetchone()[0] == 1
    fill(gov, auth, [first])  # duplicate trade id is a no-op
    assert gov.get_position_state(pid)["total_quantity"] == Decimal("0.1")
    second = evidence("t2", Decimal("0.1"), Decimal("98"))
    third = evidence("t3", Decimal("0.1"), Decimal("99"))
    fill(gov, auth, [third, second])  # out-of-order arrival
    fill(gov, auth, [second], final=True)  # late duplicate after completion
    state = gov.get_position_state(pid)
    assert state["total_quantity"] == Decimal("0.3")
    pool = gov.snapshot()["pools"]["INITIAL"]
    assert Decimal(pool["reserved"]) == Decimal("0")
    assert Decimal(pool["spent"]) > Decimal("29")
    with gov._connect() as conn:
        status = conn.execute("SELECT status FROM reservations WHERE reservation_id=?",
                              (auth.authorization_id,)).fetchone()[0]
        assert status == ReservationStatus.SETTLED.value
        assert conn.execute("SELECT COUNT(*) FROM fill_evidence WHERE authorization_id=?",
                            (auth.authorization_id,)).fetchone()[0] == 3


def test_invalid_order_id_and_unknown_authorization_are_denied(tmp_path):
    gov = gov_at(tmp_path)
    pid, auth = initial(gov)
    with pytest.raises(CapitalDenied):
        fill(gov, auth, [evidence("x", Decimal("0.1"), Decimal("100"))], order_id="buy://wrong")
    with pytest.raises(CapitalDenied):
        gov.settle_fill("unknown", actual_gross_notional=Decimal("1"), actual_fee=Decimal("0"),
                        actual_quantity=Decimal("1"), average_price=Decimal("1"))


def test_partial_fill_cannot_be_released(tmp_path):
    gov = gov_at(tmp_path)
    pid, auth = initial(gov)
    fill(gov, auth, [evidence("p1", Decimal("0.1"), Decimal("100"))])
    with pytest.raises(CapitalDenied, match="partial release requires confirmed unfilled quantity"):
        gov.release_unfilled_reservation(auth.authorization_id, confirmed_no_fill=True)


def test_hard_ceiling_is_never_raised_by_policy(tmp_path):
    p = policy_for("proposed_920")
    c = combined_exposure_ceiling(p)
    assert c["theoretical_strategy_gross"] == "1400"
    assert c["hard_governor_ceiling"] == "1686.72"
    assert c["operative_ceiling"] == "1686.72"
    assert c["strategy_fits_hard_ceiling"] is True
    gov = gov_at(tmp_path, p)
    pid, auth = initial(gov)
    fill(gov, auth, [evidence("init-complete", Decimal("0.3"), Decimal("100"))], final=True)
    huge = RecoveryStep("HUGE", "DCA", Decimal("-0.0177"), Decimal("1700"), "test-only")
    over = RecoveryPolicy(enabled=True, steps=(huge,), source="test-over")
    gov.recovery_policy = over
    with pytest.raises(CapitalDenied, match="per-asset combined exposure ceiling exceeded"):
        gov.reserve_addition(position_id=pid, action_id="HUGE", gross_notional=Decimal("1700"),
                             current_price=Decimal("98.2"), idempotency_key="huge", action_type="DCA")


def test_minus_17_77_transition_is_deterministic(tmp_path):
    gov = gov_at(tmp_path)
    steps = gov.recovery_policy.steps
    prior = [{"step_id": s.step_id, "status": "FILLED"} for s in steps
             if s.step_id in ("DCA_1", "DCA_2", "DCA_3", "DCA_4", "VCAP_1", "FAT1_2", "SKINNY_1")]
    pos = {"position_id": "p1", "asset_id": "AAA-USD", "reference_price": Decimal("100"),
           "status": "OPEN", "manual_review_required": 0}
    lots = [{"remaining_quantity": Decimal("0.3"), "remaining_cost_basis_quote": Decimal("30.12"),
             "status": "ACTIVE", "realized_pnl_quote": Decimal("0")}]
    first = plan(pos, lots, [], prior, Decimal("82.2"), policy=gov.recovery_policy, now=1,
                 recovery_available=Decimal("18750"), initial_available=Decimal("6250"),
                 asset_exposure=Decimal("30"))
    assert first.step_id == "SKINNY_END"
    second = plan(pos, lots, [], prior + [{"step_id": "SKINNY_END", "status": "FILLED"}],
                  Decimal("82.2"), policy=gov.recovery_policy, now=1,
                  recovery_available=Decimal("18750"), initial_available=Decimal("6250"),
                  asset_exposure=Decimal("30"))
    assert second.step_id == "FAT2_1"
    boundary = plan(pos, lots, [], prior, Decimal("76"), policy=gov.recovery_policy, now=1,
                    recovery_available=Decimal("18750"), initial_available=Decimal("6250"),
                    asset_exposure=Decimal("30"))
    assert getattr(boundary, "decision", None) == "MANUAL_REVIEW"


def test_runtime_batch_scheduler_contention_and_rejections(tmp_path):
    gov = gov_at(tmp_path)
    demands = []
    for i in range(74):
        pid = "p%d" % i
        gov.reserve_initial_position(position_id=pid, asset_id="A%02d-USD" % i,
                                     reference_price=Decimal("100"), idempotency_key="i" + pid)
        demands.append({"demand_id": "d" + pid, "position_id": pid,
                        "asset_id": "A%02d-USD" % i, "action_id": "DCA_1",
                        "action_type": "DCA", "gross_notional": Decimal("30"),
                        "current_price": Decimal("98.2"), "idempotency_key": "d" + pid,
                        "priority": 1})
    result = gov.reserve_scheduled_batch(demands)
    assert len(result["approved"]) + len(result["rejected"]) == 74
    assert all(item["pool"] == "INITIAL" for item in result["approved"])
    assert Decimal(gov.snapshot()["pools"]["INITIAL"]["reserved"]) <= Decimal("6250")
    with gov._connect() as conn:
        rejects = conn.execute("SELECT COUNT(*) FROM events WHERE event_type='CAPITAL_DEMAND_REJECTED'").fetchone()[0]
    assert rejects == len(result["rejected"])
    again = gov.reserve_scheduled_batch(demands)
    assert all(not item["ok"] if "ok" in item else True for item in again["rejected"])


def test_lifecycle_stage_bindings_present():
    supervisor = Path("spectra_alpha2/supervisor.py").read_text()
    execution = Path("spectra_alpha2/execution.py").read_text()
    assert "self.governor.allocate" in supervisor
    assert "execute_authorized" in supervisor
    assert "final=True" in execution
    assert "fill_evidence" in Path("spectra_alpha2/governor.py").read_text()
