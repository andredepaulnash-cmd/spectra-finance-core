"""Pure policy for four-minute unfilled/failed order replacement.

Read-only: computes eligibility from connector evidence. It never submits,
cancels, settles, or modifies any order. The caller must apply normal
CapitalGovernor authorization before any replacement order exists.
"""
from __future__ import annotations

from dataclasses import dataclass
from decimal import Decimal
from typing import Any

REPLACEMENT_AFTER_SECONDS = 240
ZERO = Decimal("0")


@dataclass(frozen=True, slots=True)
class ReplacementDecision:
    eligible: bool
    reason: str
    replaceable_quantity: Decimal

    def to_dict(self) -> dict:
        return {"eligible": self.eligible, "reason": self.reason,
                "replaceable_quantity": str(self.replaceable_quantity)}


def replacement_decision(
    *,
    submitted_at: float,
    now: float,
    connector_status: str | None,
    authorized_quantity: Decimal,
    confirmed_filled_quantity: Decimal,
    uncertain: bool = False,
    cancel_confirmed: bool | None = None,
    has_trade_evidence: bool = False,
) -> ReplacementDecision:
    """Decide whether an order may be replaced, and for how much.

    Rules:
      - UNCERTAIN is never replaceable until reconciled.
      - Open/partially filled orders need a confirmed terminal/no-fill state
        (or a confirmed cancellation) before replacement.
      - Four minutes must have elapsed since submission.
      - Only the verified unfilled remainder may be replaced.
    """
    status = str(connector_status or "").upper()
    if uncertain:
        return ReplacementDecision(False, "uncertain_execution_requires_reconciliation", ZERO)
    if now - submitted_at < REPLACEMENT_AFTER_SECONDS:
        return ReplacementDecision(False, "four_minutes_not_elapsed", ZERO)
    remaining = authorized_quantity - confirmed_filled_quantity
    if remaining <= ZERO:
        return ReplacementDecision(False, "no_unfilled_quantity", ZERO)
    if has_trade_evidence and status not in {"CANCELLED", "CANCELED", "REJECTED", "FAILED", "EXPIRED"}:
        return ReplacementDecision(False, "trade_evidence_present_original_may_fill", ZERO)
    if status in {"CANCELLED", "CANCELED", "REJECTED", "FAILED", "EXPIRED"}:
        return ReplacementDecision(True, "confirmed_terminal_without_fill", remaining)
    if status == "OPEN" and cancel_confirmed is True:
        return ReplacementDecision(True, "confirmed_cancelled_after_timeout", remaining)
    if status == "PARTIALLY_FILLED" and cancel_confirmed is True:
        return ReplacementDecision(True, "confirmed_cancelled_remainder", remaining)
    return ReplacementDecision(False, "original_order_still_live", ZERO)
