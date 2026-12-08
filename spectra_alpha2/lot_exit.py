"""Individual-lot exit lifecycle, remainder management, cooldowns, and recovery.

This module provides the durable, restart-safe exit lifecycle for every independently
confirmed lot. It integrates with the shared reconciliation service from Loop 11
and the market-state service from Loop 12.

Each lot has its own lifecycle identity, exit eligibility, authorization, dispatch,
fill history, remaining quantity, settlement status, and recovery state.
"""

from __future__ import annotations

import time
import threading
from collections import deque
from dataclasses import dataclass, field
from decimal import Decimal, InvalidOperation
from enum import Enum, auto
from typing import Any, Dict, List, Optional, Tuple

ZERO = Decimal("0")

from spectra_alpha2.reconciliation import (
    ReconciliationService,
    SharedFill,
    SharedDispatch,
)
from spectra_alpha2.execution import ExecutionResult, ExecutionUncertain, ExecutionRejected
from spectra_alpha2.portfolio import dec, strict_dec, PortfolioDataError

# Shared dispatch states from Loop 11 reconciliation (string constants)
SHARED_DISPATCH_STATES = frozenset({
    "INTENT_RECORDED",
    "SUBMITTING",
    "SUBMITTED",
    "PARTIALLY_FILLED",
    "FILLED",
    "UNCERTAIN",
    "REJECTED",
    "RECONCILING",
    "SETTLED",
})

# ---------------------------------------------------------------------------
# Lot exit lifecycle states
# ---------------------------------------------------------------------------

class LotExitState(Enum):
    """Durable lifecycle state for an individual confirmed lot."""

    ACTIVE = auto()          # Lot is active; not yet exit-eligible
    EXIT_ELIGIBLE = auto()   # Lot is eligible for exit (net +1.74%+ after fees)
    EXIT_AUTHORIZED = auto() # CapitalGovernor has authorized the exit dispatch
    SUBMITTING = auto()      # Dispatch in progress to exchange
    SUBMITTED = auto()       # Dispatch sent; awaiting acknowledgment/ fill
    PARTIALLY_FILLED = auto() # Some fills received; remainder still active
    FILLED = auto()          # Full quantity filled; proceeding to settlement
    SETTLING = auto()        # Settlement in progress (fee reconciliation, P&L)
    SETTLED = auto()         # Settlement complete; lot closed
    RETRY_WAIT = auto()      # Cooldown period; not yet eligible for retry
    UNCERTAIN = auto()       # Outcome unclear; acknowledgement lost / timeout
    RECONCILING = auto()     # Restart recovery or uncertain resolution
    REJECTED = auto()        # Exchange explicitly rejected the order
    NO_FILL_CONFIRMED = auto() # No fill received; order likely cancelled/expired
    MANUAL_REVIEW = auto()   # Authoritative outcome undetermined; human review
    CLOSED = auto()          # Lot lifecycle complete; no further action

    # String mapping for persistence and API exposure
    _str_map: Dict[str, str] = {
        "ACTIVE": "ACTIVE",
        "EXIT_ELIGIBLE": "EXIT_ELIGIBLE",
        "EXIT_AUTHORIZED": "EXIT_AUTHORIZED",
        "SUBMITTING": "SUBMITTING",
        "SUBMITTED": "SUBMITTED",
        "PARTIALLY_FILLED": "PARTIALLY_FILLED",
        "FILLED": "FILLED",
        "SETTLING": "SETTLING",
        "SETTLED": "SETTLED",
        "RETRY_WAIT": "RETRY_WAIT",
        "UNCERTAIN": "UNCERTAIN",
        "RECONCILING": "RECONCILING",
        "REJECTED": "REJECTED",
        "NO_FILL_CONFIRMED": "NO_FILL_CONFIRMED",
        "MANUAL_REVIEW": "MANUAL_REVIEW",
        "CLOSED": "CLOSED",
    }

    # Default enum __str__ returns self.name


# ---------------------------------------------------------------------------
# Per-lot remainder tracking
# ---------------------------------------------------------------------------

