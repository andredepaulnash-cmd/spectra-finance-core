"""MARKET-only strategy orders and four-minute replacement policy."""
from __future__ import annotations

from decimal import Decimal
from pathlib import Path
from unittest import TestCase

from spectra_alpha2 import governor as govmod, order_builder, policy
from spectra_alpha2.order_recovery import REPLACEMENT_AFTER_SECONDS, replacement_decision

ROOT = Path(__file__).resolve().parents[1]


def draft():
    return order_builder.build_take_profit_market_order(
        trading_pair="AAA-USD", remaining_quantity=Decimal("1"),
        fee_inclusive_cost_basis=Decimal("100.4"),
        base_amount_increment=Decimal("0.00000001"), price_increment=Decimal("0.01"))


class MarketOrderTests(TestCase):
    def test_initial_and_exit_orders_are_market(self):
        d = draft()
        self.assertEqual(d.request_body["order_type"], "MARKET")
        self.assertNotIn("price", d.request_body)
        self.assertGreater(d.limit_price, Decimal("100.4"))

    def test_supervisor_uses_market_exit_builder(self):
        src = (ROOT / "spectra_alpha2" / "supervisor.py").read_text(encoding="utf-8")
        self.assertIn("build_take_profit_market_order(", src)

    def test_legacy_limit_builder_remains_for_compatibility(self):
        d = order_builder.build_take_profit_limit_order(
            trading_pair="AAA-USD", remaining_quantity=Decimal("1"),
            fee_inclusive_cost_basis=Decimal("100.4"),
            base_amount_increment=Decimal("0.00000001"), price_increment=Decimal("0.01"))
        self.assertEqual(d.request_body["order_type"], "LIMIT")

    def test_exit_receipt_accepts_market_without_resting_price(self):
        src = (ROOT / "spectra_alpha2" / "governor.py").read_text(encoding="utf-8")
        self.assertIn('if order_type not in {"MARKET", "LIMIT"}', src)
        self.assertIn("if order_type == \"LIMIT\":", src)


class ReplacementPolicyTests(TestCase):
    def test_four_minutes_required(self):
        d = replacement_decision(submitted_at=100, now=100 + REPLACEMENT_AFTER_SECONDS - 1,
                                 connector_status="CANCELLED", authorized_quantity=Decimal("10"),
                                 confirmed_filled_quantity=Decimal("0"))
        self.assertFalse(d.eligible)
        self.assertEqual(d.reason, "four_minutes_not_elapsed")

    def test_confirmed_terminal_is_replaceable_after_four_minutes(self):
        d = replacement_decision(submitted_at=100, now=400, connector_status="REJECTED",
                                 authorized_quantity=Decimal("10"),
                                 confirmed_filled_quantity=Decimal("0"))
        self.assertTrue(d.eligible)
        self.assertEqual(d.replaceable_quantity, Decimal("10"))

    def test_uncertain_is_never_blindly_replaced(self):
        d = replacement_decision(submitted_at=100, now=400, connector_status="FILLED",
                                 authorized_quantity=Decimal("10"),
                                 confirmed_filled_quantity=Decimal("0"), uncertain=True)
        self.assertFalse(d.eligible)
        self.assertIn("uncertain", d.reason)

    def test_partial_fill_replaces_only_remainder(self):
        d = replacement_decision(submitted_at=100, now=400, connector_status="OPEN",
                                 authorized_quantity=Decimal("10"),
                                 confirmed_filled_quantity=Decimal("4"),
                                 cancel_confirmed=True)
        self.assertTrue(d.eligible)
        self.assertEqual(d.replaceable_quantity, Decimal("6"))

    def test_live_order_with_trade_evidence_is_not_replaced(self):
        d = replacement_decision(submitted_at=100, now=400, connector_status="PARTIALLY_FILLED",
                                 authorized_quantity=Decimal("10"),
                                 confirmed_filled_quantity=Decimal("4"),
                                 has_trade_evidence=True)
        self.assertFalse(d.eligible)
        self.assertIn("original_may_fill", d.reason)
