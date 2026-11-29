"""Connector-precision dust closure: explicit, auditable, and bounded."""
from __future__ import annotations

from decimal import Decimal
from unittest import TestCase

from spectra_alpha2 import policy
from spectra_alpha2.governor import CapitalDenied, CapitalGovernor
from spectra_alpha2.recovery import RecoveryPolicy, default_steps

ENV = {
    "SPECTRA_PAPER_ONLY": "true", "SPECTRA_ALLOW_LIVE_EXECUTION": "false",
    "SPECTRA_PAPER_CONNECTORS": "kraken_paper_trade", "SPECTRA_PAPER_CONNECTOR": "kraken_paper_trade",
    "SPECTRA_HB_API_USERNAME": "u", "SPECTRA_HB_API_PASSWORD": "p",
}


def gov(tmp):
    return CapitalGovernor(tmp / "g.sqlite3", environment=ENV,
                           recovery_policy=RecoveryPolicy(enabled=True, steps=default_steps()))


def position(g, pid="p1"):
    auth = g.allocate([{"demand_id": "init", "position_id": pid, "asset_id": "AAA-USD",
                        "reference_price": Decimal("100"), "idempotency_key": "ik-" + pid,
                        "strategy_origin": "TOP_GAINER", "priority": 2}])["approved"][0]["authorization"]
    g.consume_authorization(auth.authorization_id, idempotency_key=auth.idempotency_key,
                            connector="kraken_paper_trade")
    g.bind_order_id(auth.authorization_id, order_id="buy://" + auth.idempotency_key)
    qty = auth.gross_notional / Decimal("100")
    gross = qty * Decimal("100")
    fee = gross * policy.BUY_FEE_RATE
    g.settle_fill(auth.authorization_id, actual_gross_notional=gross, actual_fee=fee,
                  actual_quantity=qty, average_price=Decimal("100"), final=True,
                  fills=[{"trade_id": "buy-1", "amount": qty, "price": Decimal("100"),
                          "fee_quote": fee, "gross_notional": gross}])
    lot = g.get_position_state(pid)["active_lots"][0]
    return lot, qty


def exit_sell(g, lot, qty, tid="sell-1"):
    basis = Decimal(lot["remaining_cost_basis_quote"]) * qty / Decimal(lot["remaining_quantity"])
    price = policy.gross_sell_notional_for_net_target(basis) / qty
    exa = g.authorize_exit(lot["lot_id"], quantity=qty, limit_price=price, idempotency_key="exit-1")
    g.consume_exit_authorization(exa.authorization_id, idempotency_key=exa.idempotency_key,
                                 connector="kraken_paper_trade")
    g.bind_exit_order_id(exa.authorization_id, order_id="sell://" + exa.idempotency_key)
    gross = qty * price
    fee = gross * policy.SELL_FEE_RATE
    g.settle_exit_fill(exa.authorization_id, actual_quantity=qty, average_price=price,
                       actual_fee=fee, final=True,
                       fills=[{"trade_id": tid, "amount": qty, "price": price,
                               "fee_quote": fee, "gross_notional": gross}])
    return exa


class DustClosureTests(TestCase):
    def test_exact_closure_needs_no_dust_rule(self):
        import tempfile
        from pathlib import Path
        with tempfile.TemporaryDirectory() as d:
            g = gov(Path(d)); lot, qty = position(g)
            exit_sell(g, lot, qty)
            state = g.get_position_state("p1")
            self.assertEqual(state["total_quantity"], Decimal("0"))
            self.assertEqual(g.close_position("p1", confirmed_all_exits_reconciled=True),
                             state["active_lots"][0]["realized_pnl_quote"] if False else g.snapshot()["realized_pnl_quote"])

    def test_connector_dust_is_resolved_and_recorded(self):
        import tempfile
        from pathlib import Path
        with tempfile.TemporaryDirectory() as d:
            g = gov(Path(d)); lot, qty = position(g)
            sold = qty - policy.DUST_QUANTUM
            exit_sell(g, lot, sold)
            state = g.get_position_state("p1")
            self.assertEqual(state["total_quantity"], Decimal("0"))
            with g._connect() as c:
                row = c.execute("SELECT dust_quantity,status FROM position_lots WHERE lot_id=?",
                                (lot["lot_id"],)).fetchone()
                events = c.execute("SELECT event_type,payload FROM events WHERE event_type='NON_EXECUTABLE_DUST_RESOLVED'").fetchall()
            self.assertEqual(Decimal(row["dust_quantity"]), policy.DUST_QUANTUM)
            self.assertEqual(row["status"], "RESOLVED")
            self.assertEqual(len(events), 1)
            self.assertIn(str(policy.DUST_QUANTUM), events[0]["payload"])
            g.close_position("p1", confirmed_all_exits_reconciled=True)

    def test_confirmed_recovery_filled_lot_can_authorize_exit(self):
        import tempfile
        from pathlib import Path
        with tempfile.TemporaryDirectory() as d:
            g = gov(Path(d)); lot, qty = position(g)
            with g._connect() as c:
                c.execute("UPDATE position_lots SET status='FILLED' WHERE lot_id=?", (lot["lot_id"],))
            exa = exit_sell(g, g.get_position_state("p1")["active_lots"][0], qty)
            self.assertEqual(exa.quantity, qty)

    def test_meaningful_remaining_quantity_is_never_dust(self):
        import tempfile
        from pathlib import Path
        with tempfile.TemporaryDirectory() as d:
            g = gov(Path(d)); lot, qty = position(g)
            remaining = policy.DUST_QUANTUM * Decimal("100")
            exit_sell(g, lot, qty - remaining)
            state = g.get_position_state("p1")
            self.assertEqual(state["total_quantity"], remaining)
            with g._connect() as c:
                row = c.execute("SELECT dust_quantity,status FROM position_lots WHERE lot_id=?",
                                (lot["lot_id"],)).fetchone()
                events = c.execute("SELECT COUNT(*) FROM events WHERE event_type='NON_EXECUTABLE_DUST_RESOLVED'").fetchone()[0]
            self.assertEqual(Decimal(row["dust_quantity"]), Decimal("0"))
            self.assertEqual(row["status"], "ACTIVE")
            self.assertEqual(events, 0)
            with self.assertRaises(CapitalDenied):
                g.close_position("p1", confirmed_all_exits_reconciled=True)
