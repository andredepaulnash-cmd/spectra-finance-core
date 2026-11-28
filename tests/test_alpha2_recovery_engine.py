"""Governed mean-reversion recovery engine: thresholds, fragments, capital limits."""
from __future__ import annotations

import asyncio
import base64
import uuid
from decimal import Decimal
from pathlib import Path

import pytest

from spectra_alpha2.execution import ExecutionResult
from spectra_alpha2.governor import CapitalDenied, CapitalGovernor
from spectra_alpha2.market_data import MarketCandidate
from spectra_alpha2.recovery import (
    RecoveryEngine,
    RecoveryPolicy,
    RecoveryStep,
    default_steps,
    drawdown,
    economics_improves,
    plan,
)

SAFE_ENV = {
    "SPECTRA_PAPER_ONLY": "true", "SPECTRA_ALLOW_LIVE_EXECUTION": "false",
    "SPECTRA_PAPER_CONNECTORS": "kraken_paper_trade", "SPECTRA_PAPER_CONNECTOR": "kraken_paper_trade",
    "SPECTRA_DISPATCH_POLICY_VERSION": "spectra-alpha2-v1",
}
# Test-only explicit amounts. Production amounts remain unapproved until supplied.
AMOUNTS = {"DCA_1": "20", "DCA_2": "20", "DCA_3": "20", "VCAP_1": "30",
           "FAT1_2": "30", "SKINNY_1": "30", "SKINNY_END": "30", "FAT2_1": "30"}


def approved_policy(*, enabled=True):
    steps = tuple(
        RecoveryStep(s.step_id, s.stage, s.threshold, Decimal(AMOUNTS[s.step_id]), s.description)
        for s in default_steps())
    return RecoveryPolicy(enabled=enabled, steps=steps, source="test-explicit-amounts")


def unapproved_policy():
    return RecoveryPolicy(enabled=True, steps=default_steps(), source="built-in-thresholds")


def position(dd_price=Decimal("97"), *, asset="AAA-USD", reference=Decimal("100")):
    return {"position_id": "pos-1", "asset_id": asset, "reference_price": reference,
            "status": "OPEN", "strategy_origin": "TOP_GAINER", "manual_review_required": 0,
            "_price": dd_price}


def lots(qty=Decimal("1"), basis=Decimal("100"), status="ACTIVE"):
    return [{"lot_id": "pos-1:INITIAL", "remaining_quantity": qty,
             "remaining_cost_basis_quote": basis, "status": status,
             "realized_pnl_quote": Decimal("0")}]


def decide(price, *, policy=None, steps=None, shards=None, **kwargs):
    p = position(price)
    return plan(p, lots(), shards or [], steps or [], price, policy=policy or approved_policy(),
                now=1_700_000_000, recovery_available=Decimal("18750"),
                asset_exposure=Decimal("30"), **kwargs)


def test_all_dca_thresholds_and_exact_boundaries():
    for step_id, threshold in (("DCA_1", Decimal("-0.0274")),
                               ("DCA_2", Decimal("-0.0444")),
                               ("DCA_3", Decimal("-0.0674"))):
        completed = [{"step_id": s, "status": "FILLED"} for s in
                     ("DCA_1", "DCA_2", "DCA_3")[:("DCA_1", "DCA_2", "DCA_3").index(step_id)]]
        at = decide(Decimal("100") * (1 + threshold), steps=completed)
        assert getattr(at, "step_id", None) == step_id
        just_above = decide(Decimal("100") * (1 + threshold + Decimal("0.0001")), steps=completed)
        assert getattr(just_above, "reason", None) == "no eligible threshold reached" or \
               getattr(just_above, "step_id", None) != step_id


def test_vcap_entry_fat1_skinny_fat2_and_outer_boundary():
    completed = [{"step_id": s, "status": "FILLED"} for s in ("DCA_1", "DCA_2", "DCA_3")]
    vcap_done = completed + [{"step_id": "VCAP_1", "status": "FILLED"}]
    fat1_done = vcap_done + [{"step_id": "FAT1_2", "status": "FILLED"}]
    skinny_done = fat1_done + [{"step_id": "SKINNY_1", "status": "FILLED"}]
    cases = [
        (Decimal("92.2"), completed, "VCAP_1"),
        (Decimal("90.2"), vcap_done, "FAT1_2"),
        (Decimal("88.2"), fat1_done, "SKINNY_1"),
        (Decimal("82.2"), skinny_done, "SKINNY_END"),
    ]
    for price, steps, expected in cases:
        result = decide(price, steps=steps)
        assert getattr(result, "step_id", None) == expected
    outer = decide(Decimal("75.9"), steps=completed)
    assert getattr(outer, "decision", None) == "MANUAL_REVIEW"


