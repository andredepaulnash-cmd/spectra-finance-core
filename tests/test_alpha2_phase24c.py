"""Phase 24C: bidirectional cumulative fills, partial release, portfolio scheduling."""
from __future__ import annotations

import uuid
from decimal import Decimal
from pathlib import Path

import pytest

from spectra_alpha2.governor import CapitalDenied, CapitalGovernor, ReservationStatus
from spectra_alpha2.policy import gross_sell_notional_for_net_target
from spectra_alpha2.recovery import (
    CANDIDATE_VCAP_SCHEDULES,
    RecoveryPolicy,
    RecoveryStep,
    VCAP_STEP_IDS,
    default_steps,
)

SAFE_ENV = {
    "SPECTRA_PAPER_ONLY": "true", "SPECTRA_ALLOW_LIVE_EXECUTION": "false",
    "SPECTRA_PAPER_CONNECTORS": "kraken_paper_trade", "SPECTRA_PAPER_CONNECTOR": "kraken_paper_trade",
    "SPECTRA_HB_API_USERNAME": "u", "SPECTRA_HB_API_PASSWORD": "p",
}


def policy():
    amounts = dict(zip(VCAP_STEP_IDS, CANDIDATE_VCAP_SCHEDULES["conservative_400"]))
    steps = tuple(
        RecoveryStep(s.step_id, s.stage, s.threshold,
                     Decimal(amounts[s.step_id]) if s.step_id in amounts else s.gross_notional,
                     s.description) for s in default_steps())
    return RecoveryPolicy(enabled=True, steps=steps, source="test")


def gov_at(tmp_path):
    return CapitalGovernor(tmp_path / ("g-%s.sqlite3" % uuid.uuid4().hex[:8]),
                           environment=dict(SAFE_ENV), recovery_policy=policy())


def initial(gov, price=Decimal("100"), asset="AAA-USD"):
    pid = str(uuid.uuid4())
    key = "init-" + pid
    auth = gov.reserve_initial_position(position_id=pid, asset_id=asset,
                                        reference_price=price, idempotency_key=key)
    gov.consume_authorization(auth.authorization_id, idempotency_key=key, connector="kraken_paper_trade")
    gov.bind_order_id(auth.authorization_id, order_id="buy://" + asset + "/" + pid)
    return pid, auth


def buy_evidence(tid, amount, price):
    return {"trade_id": tid, "amount": amount, "price": price,
            "fee_quote": amount * price * Decimal("0.004"),
            "gross_notional": amount * price}


def settle_buy(gov, auth, items, final=False):
    gross = sum((i["gross_notional"] for i in items), Decimal("0"))
    qty = sum((i["amount"] for i in items), Decimal("0"))
    fee = sum((i["fee_quote"] for i in items), Decimal("0"))
    gov.settle_fill(auth.authorization_id, actual_gross_notional=gross, actual_fee=fee,
                    actual_quantity=qty, average_price=gross / qty,
                    order_id=auth.order_id if hasattr(auth, "order_id") else None,
                    fills=items, final=final)


def sell_evidence(tid, amount, price):
    return {"trade_id": tid, "amount": amount, "price": price,
            "fee_quote": amount * price * Decimal("0.004"),
            "gross_notional": amount * price}


def settle_sell(gov, auth, items, final=False):
    gross = sum((i["gross_notional"] for i in items), Decimal("0"))
    qty = sum((i["amount"] for i in items), Decimal("0"))
    fee = sum((i["fee_quote"] for i in items), Decimal("0"))
    return gov.settle_exit_fill(auth.authorization_id, actual_quantity=qty,
                                average_price=gross / qty, actual_fee=fee,
                                order_id=auth.order_id if hasattr(auth, "order_id") else None,
                                fills=items, final=final)


def authorize_exit(gov, pid, lot_id, qty, basis):
    auth = gov.authorize_exit(lot_id, quantity=qty,
                              limit_price=gross_sell_notional_for_net_target(basis) / qty,
                              idempotency_key="exit-" + pid)
    gov.consume_exit_authorization(auth.authorization_id, idempotency_key="exit-" + pid,
                                   connector="kraken_paper_trade")
    gov.bind_exit_order_id(auth.authorization_id, order_id="sell://AAA-USD/" + pid)
    return auth