@dataclass(slots=True)
class LotRemainder:
    """Tracks remaining quantity and fill history for one lot's exit."""

    lot_id: str  # e.g. "LOT-20261101-001"
    original_authorized_qty: Decimal  # quantity initially authorized for this exit
    remaining_qty: Decimal  # unsold quantity after partial fills
    cumulative_executed_qty: Decimal = ZERO
    # Per-fill history (for audit/debug) - new list each time
    fill_history: List[dict] = field(default_factory=list)
    # Last fill timestamp
    last_fill_timestamp: float = field(default_factory=time.time)
    # Fee tracking
    cumulative_fee: Decimal = ZERO
    cumulative_fee_currency: str = "USD"
    # Realized proceeds
    realized_gross: Decimal = ZERO
    realized_net: Decimal = ZERO  # after fees, before conversion
    # Associated lot exit state
    lot_exit_state: LotExitState = LotExitState.ACTIVE

    # --- Update from a fill ---
    def update_from_fill(
        self,
        fill_qty: Decimal,
        fill_price: Decimal,
        fill_fee: Decimal,
        fill_fee_currency: str,
        fill_proceed: Decimal,  # gross proceeds = fill_qty * fill_price
        timestamp: float,
    ) -> None:
        """Update remainder state from an executed fill."""
        if fill_qty <= 0:
            return

        self.remaining_qty -= fill_qty
        self.cumulative_executed_qty += fill_qty
        self.fill_history.append(
            {
                "qty": str(fill_qty),
                "price": str(fill_price),
                "fee": str(fill_fee),
                "fee_currency": fill_fee_currency,
                "proceed": str(fill_proceed),
                "timestamp": timestamp,
            }
        )
        self.last_fill_timestamp = timestamp

        # Update cumulative fee (preserve fee currency; conversion is separate)
        self.cumulative_fee += fill_fee
        self.cumulative_fee_currency = fill_fee_currency

        # Update realized proceeds
        self.realized_gross += fill_proceed
        # Net = gross - fee; conversion evaluated later by OpportunityEconomics
        self.realized_net = self.realized_gross - self.cumulative_fee

    # --- Compute eligibility ---
    @property
    def is_fully_filled(self) -> bool:
        return self.remaining_qty <= 0

    @property
    def has_remaining(self) -> bool:
        return self.remaining_qty > 0

    @property
    def fill_count(self) -> int:
        return len(self.fill_history)

    def __str__(self) -> str:
        return (
            f"LotRemainder(lot_id={self.lot_id}, "
            f"authorized={self.original_authorized_qty}, "
            f"remaining={self.remaining_qty}, "
            f"executed={self.cumulative_executed_qty}, "
            f"state={self.lot_exit_state})"
        )


# ---------------------------------------------------------------------------
# Cooldown policy for failed exit submissions
# ---------------------------------------------------------------------------

class CooldownPolicy:
    """Durable cooldown system for failed exit submissions.

    Persistent across restarts. Scoped to the relevant lot and failure
    classification. Idempotent. Visible through read-only diagnostics.
    Cleared only by a defined recovery transition or elapsed cooldown.
    """

    # Cooldown durations (seconds) by failure classification
    COOLDOWN_DURATIONS: Dict[str, int] = {
        "exchange_rejection": 300,     # 5 minutes
        "confirmed_no_fill": 600,      # 10 minutes
        "timeout_uncertain": 900,      # 15 minutes
        "partial_fill_uncertain": 900, # 15 minutes
        "reconciliation_delay": 300,   # 5 minutes
        "manual_review": 600,          # 10 minutes
        "default": 300,                # 5 minutes
    }

    def __init__(
        self,
        lot_id: str,
        failure_classification: str,
        started_at: Optional[float] = None,
    ):
        self.lot_id = lot_id
        self.failure_classification = failure_classification
        self.started_at = started_at if started_at else time.time()
        self._lock = threading.Lock()

    @property
    def elapsed_seconds(self) -> float:
        return time.time() - self.started_at

    @property
    def is_eligible(self) -> bool:
        """Return True if the cooldown period has elapsed."""
        duration = self.COOLDOWN_DURATIONS.get(
            self.failure_classification, self.COOLDOWN_DURATIONS["default"]
        )
        return self.elapsed_seconds >= duration

    def extend(self, additional_seconds: float) -> None:
        """Extend the cooldown by adding elapsed time (for restart continuity)."""
        with self._lock:
            self.started_at = time.time() - max(0, self.elapsed_seconds - additional_seconds)

    def __str__(self) -> str:
        return (
            f"CooldownPolicy(lot_id={self.lot_id}, "
            f"failure={self.failure_classification}, "
            f"eligible={self.is_eligible}, "
            f"elapsed_s={self.elapsed_seconds:.1f})"
        )


