"""Phase 24D: unified allocation, settlement serialization, replay determinism."""
from __future__ import annotations

import json
import tempfile
import uuid
from concurrent.futures import ThreadPoolExecutor
from decimal import Decimal
from pathlib import Path

import pytest

from spectra_alpha2.governor import CapitalDenied, CapitalGovernor
from spectra_alpha2.policy import gross_sell_notional_for_net_target
from spectra_alpha2.recovery import RecoveryPolicy, RecoveryStep, default_steps

SAFE_ENV = {
    "SPECTRA_PAPER_ONLY": "true", "SPECTRA_ALLOW_LIVE_EXECUTION": "false",
    "SPECTRA_PAPER_CONNECTORS": "kraken_paper_trade", "SPECTRA_PAPER_CONNECTOR": "kraken_paper_trade",
    "SPECTRA_HB_API_USERNAME": "u", "SPECTRA_HB_API_PASSWORD": "p",
}


def two_step_policy():
    steps = tuple(
        RecoveryStep(s.step_id, s.stage, s.threshold,
                     Decimal("30") if s.stage == "DCA" else Decimal("80"), s.description)
        for s in default_steps()[:1]) + (
        RecoveryStep("VCAP_1", "VCAP", Decimal("-0.0777"), Decimal("80"), "test VCAP"),
    )
    return RecoveryPolicy(enabled=True, steps=steps, source="test-two-step")


def gov_at(path, policy=None):
    return CapitalGovernor(path, environment=dict(SAFE_ENV), recovery_policy=policy or two_step_policy())


def initial_demand(i, priority=0):
    pid = "p%d" % i
    return {"demand_id": "init%d" % i, "position_id": pid, "asset_id": "A%02d-USD" % i,
            "reference_price": Decimal("100"), "idempotency_key": "ik%d" % i,
            "strategy_origin": "TOP_GAINER", "priority": priority}


def add_demand(pid, asset, step_id, stage, gross, price, priority):
    return {"demand_id": "add-" + pid + step_id, "position_id": pid, "asset_id": asset,
            "action_id": step_id, "action_type": stage, "gross_notional": gross,
            "current_price": price, "idempotency_key": "add-" + pid + step_id,
            "priority": priority}


def settle(gov, auth, tid, amount, price, is_sell=False, final=True):
    gross = amount * price
    fee = gross * Decimal("0.004")
    if is_sell:
        gov.settle_exit_fill(auth.authorization_id, actual_quantity=amount,
                             average_price=price, actual_fee=fee, final=final,
                             fills=[{"trade_id": tid, "amount": amount, "price": price,
                                     "fee_quote": fee, "gross_notional": gross}])
    else:
        gov.settle_fill(auth.authorization_id, actual_gross_notional=gross,
                        actual_fee=fee, actual_quantity=amount, average_price=price,
                        final=final,
                        fills=[{"trade_id": tid, "amount": amount, "price": price,
                                "fee_quote": fee, "gross_notional": gross}])


def consume(gov, auth, key, sell=False):
    key = getattr(auth, "idempotency_key", key) or key
    if sell:
        gov.consume_exit_authorization(auth.authorization_id, idempotency_key=key,
                                       connector="kraken_paper_trade")
        gov.bind_exit_order_id(auth.authorization_id, order_id="sell://" + key)
    else:
        gov.consume_authorization(auth.authorization_id, idempotency_key=key,
                                  connector="kraken_paper_trade")
        gov.bind_order_id(auth.authorization_id, order_id="buy://" + key)


def test_unified_allocation_mixed_demands_one_transaction(tmp_path):
    gov = gov_at(tmp_path / "g.sqlite3")
    first = gov.allocate([initial_demand(0)])
    assert len(first["approved"]) == 1
    pid = first["approved"][0]["authorization"].position_id
    auth = first["approved"][0]["authorization"]
    consume(gov, auth, "ik0")
    settle(gov, auth, "b0", Decimal("0.3"), Decimal("100"))
    mixed = [
        initial_demand(1, priority=2),
        add_demand(pid, "A00-USD", "DCA_1", "DCA", Decimal("30"), Decimal("98.2"), priority=0),
        add_demand(pid, "A00-USD", "VCAP_1", "VCAP", Decimal("80"), Decimal("92"), priority=1),
    ]
    result = gov.allocate(mixed)
    assert [a["authorization"].position_id for a in result["approved"]] == [pid, "p1"]
    assert result["rejected"] and result["rejected"][0]["action_id"] == "VCAP_1"
    with gov._connect() as conn:
        events = conn.execute("SELECT COUNT(*) FROM events WHERE event_type='CAPITAL_DEMAND_REJECTED'").fetchone()[0]
    assert events == 1


def test_multi_governor_shared_db_concurrency_no_overcommit(tmp_path):
    db = tmp_path / "shared.sqlite3"
    govs = [gov_at(db) for _ in range(4)]
    batches = [[initial_demand(i + b * 25) for i in range(25)] for b in range(4)]
    with ThreadPoolExecutor(max_workers=4) as pool:
        results = list(pool.map(lambda pair: pair[0].allocate(pair[1]), zip(govs, batches)))
    approved = sum(len(r["approved"]) for r in results)
    assert approved <= 74
    for g in govs:
        snap = g.snapshot()
        assert Decimal(snap["pools"]["INITIAL"]["reserved"]) <= Decimal("6250")
        assert snap["open_positions"] + 0 <= 74
    # Repeated idempotency key cannot create a second authorization.
    repeat = govs[0].allocate([initial_demand(0)])
    assert repeat["approved"] == [] and len(repeat["rejected"]) == 1