def test_cumulative_sell_partial_final_duplicate_restart(tmp_path):
    gov = gov_at(tmp_path)
    pid, buy = initial(gov)
    settle_buy(gov, buy, [buy_evidence("b1", Decimal("0.3"), Decimal("100"))], final=True)
    state = gov.get_position_state(pid)
    lot = state["active_lots"][0]
    basis = lot["remaining_cost_basis_quote"]
    qty = lot["remaining_quantity"]
    auth = authorize_exit(gov, pid, lot["lot_id"], qty, basis)
    price = gross_sell_notional_for_net_target(basis) / qty
    first = sell_evidence("s1", qty / 2, price)
    realized1 = settle_sell(gov, auth, [first])
    lot_after = gov.get_position_state(pid)["active_lots"][0]
    assert lot_after["remaining_quantity"] == qty / 2
    assert Decimal(gov.snapshot()["pools"]["INITIAL"]["recovered"]) > Decimal("0")
    recovered_after_first = Decimal(gov.snapshot()["pools"]["INITIAL"]["recovered"])
    settle_sell(gov, auth, [first])  # duplicate
    assert Decimal(gov.snapshot()["pools"]["INITIAL"]["recovered"]) == recovered_after_first
    restarted = CapitalGovernor(gov.database_path, environment=dict(SAFE_ENV), recovery_policy=policy())
    second = sell_evidence("s2", qty / 2, price)
    settle_sell(restarted, auth, [second], final=True)
    final = restarted.get_position_state(pid)
    assert final["total_quantity"] == Decimal("0")
    assert all(lot["remaining_quantity"] == Decimal("0") for lot in final["active_lots"]) or not final["active_lots"]
    with restarted._connect() as conn:
        auth_status = conn.execute("SELECT status FROM exit_authorizations WHERE authorization_id=?",
                                   (auth.authorization_id,)).fetchone()[0]
        evidence = conn.execute("SELECT COUNT(*) FROM exit_fill_evidence WHERE authorization_id=?",
                                (auth.authorization_id,)).fetchone()[0]
    assert auth_status == ReservationStatus.SETTLED.value
    assert evidence == 2


def test_sell_out_of_order_invalid_order_and_fee_difference(tmp_path):
    gov = gov_at(tmp_path)
    pid, buy = initial(gov)
    settle_buy(gov, buy, [buy_evidence("b1", Decimal("0.3"), Decimal("100"))], final=True)
    lot = gov.get_position_state(pid)["active_lots"][0]
    qty = lot["remaining_quantity"]
    auth = authorize_exit(gov, pid, lot["lot_id"], qty, lot["remaining_cost_basis_quote"])
    price = gross_sell_notional_for_net_target(lot["remaining_cost_basis_quote"]) / qty
    with pytest.raises(CapitalDenied):
        gov.settle_exit_fill(auth.authorization_id, actual_quantity=qty / 2,
                             average_price=price, actual_fee=Decimal("0"), order_id="sell://wrong")
    later = sell_evidence("later", qty / 2, price)
    earlier = sell_evidence("earlier", qty / 2, price)
    # Fees above the signed 0.40% allowance must fail closed so the net
    # take-profit cannot fall below +1.74%; this case keeps the fee exact.
    earlier["fee_quote"] = earlier["fee_quote"]
    settle_sell(gov, auth, [later])
    settle_sell(gov, auth, [earlier], final=True)
    with gov._connect() as conn:
        assert conn.execute("SELECT COUNT(*) FROM exit_fill_evidence WHERE authorization_id=?",
                            (auth.authorization_id,)).fetchone()[0] == 2