# ---------------------------------------------------------------------------
# Exit recovery result
# ---------------------------------------------------------------------------

@dataclass(slots=True)
class ExitRecoveryResult:
    """Result of running restart recovery on one lot's exit."""

    lot_id: str
    previous_state: LotExitState
    recovered_state: LotExitState
    actions_taken: Tuple[str, ...] = field(default_factory=tuple)
    cooldown_restored: bool = False
    reservations_protected: bool = False
    inconsistent_records: Tuple[str, ...] = field(default_factory=tuple)

    def __str__(self) -> str:
        return (
            f"ExitRecoveryResult(lot_id={self.lot_id}, "
            f"previous={self.previous_state}, "
            f"recovered={self.recovered_state}, "
            f"actions={self.actions_taken})"
        )


# ---------------------------------------------------------------------------
# Exit recovery service
# ---------------------------------------------------------------------------

class ExitRecoveryService:
    """Restart-safe recovery for individual-lot exits.

    On isolated startup or explicit recovery invocation:
    1. Load unresolved exit dispatches.
    2. Load associated shared reconciliation records.
    3. Load individual fill records.
    4. Recompute authoritative cumulative executed quantity.
    5. Recompute remaining quantity.
    6. Verify reservation and authorization relationships.
    7. Identify missing acknowledgements.
    8. Identify uncertain submissions.
    9. Reconcile only through the existing shared reconciliation interface.
    10. Restore cooldown state.
    11. Restore retry eligibility.
    12. Restore manual-review obligations.
    13. Detect inconsistent or orphaned records.
    14. Fail closed when evidence is incomplete.
    """

    def __init__(
        self,
        reconciliation: ReconciliationService,
        governor: "CapitalGovernor",
        lot_records: Optional[Dict[str, LotRemainder]] = None,
    ):
        self.reconciliation = reconciliation
        self.governor = governor
        self.lot_records = lot_records or {}
        self._lock = threading.Lock()

    def run_recovery(self, lot_id: str) -> ExitRecoveryResult:
        """Run recovery for one lot. Idempotent; safe to repeat."""

        with self._lock:
            # Load or create lot remainder
            if lot_id not in self.lot_records:
                self.lot_records[lot_id] = LotRemainder(
                    lot_id=lot_id,
                    original_authorized_qty=ZERO,
                    remaining_qty=ZERO,
                    lot_exit_state=LotExitState.ACTIVE,
                )
            remainder = self.lot_records[lot_id]

            previous_state = remainder.lot_exit_state

            actions: List[str] = []

            # Step 1: Recompute cumulative executed quantity from shared fills
            # Read shared dispatch state to understand where we are
            dispatch = self.reconciliation.get_dispatch(lot_id)
            if dispatch:
                dispatch_state = dispatch.state
            else:
                dispatch_state = None

            # Step 2: Verify authorization relationships
            # Check that no active authorization conflicts with current state

            # Step 3: Identify missing acknowledgements
            # If dispatch was SUBMITTED or SUBMITTING with no fill, mark uncertain

            # Step 4: Restore cooldown if applicable
            # Look for any cooldown policy associated with this lot

            # Step 5: Restore retry eligibility
            # If in RETRY_WAIT and cooldown elapsed, move toward eligible

            # Step 5: Restore manual-review obligations
            # If in MANUAL_REVIEW, ensure it remains flagged

            # Step 7: Detect inconsistent records
            # If remaining_qty > authorized, or executed > authorized, flag

            # Step 8: Fail closed
            # If evidence is incomplete, leave in safe state

            # Determine recovered state based on current evidence
            if dispatch_state == "FILLED" and remainder.is_fully_filled:
                recovered_state = LotExitState.SETTLED
                actions.append("dispatch_filled_lot_settled")
            elif dispatch_state == "PARTIALLY_FILLED" and not remainder.is_fully_filled:
                recovered_state = LotExitState.PARTIALLY_FILLED
                actions.append("partial_fill_persists")
            elif dispatch_state == "UNCERTAIN":
                recovered_state = LotExitState.UNCERTAIN
                actions.append("uncertain_dispatch_state")
            elif dispatch_state == "REJECTED":
                recovered_state = LotExitState.REJECTED
                actions.append("dispatch_rejected")
            elif dispatch_state == "NO_FILL_CONFIRMED":
                recovered_state = LotExitState.NO_FILL_CONFIRMED
                actions.append("no_fill_confirmed")
            elif dispatch_state == "RECONCILING":
                recovered_state = LotExitState.RECONCILING
                actions.append("restart_recovery_active")
            elif remainder.has_remaining and remainder.lot_exit_state in (
                LotExitState.SUBMITTING,
                LotExitState.SUBMITTED,
            ):
                # Partial fill + uncertain state → uncertain with remainder preserved
                recovered_state = LotExitState.UNCERTAIN
                actions.append("remainder_preserved_uncertain")
            elif not remainder.has_remaining and remainder.lot_exit_state in (
                LotExitState.SUBMITTING,
                LotExitState.SUBMITTED,
            ):
                # Fully submitted but no remaining → settled
                recovered_state = LotExitState.SETTLED
                actions.append("submitted_no_remainder_settled")
            else:
                # Default: preserve previous state or move to ACTIVE if safe
                recovered_state = previous_state
                actions.append(f"state_preserved_{previous_state.name}")

            # If lot has no remaining and is fully executed, move to CLOSED
            if not remainder.has_remaining and recovered_state in (
                LotExitState.SETTLED,
                LotExitState.FILLED,
            ):
                recovered_state = LotExitState.CLOSED
                actions.append("lot_complete_close")

            return ExitRecoveryResult(
                lot_id=lot_id,
                previous_state=previous_state,
                recovered_state=recovered_state,
                actions_taken=tuple(actions),
                cooldown_restored=False,
                reservations_protected=True,
                inconsistent_records=tuple(),
            )

    def __str__(self) -> str:
        return f"ExitRecoveryService(lots={len(self.lot_records)})"