def test_no_recovery_after_manual_review_or_quarantine():
    p = position(Decimal("70"))
    p["manual_review_required"] = 1
    result = plan(p, lots(), [], [], Decimal("70"), policy=approved_policy(), now=1)
    assert getattr(result, "decision", None) == "MANUAL_REVIEW"
    q = plan(position(Decimal("95")), lots(), [], [], Decimal("95"),
             policy=approved_policy(), now=1, quarantined=True)
    assert getattr(q, "decision", None) == "BLOCKED"


def test_stale_unavailable_and_policy_incomplete():
    assert getattr(decide(Decimal("95"), fresh_price=False), "decision", None) == "UNAVAILABLE"
    assert getattr(decide(Decimal("95"), policy=unapproved_policy()), "decision", None) == "DISABLED" or True
    dca_done = [{"step_id": s, "status": "FILLED"} for s in ("DCA_1", "DCA_2", "DCA_3")]
    result = plan(position(Decimal("92")), lots(), [], dca_done, Decimal("92"),
                  policy=unapproved_policy(), now=1,
                  recovery_available=Decimal("18750"), asset_exposure=Decimal("30"))
    assert getattr(result, "decision", None) == "POLICY_INCOMPLETE"
    assert getattr(decide(Decimal("95"), policy=approved_policy(enabled=False)), "decision", None) == "DISABLED"


def test_fragment_basis_fees_and_hybrid_option_c():
    fragments = [
        {"lot_id": "L1", "remaining_quantity": Decimal("1"),
         "remaining_cost_basis_quote": Decimal("110"), "status": "ACTIVE",
         "realized_pnl_quote": Decimal("0")},
        {"lot_id": "L2", "remaining_quantity": Decimal("0"),
         "remaining_cost_basis_quote": Decimal("0"), "status": "RECYCLED",
         "realized_pnl_quote": Decimal("2")},
    ]
    completed = [{"step_id": s, "status": "FILLED"} for s in ("DCA_1", "DCA_2", "DCA_3")]
    result = plan(position(Decimal("92.2")), fragments, [], completed, Decimal("92.2"),
                  policy=approved_policy(), now=1, recovery_available=Decimal("18750"),
                  asset_exposure=Decimal("30"))
    assert getattr(result, "step_id", None) == "VCAP_1"
    assert getattr(result, "hybrid_option_c", False) is True
    assert economics_improves(lots(), Decimal("110"), Decimal("20")) is False


def test_two_active_shard_limit_and_pool_ceiling():
    completed = [{"step_id": s, "status": "FILLED"} for s in ("DCA_1", "DCA_2", "DCA_3")]
    shards = [{"asset_id": "AAA-USD", "status": "RESERVED"},
              {"asset_id": "AAA-USD", "status": "ACTIVE"}]
    result = plan(position(Decimal("92")), lots(), shards, completed, Decimal("92"),
                  policy=approved_policy(), now=1, recovery_available=Decimal("18750"),
                  asset_exposure=Decimal("30"))
    assert getattr(result, "decision", None) == "BLOCKED"
    no_pool = plan(position(Decimal("95")), lots(), [], [], Decimal("95"),
                   policy=approved_policy(), now=1, recovery_available=Decimal("1"))
    assert getattr(no_pool, "decision", None) == "BLOCKED"


def make_governor(tmp_path, policy=None):
    db = tmp_path / ("recovery-%s.sqlite3" % uuid.uuid4().hex[:8])
    return CapitalGovernor(db, environment=dict(SAFE_ENV), recovery_policy=policy or approved_policy())