def test_sell_fill_arrival_order_is_accounting_independent(tmp_path):
    results = []
    for order in ((("s1", Decimal("0.15")), ("s2", Decimal("0.15"))),
                  (("s2", Decimal("0.15")), ("s1", Decimal("0.15")))):
        gov = gov_at(tmp_path / ("sell-%s.sqlite3" % order[0][0]))
        res = gov.allocate([initial_demand(0)])
        auth = res["approved"][0]["authorization"]
        consume(gov, auth, "ik0")
        settle(gov, auth, "b0", Decimal("0.3"), Decimal("100"))
        state = gov.get_position_state("p0")
        lot = state["active_lots"][0]
        basis = lot["remaining_cost_basis_quote"]
        exit_auth = gov.authorize_exit(lot["lot_id"], quantity=Decimal("0.3"),
            limit_price=gross_sell_notional_for_net_target(basis) / Decimal("0.3"),
            idempotency_key="exit")
        consume(gov, exit_auth, "exit", sell=True)
        price = gross_sell_notional_for_net_target(basis) / Decimal("0.3")
        settle(gov, exit_auth, order[0][0], order[0][1], price, is_sell=True)
        settle(gov, exit_auth, order[1][0], order[1][1], price, is_sell=True)
        snap = gov.snapshot()
        results.append({
            "quantity": str(gov.get_position_state("p0")["total_quantity"]) if gov.get_position_state("p0") else "0",
            "recovered": str(snap["pools"]["INITIAL"]["recovered"]),
            "realized": str(snap["realized_pnl_quote"]),
        })
    assert results[0] == results[1]


def test_partial_release_watermark_multiple_cancellations(tmp_path):
    gov = gov_at(tmp_path / "g.sqlite3")
    res = gov.allocate([initial_demand(0)])
    auth = res["approved"][0]["authorization"]
    consume(gov, auth, "ik0")
    settle(gov, auth, "b0", Decimal("0.15"), Decimal("100"), final=False)
    gov.release_unfilled_reservation(auth.authorization_id, confirmed_no_fill=True,
                                     confirmed_unfilled_quantity=Decimal("15"), cancellation_id="c1")
    gov.release_unfilled_reservation(auth.authorization_id, confirmed_no_fill=True,
                                     confirmed_unfilled_quantity=Decimal("15"), cancellation_id="c1")
    with gov._connect() as conn:
        row = conn.execute("SELECT gross_notional,release_evidence_ids,confirmed_cancelled_quantity "
                           "FROM reservations WHERE reservation_id=?", (auth.authorization_id,)).fetchone()
    assert Decimal(row["gross_notional"]) == Decimal("15")
    assert "c1" in json.loads(row["release_evidence_ids"])
    assert Decimal(row["confirmed_cancelled_quantity"]) == Decimal("15")


def test_full_lifecycle_replay_with_restart_and_reinvestment(tmp_path):
    db = tmp_path / "life.sqlite3"
    gov = gov_at(db)
    res = gov.allocate([initial_demand(0)])
    auth = res["approved"][0]["authorization"]
    consume(gov, auth, "ik0")
    settle(gov, auth, "b0", Decimal("0.3"), Decimal("100"))
    # DCA
    da = gov.allocate([add_demand("p0", "A00-USD", "DCA_1", "DCA",
                                  Decimal("30"), Decimal("98.2"), 0)])["approved"][0]["authorization"]
    consume(gov, da, "dca")
    settle(gov, da, "d1", Decimal("30") / Decimal("98.2"), Decimal("98.2"))
    # Restart before exit
    gov = gov_at(db)
    state = gov.get_position_state("p0")
    lot = state["active_lots"][0]
    qty = lot["remaining_quantity"]
    basis = lot["remaining_cost_basis_quote"]
    ex = gov.authorize_exit(lot["lot_id"], quantity=qty,
                            limit_price=gross_sell_notional_for_net_target(basis) / qty,
                            idempotency_key="exit")
    consume(gov, ex, "exit", sell=True)
    price = gross_sell_notional_for_net_target(basis) / qty
    settle(gov, ex, "s1", qty / 2, price, is_sell=True)
    gov = gov_at(db)  # restart between sell fills
    settle(gov, ex, "s2", qty / 2, price, is_sell=True)
    snap = gov.snapshot()
    assert Decimal(snap["pools"]["INITIAL"]["recovered"]) > Decimal("0")
    # Reinvest through the same unified authority.
    reinvest = gov.allocate([initial_demand(1)])
    assert len(reinvest["approved"]) == 1


def test_supervisor_uses_unified_allocation_only():
    src = Path("spectra_alpha2/supervisor.py").read_text()
    gov = Path("spectra_alpha2/governor.py").read_text()
    assert "reserve_initial_scheduled_batch" not in src
    assert "reserve_scheduled_batch" not in src
    assert "self.governor.allocate" in src
    assert "def allocate(" in gov