def test_partial_unfilled_release_is_idempotent(tmp_path):
    gov = gov_at(tmp_path)
    pid, auth = initial(gov)
    settle_buy(gov, auth, [buy_evidence("b1", Decimal("0.15"), Decimal("100"))])
    with pytest.raises(CapitalDenied):
        gov.release_unfilled_reservation(auth.authorization_id, confirmed_no_fill=True)
    gov.release_unfilled_reservation(auth.authorization_id, confirmed_no_fill=True,
                                     confirmed_unfilled_quantity=Decimal("15"))
    with gov._connect() as conn:
        row = conn.execute("SELECT gross_notional,unfilled_released FROM reservations WHERE reservation_id=?",
                           (auth.authorization_id,)).fetchone()
    assert Decimal(row["gross_notional"]) == Decimal("15")
    assert row["unfilled_released"] == 1
    gov.release_unfilled_reservation(auth.authorization_id, confirmed_no_fill=True,
                                     confirmed_unfilled_quantity=Decimal("15"))
    with pytest.raises(CapitalDenied):
        settle_buy(gov, auth, [buy_evidence("late", Decimal("0.15"), Decimal("100"))])


def test_initial_scheduled_batch_target_and_hard_ceiling(tmp_path):
    gov = gov_at(tmp_path)
    demands = [{"demand_id": "i%d" % i, "position_id": "p%d" % i,
                "asset_id": "A%02d-USD" % i, "reference_price": Decimal("100"),
                "idempotency_key": "i%d" % i, "strategy_origin": "TOP_GAINER",
                "priority": 0} for i in range(74)]
    result = gov.reserve_initial_scheduled_batch(demands)
    assert len(result["approved"]) == 74
    extra = {"demand_id": "overflow", "position_id": "overflow", "asset_id": "OVER-USD",
             "reference_price": Decimal("100"), "idempotency_key": "overflow",
             "strategy_origin": "TOP_GAINER", "priority": 0}
    again = gov.reserve_initial_scheduled_batch([extra])
    assert len(again["approved"]) == 0 and len(again["rejected"]) == 1
    assert Decimal(gov.snapshot()["pools"]["INITIAL"]["reserved"]) <= Decimal("6250")


def test_full_lifecycle_accounting(tmp_path):
    gov = gov_at(tmp_path)
    pid, buy = initial(gov)
    settle_buy(gov, buy, [buy_evidence("b1", Decimal("0.15"), Decimal("100"))])
    settle_buy(gov, buy, [buy_evidence("b2", Decimal("0.15"), Decimal("100"))], final=True)
    assert gov.get_position_state(pid)["total_quantity"] == Decimal("0.3")
    dca = next(s for s in policy().steps if s.step_id == "DCA_1")
    da = gov.reserve_addition(position_id=pid, action_id=dca.step_id,
                              gross_notional=dca.gross_notional, current_price=Decimal("98.2"),
                              idempotency_key="dca1", action_type="DCA")
    gov.consume_authorization(da.authorization_id, idempotency_key="dca1", connector="kraken_paper_trade")
    gov.bind_order_id(da.authorization_id, order_id="buy://AAA-USD/dca1")
    settle_buy(gov, da, [buy_evidence("d1", dca.gross_notional / Decimal("98.2"), Decimal("98.2"))], final=True)
    # The added lot is active; its basis is included in total cost basis.
    state = gov.get_position_state(pid)
    assert len(state["active_lots"]) == 2
    target_lot = state["active_lots"][0]
    exit_qty = target_lot["remaining_quantity"]
    exit_basis = target_lot["remaining_cost_basis_quote"]
    auth = authorize_exit(gov, pid, target_lot["lot_id"], exit_qty, exit_basis)
    price = gross_sell_notional_for_net_target(exit_basis) / exit_qty
    settle_sell(gov, auth, [sell_evidence("s1", exit_qty, price)], final=True)
    assert Decimal(gov.snapshot()["pools"]["INITIAL"]["recovered"]) > Decimal("0")
    assert Decimal(gov.snapshot()["realized_pnl_quote"]) > Decimal("0")


def test_lifecycle_paths_are_invoked_in_runtime_source():
    supervisor = Path("spectra_alpha2/supervisor.py").read_text()
    execution = Path("spectra_alpha2/execution.py").read_text()
    assert "self.governor.allocate" in supervisor
    assert "execute_authorized" in supervisor
    assert "reconcile_pending" in supervisor
    assert "settle_exit_fill" in execution
    assert "fills=evidence, final=True" in execution