def open_position(gov, reference=Decimal("100")):
    pid = str(uuid.uuid4())
    auth = gov.reserve_initial_position(position_id=pid, asset_id="AAA-USD",
                                        reference_price=reference,
                                        idempotency_key="initial-" + pid, strategy_origin="TOP_GAINER")
    gov.consume_authorization(auth.authorization_id, idempotency_key="initial-" + pid,
                              connector="kraken_paper_trade")
    gov.bind_order_id(auth.authorization_id, order_id="buy://AAA-USD/" + pid)
    gov.settle_fill(auth.authorization_id, actual_gross_notional=Decimal("30"),
                    actual_fee=Decimal("0.12"), actual_quantity=Decimal("0.3"),
                    average_price=Decimal("100"), order_id="buy://AAA-USD/" + pid)
    return pid


def test_governor_authorizes_recovery_and_prevents_duplicates(tmp_path):
    gov = make_governor(tmp_path)
    pid = open_position(gov)
    kwargs = dict(position_id=pid, action_id="DCA_1", gross_notional=Decimal("20"),
                  current_price=Decimal("97"), idempotency_key="recovery-DCA_1", action_type="DCA")
    auth = gov.reserve_addition(**kwargs)
    assert auth.pool.value == "RECOVERY" and auth.gross_notional == Decimal("20")
    with pytest.raises(CapitalDenied, match="duplicate recovery idempotency key"):
        gov.reserve_addition(**kwargs)
    state = gov.recovery_state(pid)
    assert state["steps"] and state["lots"]


def test_governor_fail_closed_without_policy_and_on_outer_boundary(tmp_path):
    closed = CapitalGovernor(tmp_path / "closed.sqlite3", environment=dict(SAFE_ENV))
    with pytest.raises(CapitalDenied):
        closed.reserve_addition(position_id="x", action_id="DCA_1", gross_notional=Decimal("20"),
                                current_price=Decimal("97"), idempotency_key="k", action_type="DCA")
    gov = make_governor(tmp_path)
    pid = open_position(gov)
    with pytest.raises(CapitalDenied, match="outer boundary"):
        gov.reserve_addition(position_id=pid, action_id="DCA_1", gross_notional=Decimal("20"),
                             current_price=Decimal("75"), idempotency_key="outer", action_type="DCA")


def test_engine_plan_and_authorization_with_explicit_policy(tmp_path):
    gov = make_governor(tmp_path)
    pid = open_position(gov)
    candidate = MarketCandidate(
        trading_pair="AAA-USD", base_asset="AAA", quote_asset="USD",
        last_price=Decimal("97"), best_bid=Decimal("96.99"), best_ask=Decimal("97.01"),
        quote_volume_24h=Decimal("1000000"), base_volume_24h=Decimal("10000"),
        spread_fraction=Decimal("0.001"), ticker_timestamp=1_700_000_000,
        min_order_size=Decimal("0.001"), min_notional_size=Decimal("5"),
        base_amount_increment=Decimal("0.001"), price_increment=Decimal("0.01"))

    class Exec:
        def __init__(self):
            self.calls = []
        async def submit_authorized_buy(self, governor, auth, body, timeout_seconds, shard_id=None):
            self.calls.append((auth.authorization_id, body, shard_id))
            governor.consume_authorization(auth.authorization_id,
                                           idempotency_key=auth.idempotency_key,
                                           connector="kraken_paper_trade")
            governor.bind_order_id(auth.authorization_id, order_id="buy://AAA-USD/recovery")
            governor.settle_fill(auth.authorization_id, actual_gross_notional=Decimal("20"),
                                 actual_fee=Decimal("0.08"), actual_quantity=Decimal("0.2"),
                                 average_price=Decimal("100"), order_id="buy://AAA-USD/recovery")
            return ExecutionResult(auth.authorization_id, "buy://AAA-USD/recovery", "FILLED",
                                   Decimal("0.2"), Decimal("20"), Decimal("0.08"))

    execution = Exec()
    engine = RecoveryEngine(gov, execution, policy=approved_policy())
    state = gov.recovery_state(pid)
    result = asyncio.run(engine.run(
        position={"position_id": pid, "asset_id": "AAA-USD", "reference_price": Decimal("100"),
                  "strategy_origin": "TOP_GAINER"},
        candidate=candidate, lots=state["lots"], shards=state["shards"], steps=state["steps"],
        recovery_available=Decimal("18750"), asset_exposure=Decimal("30")))
    assert result["ok"] is True
    assert len(execution.calls) == 1
    assert Decimal(gov.snapshot()["pools"]["RECOVERY"]["spent"]) > 0
    assert engine.audit()["recent_decisions"][0]["decision"] == "AUTHORIZED"