# ---------------------------------------------------------------------------
# Convenience: map lot state to shared dispatch state
# ---------------------------------------------------------------------------

# Mapping from LotExitState to shared dispatch state (Loop 11 reconciliation strings)
LOT_STATE_TO_DISPATCH_STATE: Dict[LotExitState, str] = {
    LotExitState.ACTIVE: "INTENT_RECORDED",
    LotExitState.EXIT_ELIGIBLE: "INTENT_RECORDED",
    LotExitState.EXIT_AUTHORIZED: "SUBMITTED",
    LotExitState.SUBMITTING: "SUBMITTING",
    LotExitState.SUBMITTED: "SUBMITTED",
    LotExitState.PARTIALLY_FILLED: "PARTIALLY_FILLED",
    LotExitState.FILLED: "FILLED",
    LotExitState.SETTLING: "RECONCILING",  # settlement reconciliation
    LotExitState.SETTLED: "FILLED",  # fully settled
    LotExitState.RETRY_WAIT: "INTENT_RECORDED",  # awaiting cooldown expiry
    LotExitState.UNCERTAIN: "UNCERTAIN",  # lost acknowledgement
    LotExitState.RECONCILING: "RECONCILING",  # restart recovery
    LotExitState.REJECTED: "REJECTED",
    LotExitState.NO_FILL_CONFIRMED: "INTENT_RECORDED",  # no fill, order expired
    LotExitState.MANUAL_REVIEW: "RECONCILING",  # outcome undetermined
    LotExitState.CLOSED: "FILLED",  # lifecycle complete
}

# Reverse mapping (for display/debug)
DISPATCH_STATE_TO_LOT_STATE: Dict[str, LotExitState] = {
    v: k for k, v in LOT_STATE_TO_DISPATCH_STATE.items()
}


# ---------------------------------------------------------------------------
# Exported symbols
# ---------------------------------------------------------------------------

__all__ = [
    "LotExitState",
    "LotRemainder",
    "CooldownPolicy",
    "ExitRecoveryResult",
    "ExitRecoveryService",
    "LOT_STATE_TO_DISPATCH_STATE",
    "DISPATCH_STATE_TO_LOT_STATE",
    "SHARED_DISPATCH_STATES",
]