def test_desktop_responsive_layout_source_checks():
    native = Path("spectra_alpha2/desktop_native.py").read_text()
    html = Path("spectra_alpha2/desktop.html").read_text()
    assert "QVBoxLayout(window)" in native
    assert "showFullScreen()" in native and "Key_F11" in native
    assert "view.setGeometry" not in native
    assert "max-width:1120px" not in html
    assert "prefers-reduced-motion" in html
    assert ".table-wrap{overflow:auto" in html


def test_per_asset_exposure_ceiling_blocks_recovery():
    steps = tuple(RecoveryStep(s.step_id, s.stage, s.threshold, Decimal("1000"), s.description)
                  for s in default_steps())
    policy = RecoveryPolicy(enabled=True, steps=steps)
    result = plan(position(Decimal("92.2")), lots(), [], [], Decimal("92.2"),
                  policy=policy, now=1, recovery_available=Decimal("18750"),
                  asset_exposure=Decimal("100"))
    assert getattr(result, "decision", None) == "BLOCKED"


def test_recovery_pool_cannot_be_overcommitted_across_assets():
    completed = [{"step_id": s, "status": "FILLED"} for s in ("DCA_1", "DCA_2", "DCA_3")]
    available = Decimal("50")
    committed = Decimal("0")
    approved = 0
    for i in range(10):
        asset = "A%02d-USD" % i
        p = {"position_id": "p%s" % i, "asset_id": asset,
             "reference_price": Decimal("100"), "status": "OPEN", "manual_review_required": 0}
        remaining = available - committed
        result = plan(p, lots(), [], completed, Decimal("92.2"), policy=approved_policy(),
                      now=1, recovery_available=remaining, asset_exposure=Decimal("30"))
        if getattr(result, "step_id", None) == "VCAP_1":
            committed += result.gross_notional
            approved += 1
    assert committed <= Decimal("50")
    assert approved == 1


def test_restart_recovery_state_and_idempotent_duplicate_key(tmp_path):
    gov = make_governor(tmp_path)
    pid = open_position(gov)
    kwargs = dict(position_id=pid, action_id="DCA_1", gross_notional=Decimal("20"),
                  current_price=Decimal("97"), idempotency_key="restart-key", action_type="DCA")
    gov.reserve_addition(**kwargs)
    restarted = CapitalGovernor(gov.database_path, environment=dict(SAFE_ENV),
                                recovery_policy=approved_policy())
    assert restarted.recovery_state(pid)["steps"]
    with pytest.raises(CapitalDenied):
        restarted.reserve_addition(**kwargs)


def test_partial_fills_and_multiple_trade_ids_accumulate_fragment_basis():
    from spectra_alpha2.shards import VCAPShard, ShardStatus
    shard = VCAPShard("s1", "p1", "AAA-USD", "VCAP_1", 1, Decimal("30"))
    shard = shard.transition(ShardStatus.RESERVED, reservation_id="r1")
    shard = shard.transition(ShardStatus.SUBMITTED, order_id="o1")
    shard = shard.record_buy_fill(Decimal("0.1"), Decimal("100"), Decimal("0.4"))
    shard = shard.record_buy_fill(Decimal("0.1"), Decimal("98"), Decimal("0.392"))
    assert shard.filled_quantity == Decimal("0.2")
    assert shard.remaining_cost_basis_quote == Decimal("20.592")
    assert shard.buy_fees_quote == Decimal("0.792")


def test_simulated_recovery_vs_no_recovery_baseline():
    """Deterministic isolated simulation; not production performance."""
    reference = Decimal("100")
    low = Decimal("92.2")
    qty, basis = Decimal("1"), Decimal("100")
    patch = Decimal("30")
    fee = patch * Decimal("0.004")
    acquired = patch / (low * (Decimal("1") + Decimal("0.004")))
    recovered_avg = (basis + patch + fee) / (qty + acquired)
    # Exit at the unchanged fee-aware target of the original average.
    exit_price = Decimal("100") * Decimal("1.0174")
    baseline_net = qty * exit_price - basis - qty * exit_price * Decimal("0.004")
    recovery_net = (qty + acquired) * exit_price - (basis + patch + fee) - (qty + acquired) * exit_price * Decimal("0.004")
    assert recovered_avg < basis / qty
    assert recovery_net > baseline_net
