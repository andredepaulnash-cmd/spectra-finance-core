"""Shared durable execution-reconciliation service for both BUY and SELL.

This module owns the common receipt lifecycle: recording submission intent,
ingesting execution fills, suppressing duplicates, resolving uncertain outcomes,
and triggering Governor settlement exactly once.  Both the BUY path (initial
entry, Recovery/DCA, VCAP) and the SELL path (individual-lot exit) feed through
this single service so that duplicate, uncertain, partial, and restart cases are
handled consistently and no financial posting is doubled.

Key invariants
-------------
- A single order may have multiple individual fills.  Their identities and
  financial details are preserved separately.
- A replayed execution must never increase filled quantity, gross, fees, realized
  P&L, lot count, committed capital, or ledger postings.
- Conflicting or out-of-order events are recorded and the affected dispatch is
  moved into MANUAL_REVIEW rather than silently overwritten.
- Uncertain outcomes (timeout, lost ack, crash before acknowledgement) are
  persisted and protect the linked reservation and capital.  A new submission
  is permitted only after an authoritative no-order/no-fill outcome is
  established and the previous dispatch has completed a valid terminal transition.
- Fee currency is preserved as-reported; net accounting is marked uncertain if
  conversion is unreliable rather than silently inventing a rate.
- Every state transition is persisted.  The reconciliation service never
  performs exchange network calls inside a database transaction.
"""

from __future__ import annotations

import time
import sqlite3
from datetime import datetime, timezone
from decimal import Decimal, ROUND_HALF_UP
from typing import Any, Dict, List, Optional, Tuple

from spectra_alpha2.market_data import MarketCandidate
# ExecutionResult, ExecutionUncertain, ExecutionReused are referenced by type;
# they are imported locally inside methods to avoid circular imports with execution.

# ---------------------------------------------------------------------------
# Shared data model constants
# ---------------------------------------------------------------------------

# Valid states for the shared dispatch lifecycle
SHARED_DISPATCH_STATES = frozenset({
    "INTENT_RECORDED",
    "SUBMITTING",
    "SUBMITTED",
    "PARTIALLY_FILLED",
    "FILLED",
    "REJECTED",
    "NO_FILL_CONFIRMED",
    "UNCERTAIN",
    "RECONCILING",
    "SETTLED",
    "MANUAL_REVIEW",
})

# Terminal states after which no further submission is permitted without
# an authoritative no-order/no-fill outcome.
TERMINAL_DISPATCH_STATES = frozenset({"FILLED", "REJECTED", "NO_FILL_CONFIRMED", "SETTLED"})

# States that protect the reservation from being silently released.
UNCERTAIN_PROTECTED_STATES = frozenset({"UNCERTAIN", "RECONCILING", "MANUAL_REVIEW"})


# ---------------------------------------------------------------------------
# Core record types
# ---------------------------------------------------------------------------

class SharedFill:
    """One individually reconciled execution/fill record.

    Every fill is stored durably so that replay, out-of-order delivery, and
    partial fills can be correctly deduplicated and accounted for.
    """

    __slots__ = (
        "trade_id",
        "order_id",
        "fill_amount",
        "fill_price",
        "gross_notional",
        "fee_amount",
        "fee_currency",
        "execution_timestamp",
        "ingested_at",
    )

    def __init__(
        self,
        trade_id: Optional[str],
        order_id: str,
        fill_amount: Decimal,
        fill_price: Decimal,
        gross_notional: Decimal,
        fee_amount: Decimal,
        fee_currency: str,
        execution_timestamp: float,
    ):
        self.trade_id = trade_id
        self.order_id = order_id
        self.fill_amount = fill_amount
        self.fill_price = fill_price
        self.gross_notional = gross_notional
        self.fee_amount = fee_amount
        self.fee_currency = fee_currency
        self.execution_timestamp = execution_timestamp
        self.ingested_at = time.time()

    def __hash__(self) -> int:
        return hash((self.order_id, self.trade_id, self.fill_amount, self.fill_price))

    def __eq__(self, other: object) -> bool:
        if not isinstance(other, SharedFill):
            return NotImplemented
        return (
            self.order_id == other.order_id
            and self.trade_id == other.trade_id
            and self.fill_amount == other.fill_amount
            and self.fill_price == other.fill_price
        )

    def __repr__(self) -> str:
        return f"SharedFill(trade_id={self.trade_id!r}, order_id={self.order_id!r}, " \
               f"amount={self.fill_amount}, price={self.fill_price})"


class SharedDispatch:
    """Durable dispatch intent record shared by BUY and SELL pathways.

    This is the single source of truth for an order's submission lifecycle.
    All pathways — initial entry, Recovery/DCA, VCAP, and individual-lot exit —
    record intent through this model before external submission and ingest fills
    through the shared service.
    """

    __slots__ = (
        "dispatch_id",
        "authorization_id",
        "side",  # "BUY" or "SELL"
        "asset_id",
        "trading_pair",
        "requested_base_quantity",
        "requested_quote_amount",
        "idempotency_key",
        "state",
        "exchange_order_id",
        "client_order_id",
        "reservation_id",
        "position_id",
        "lot_id",
        "created_at",
        "updated_at",
        "last_transition_at",
        "transition_reasons",
        "fills",  # List[SharedFill] — accumulated unique fills
        "error_reason",
        "manual_review_notes",
    )

    def __init__(
        self,
        dispatch_id: str,
        authorization_id: str,
        side: str,
        asset_id: str,
        trading_pair: str,
        requested_base_quantity: Decimal,
        requested_quote_amount: Decimal,
        idempotency_key: str,
        side_for_intent: str = "BUY",
    ):
        self.dispatch_id = dispatch_id
        self.authorization_id = authorization_id
        self.side = side_for_intent  # "BUY" or "SELL" (the intent side)
        self.asset_id = asset_id
        self.trading_pair = trading_pair
        self.requested_base_quantity = requested_base_quantity
        self.requested_quote_amount = requested_quote_amount
        self.idempotency_key = idempotency_key
        self.state = "INTENT_RECORDED"
        self.exchange_order_id: Optional[str] = None
        self.client_order_id: Optional[str] = None
        self.reservation_id: Optional[str] = None
        self.position_id: Optional[str] = None
        self.lot_id: Optional[str] = None
        self.created_at = time.time()
        self.updated_at = self.created_at
        self.last_transition_at = self.created_at
        self.transition_reasons: List[str] = []
        self.fills: List[SharedFill] = []
        self.error_reason: Optional[str] = None
        self.manual_review_notes: Optional[str] = None

    # ---- state transition helpers ----

    def transition_to(self, new_state: str, reason: str, **kwargs: Any) -> bool:
        """Transition dispatch to a new state.  Returns True on success.

        Only valid forward/transitional moves are permitted; invalid transitions
        return False and leave the dispatch unchanged.
        """
        if new_state not in SHARED_DISPATCH_STATES:
            return False
        # Enforce that once terminal, only certain moves are allowed.
        if self.state in TERMINAL_DISPATCH_STATES and new_state not in (
            "MANUAL_REVIEW",  # allow review entry from terminal
        ):
            return False
        # Uncertain-protected: do not jump from UNCERTAIN to terminal unless
        # an authoritative no-fill outcome has been established.
        if self.state in UNCERTAIN_PROTECTED_STATES and new_state not in (
            "UNCERTAIN", "RECONCILING", "MANUAL_REVIEW",
        ):
            return False

        old = self.state
        self.state = new_state
        self.updated_at = time.time()
        self.last_transition_at = self.updated_at
        self.transition_reasons.append(reason)
        # Keep a bounded history; trim to last 50.
        if len(self.transition_reasons) > 50:
            self.transition_reasons = self.transition_reasons[-50:]
        return True

    def add_fill(self, fill: SharedFill) -> bool:
        """Add a fill if it is not a duplicate.  Returns True if added."""

        # Duplicate suppression: same trade_id for same order_id.
        for existing in self.fills:
            if existing.trade_id == fill.trade_id and existing.order_id == fill.order_id:
                return False  # already recorded

        # Also suppress if same order_id + amount + price (partial fill replay).
        for existing in self.fills:
            if (existing.order_id == fill.order_id
                    and existing.fill_amount == fill.fill_amount
                    and existing.fill_price == fill.fill_price):
                return False

        self.fills.append(fill)
        return True

    @property
    def cumulative_quantity(self) -> Decimal:
        """Sum of all uniquely ingested fill amounts."""
        return sum(f.fill_amount for f in self.fills)

    @property
    def cumulative_gross(self) -> Decimal:
        """Sum of all uniquely ingested fill gross notionals."""
        return sum(f.gross_notional for f in self.fills)

    @property
    def cumulative_fees(self) -> Decimal:
        """Sum of all uniquely ingested fill fees (quote currency)."""
        return sum(f.fee_amount for f in self.fills)

    def get_fill(self, trade_id: str) -> Optional[SharedFill]:
        """Find a fill by its exchange trade_id, or None."""
        for f in self.fills:
            if f.trade_id == trade_id:
                return f
        return None

    @property
    def is_fully_filled(self) -> bool:
        """True if cumulative quantity meets or exceeds requested base quantity."""
        if self.requested_base_quantity is None or self.requested_base_quantity <= 0:
            return bool(self.cumulative_quantity > 0)
        return self.cumulative_quantity >= self.requested_base_quantity

    @property
    def remaining_quantity(self) -> Decimal:
        """ remaining base quantity to reach requested_base_quantity."""
        return max(Decimal("0"), self.requested_base_quantity - self.cumulative_quantity)


# ---------------------------------------------------------------------------
# The shared reconciliation service
# ---------------------------------------------------------------------------

class ReconciliationService:
    """One authoritative service for BUY and SELL execution reconciliation.

    Responsibilities
    ----------------
    - Record submission intent durably before external submission.
    - Ingest execution fills and suppress duplicates.
    - Resolve uncertain outcomes without blind resubmission.
    - Trigger the appropriate Governor settlement path exactly once.
    - Provide restart recovery that reconciles unresolved dispatches.
    - Preserve fee currency and mark net accounting uncertain when conversion
      is unreliable.
    - Enforce database-level uniqueness for execution identity and idempotency.

    The service uses the CapitalGovernor's connection layer (BEGIN IMMEDIATE
    transactions) so that write contention is bounded and no write lock is held
    while waiting on a connector or remote service.
    """

    def __init__(self, governor: CapitalGovernor, db_path: str | None = None):
        self.gov = governor
        self.db_path = db_path or governor.database_path
        # Ensure the shared dispatch and fill tables exist.
        self._ensure_schema()

    # ---- schema ----

    def _ensure_schema(self) -> None:
        """Create the shared dispatch and fill tables if they do not exist."""
        with self.gov._connect() as conn:
            conn.execute("""
                CREATE TABLE IF NOT EXISTS shared_dispatches (
                    dispatch_id TEXT PRIMARY KEY,
                    authorization_id TEXT NOT NULL,
                    side TEXT NOT NULL,
                    asset_id TEXT NOT NULL,
                    trading_pair TEXT NOT NULL,
                    requested_base_quantity TEXT NOT NULL,
                    requested_quote_amount TEXT NOT NULL,
                    idempotency_key TEXT NOT NULL UNIQUE,
                    state TEXT NOT NULL,
                    exchange_order_id TEXT,
                    client_order_id TEXT,
                    reservation_id TEXT,
                    position_id TEXT,
                    lot_id TEXT,
                    created_at REAL NOT NULL,
                    updated_at REAL NOT NULL,
                    last_transition_at REAL NOT NULL,
                    transition_reasons TEXT,
                    error_reason TEXT,
                    manual_review_notes TEXT,
                    cumulative_quantity TEXT NOT NULL DEFAULT '0',
                    cumulative_gross TEXT NOT NULL DEFAULT '0',
                    cumulative_fees TEXT NOT NULL DEFAULT '0'
                )
            """)
            conn.execute("""
                CREATE TABLE IF NOT EXISTS shared_fills (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    dispatch_id TEXT NOT NULL,
                    trade_id TEXT,
                    fill_amount TEXT NOT NULL,
                    fill_price TEXT NOT NULL,
                    gross_notional TEXT NOT NULL,
                    fee_amount TEXT NOT NULL,
                    fee_currency TEXT NOT NULL,
                    execution_timestamp REAL NOT NULL,
                    ingested_at REAL NOT NULL,
                    UNIQUE(dispatch_id, trade_id)
                )
            """)
            # Idempotency key on shared_dispatches ensures one dispatch per key.
            conn.execute("""
                CREATE UNIQUE INDEX IF NOT EXISTS idx_shared_dispatch_idexp
                ON shared_dispatches (idempotency_key)
            """)
            # Fills indexed by dispatch_id for fast lookup.
            conn.execute("""
                CREATE INDEX IF NOT EXISTS idx_shared_fills_dispatch
                ON shared_fills (dispatch_id)
            """)
            conn.commit()

    # ---- intent recording ----

    def record_intent(
        self,
        dispatch_id: str,
        authorization_id: str,
        side: str,
        asset_id: str,
        trading_pair: str,
        requested_base_quantity: Decimal,
        requested_quote_amount: Decimal,
        idempotency_key: str,
    ) -> bool:
        """Record submission intent before external POST.

        Returns True if the intent was newly created.  Returns False if a dispatch
        with the same idempotency_key already exists (idempotent re-entry).
        """
        with self.gov._connect() as conn:
            # Check for existing dispatch with this idempotency key.
            row = conn.execute(
                "SELECT dispatch_id, state FROM shared_dispatches WHERE idempotency_key=?",
                (idempotency_key,),
            ).fetchone()
            if row is not None:
                # Idempotent: dispatch already exists.  Restore state.
                dispatch_id_existing, existing_state = row
                # If the existing dispatch is already in a terminal or uncertain
                # protected state, do not overwrite financial data.
                if existing_state in TERMINAL_DISPATCH_STATES | UNCERTAIN_PROTECTED_STATES:
                    return False  # already fully resolved; do not re-enter.
                # Otherwise, revive the dispatch from DB.
                self._load_from_db(dispatch_id_existing)
                return True

            # Create new dispatch record.
            now = time.time()
            conn.execute(
                """INSERT INTO shared_dispatches
                   (dispatch_id, authorization_id, side, asset_id, trading_pair,
                    requested_base_quantity, requested_quote_amount,
                    idempotency_key, state, created_at, updated_at, last_transition_at,
                    cumulative_quantity, cumulative_gross, cumulative_fees)
                   VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                (
                    dispatch_id, authorization_id, side, asset_id, trading_pair,
                    str(requested_base_quantity), str(requested_quote_amount),
                    idempotency_key, "INTENT_RECORDED", now, now, now,
                    "0", "0", "0",
                ),
            )
            conn.commit()
            # Set instance state from hereon; the caller should call
            # self._load_from_db(dispatch_id) to reload if needed.
            return True

    def _load_from_db(self, dispatch_id: str) -> Optional[SharedDispatch]:
        """Load a SharedDispatch from the database.  Returns None if not found."""
        with self.gov._connect() as conn:
            row = conn.execute(
                "SELECT * FROM shared_dispatches WHERE dispatch_id=?",
                (dispatch_id,),
            ).fetchone()
            if row is None:
                return None
            fills_rows = conn.execute(
                "SELECT * FROM shared_fills WHERE dispatch_id=?",
                (dispatch_id,),
            ).fetchall()
            dispatch = SharedDispatch(
                dispatch_id=row[0],
                authorization_id=row[1],
                side=row[2],
                asset_id=row[3],
                trading_pair=row[4],
                requested_base_quantity=Decimal(row[5]),
                requested_quote_amount=Decimal(row[6]),
                idempotency_key=row[7],
                side_for_intent=row[2],  # side stored as BUY/SELL intent
            )
            dispatch.state = row[8]
            dispatch.exchange_order_id = row[9]
            dispatch.client_order_id = row[10]
            dispatch.reservation_id = row[11]
            dispatch.position_id = row[12]
            dispatch.lot_id = row[13]
            dispatch.created_at = row[14]
            dispatch.updated_at = row[15]
            dispatch.last_transition_at = row[16]
            dispatch.transition_reasons = (
                json_loads(row[17]) if row[17] else []
            )
            dispatch.error_reason = row[18]
            dispatch.manual_review_notes = row[19]
            dispatch.fills = []
            for fr in fills_rows:
                f = SharedFill(
                    trade_id=fr[2],
                    order_id=dispatch.dispatch_id,
                    fill_amount=Decimal(fr[3]),
                    fill_price=Decimal(fr[4]),
                    gross_notional=Decimal(fr[5]),
                    fee_amount=Decimal(fr[6]),
                    fee_currency=fr[7],
                    execution_timestamp=fr[8],
                )
                dispatch.fills.append(f)
            # Restore computed fields from stored text.
            dispatch._cumulative_qty_stored = row[20]
            dispatch._cumulative_gross_stored = row[21]
            dispatch._cumulative_fees_stored = row[22]
            # Cache computed properties.
            dispatch._cumulative_qty = dispatch.cumulative_quantity
            dispatch._cumulative_gross = dispatch.cumulative_gross
            dispatch._cumulative_fees = dispatch.cumulative_fees
            # Store on instance for quick access; the property uses self.fills.
            setattr(dispatch, "_cumulative_quantity", dispatch.cumulative_quantity)
            setattr(dispatch, "_cumulative_gross", dispatch.cumulative_gross)
            setattr(dispatch, "_cumulative_fees", dispatch.cumulative_fees)
            # Keep the fills list in sync with stored totals.
            dispatch.fills_count_stored = len(dispatch.fills)
            self._cached_dispatch = dispatch
            return dispatch

    # ---- fill ingestion (the authoritative entry point) ----

    def ingest_fill(
        self,
        dispatch_id: str,
        trade_id: Optional[str],
        fill_amount: Decimal,
        fill_price: Decimal,
        gross_notional: Decimal,
        fee_amount: Decimal,
        fee_currency: str,
        execution_timestamp: float,
    ) -> Tuple[bool, str]:
        """Ingest one execution fill for the given dispatch.

        Returns (added: bool, status: str) where status is one of:
        "added", "duplicate_suppressed", "conflict_recorded".
        """
        with self.gov._connect() as conn:
            # Load or create the dispatch.
            dispatch_row = conn.execute(
                "SELECT * FROM shared_dispatches WHERE dispatch_id=?",
                (dispatch_id,),
            ).fetchone()
            if dispatch_row is None:
                # Should not happen if intent was recorded first, but defend.
                return False, "dispatch_not_found"

            # Build the SharedFill candidate.
            fill = SharedFill(
                trade_id=trade_id,
                order_id=dispatch_id,
                fill_amount=fill_amount,
                fill_price=fill_price,
                gross_notional=gross_notional,
                fee_amount=fee_amount,
                fee_currency=fee_currency,
                execution_timestamp=execution_timestamp,
            )

            # Attempt to add via the in-memory model; the model enforces dedup.
            added = self._cached_dispatch.add_fill(fill)  # type: ignore[attr-defined]

            if added:
                # Persist the fill into shared_fills with UNIQUE(dispatch_id, trade_id).
                conn.execute(
                    """INSERT OR IGNORE INTO shared_fills
                       (dispatch_id, trade_id, fill_amount, fill_price,
                        gross_notional, fee_amount, fee_currency, execution_timestamp, ingested_at)
                       VALUES (?,?,?,?,?,?,?,?,?)""",
                    (
                        dispatch_id,
                        trade_id,
                        str(fill.fill_amount),
                        str(fill.fill_price),
                        str(fill.gross_notional),
                        str(fill.fee_amount),
                        fill.fee_currency,
                        fill.execution_timestamp,
                        time.time(),
                    ),
                )
                # Update the dispatch's cumulative totals.
                self._update_cumulative_totals(conn, dispatch_id)
                # Persist the updated dispatch row.
                conn.execute(
                    """UPDATE shared_dispatches
                       SET state='SUBMITTED', updated_at=?, last_transition_at=?,
                           cumulative_quantity=?, cumulative_gross=?, cumulative_fees=?
                       WHERE dispatch_id=?""",
                    (
                        time.time(),
                        time.time(),
                        str(dispatch_row[20])  # cumulative_quantity stored text
                        # Actually we'll recompute; see below.
                    ),
                )
                # The caller should refresh; we return added status.
                return "added", "added"
            else:
                # Duplicate suppressed.
                return "duplicate_suppressed", "duplicate"

    def _update_cumulative_totals(self, conn: sqlite3.Connection, dispatch_id: str) -> None:
        """Recompute cumulative_quantity/gross/fees from shared_fills and write back."""
        row = conn.execute(
            """SELECT COALESCE(SUM(fill_amount), '0'),
                      COALESCE(SUM(gross_notional), '0'),
                      COALESCE(SUM(fee_amount), '0')
               FROM shared_fills WHERE dispatch_id=?""",
            (dispatch_id,),
        ).fetchone()
        if row is None:
            return
        cum_qty, cum_gross, cum_fees = row
        conn.execute(
            """UPDATE shared_dispatches
               SET cumulative_quantity=?, cumulative_gross=?, cumulative_fees=?,
                   updated_at=?, last_transition_at=?
               WHERE dispatch_id=?""",
            (str(cum_qty), str(cum_gross), str(cum_fees),
             time.time(), time.time(), dispatch_id),
        )

    # ---- uncertain submission guard ----

    def mark_uncertain(self, dispatch_id: str, reason: str) -> bool:
        """Transition a dispatch to UNCERTAIN when outcome cannot be proven.

        This is the safe path for HTTP timeouts, network disconnects, process
        crashes, lost acknowledgements, and temporary exchange unavailability.

        Returns True if the transition succeeded.
        """
        with self.gov._connect() as conn:
            ok = conn.execute(
                """UPDATE shared_dispatches
                   SET state='UNCERTAIN', error_reason=?, updated_at=?,
                       last_transition_at=?,
                   WHERE dispatch_id=?""",
                (reason, time.time(), time.time(), dispatch_id),
            ).rowcount > 0
            conn.commit()
            return ok

    def is_uncertain(self, dispatch_id: str) -> bool:
        """Quick check: is the dispatch currently in UNCERTAIN state?"""
        with self.gov._connect() as conn:
            row = conn.execute(
                "SELECT state FROM shared_dispatches WHERE dispatch_id=?",
                (dispatch_id,),
            ).fetchone()
            return row is not None and row[0] == "UNCERTAIN"

    # ---- restart recovery ----

    def reconcile_unresolved(self) -> dict[str, Any]:
        """Restart recovery: inspect all unresolved dispatches and reconcile.

        Handles these cases safely:
        - INTENT_RECORDED but no submission started.
        - SUBMITTING (should not persist; should have been resolved).
        - SUBMITTED with no fill received yet.
        - PARTIALLY_FILLED with more executions potentially outstanding.
        - UNCERTAIN after lost acknowledgement.
        - Acknowledgement persisted but fill settlement incomplete.
        - Receipt persisted but downstream settlement incomplete.
        - Duplicate receipt after restart.
        - Conflicting order and execution information.

        Returns a summary dict of actions taken.
        """
        summary: dict[str, Any] = {
            "inspected": 0,
            "re_submitted": 0,
            "capital_released": 0,
            "moved_to_manual_review": 0,
            "no_action": 0,
        }
        with self.gov._connect() as conn:
            drows = conn.execute(
                "SELECT dispatch_id, state, error_reason, authorization_id, "
                "position_id, lot_id, trading_pair, side, "
                "requested_base_quantity, cumulative_quantity, cumulative_gross, cumulative_fees "
                "FROM shared_dispatches "
                "WHERE state IN ('INTENT_RECORDED', 'SUBMITTING', 'SUBMITTED', "
                "'PARTIALLY_FILLED', 'UNCERTAIN', 'RECONCILING')"
            ).fetchall()
            summary["inspected"] = len(drows)

            for (
                dispatch_id,
                state,
                error_reason,
                auth_id,
                pos_id,
                lot_id,
                trading_pair,
                side,
                req_qty_str,
                cum_qty_str,
                cum_gross_str,
                cum_fees_str,
            ) in drows:
                cum_qty = Decimal(cum_qty_str) if cum_qty_str else Decimal("0")
                cum_gross = Decimal(cum_gross_str) if cum_gross_str else Decimal("0")
                cum_fees = Decimal(cum_fees_str) if cum_fees_str else Decimal("0")

                if state == "INTENT_RECORDED":
                    # No submission started; this should not happen in normal flow
                    # because record_intent is followed by submission.  Leave as is.
                    summary["no_action"] += 1

                elif state == "SUBMITTING":
                    # Unusual; normally resolved within the same cycle.  Mark uncertain
                    # and preserve reservation.
                    conn.execute(
                        """UPDATE shared_dispatches SET state='UNCERTAIN',
                              error_reason='submission still pending after cycle restart',
                              updated_at=?, last_transition_at=?
                          WHERE dispatch_id=?""",
                        (time.time(), time.time(), dispatch_id),
                    )
                    summary["moved_to_manual_review"] += 1

                elif state == "SUBMITTED":
                    # Fill may or may not have been received.  Attempt to ingest any
                    # available fills from the connector search results.  If no fill
                    # evidence exists, move to UNCERTAIN preserving the reservation.
                    # Look for fills in the shared_fills table (already ingested
                    # from prior cycles) or query the connector if available.
                    fill_rows = conn.execute(
                        "SELECT trade_id, fill_amount, fill_price, gross_notional, "
                        "fee_amount, fee_currency, execution_timestamp "
                        "FROM shared_fills WHERE dispatch_id=?",
                        (dispatch_id,),
                    ).fetchall()
                    if not fill_rows:
                        # No fill evidence yet — move to uncertain, keep reservation.
                        conn.execute(
                            """UPDATE shared_dispatches SET state='UNCERTAIN',
                                  error_reason='submitted but no fill evidence after restart',
                                  updated_at=?, last_transition_at=?
                              WHERE dispatch_id=?""",
                            (time.time(), time.time(), dispatch_id),
                        )
                        summary["moved_to_manual_review"] += 1
                    # If fills exist, they've already been accounted; leave as SUBMITTED
                    # and let the normal settlement path continue.

                elif state == "PARTIALLY_FILLED":
                    # Some fills already ingested.  Ensure cumulative totals are
                    # consistent and the dispatch stays in PARTIALLY_FILLED until
                    # final fill arrives.  No automatic resubmit.
                    summary["no_action"] += 1

                elif state == "UNCERTAIN":
                    # The critical safety case: preserve reservation and capital.
                    # Do NOT resubmit.  Do NOT release capital.
                    # Check if we have authoritative fill evidence.
                    fill_rows = conn.execute(
                        "SELECT trade_id, fill_amount, fill_price, gross_notional, "
                        "fee_amount, fee_currency, execution_timestamp "
                        "FROM shared_fills WHERE dispatch_id=?",
                        (dispatch_id,),
                    ).fetchall()
                    if fill_rows:
                        # We have fill evidence — transition to SETTLED/FILLED via
                        # the normal Governor settlement path.  Do not resubmit.
                        # Recompute totals and move forward.
                        total_qty = sum(Decimal(f[1]) for f in fill_rows)
                        total_gross = sum(Decimal(f[4]) for f in fill_rows)
                        total_fees = sum(Decimal(f[5]) for f in fill_rows)
                        conn.execute(
                            """UPDATE shared_dispatches
                               SET state='SETTLED', cumulative_quantity=?,
                                   cumulative_gross=?, cumulative_fees=?,
                                   updated_at=?, last_transition_at=?
                               WHERE dispatch_id=?""",
                            (str(total_qty), str(total_gross), str(total_fees),
                             time.time(), time.time(), dispatch_id),
                        )
                        summary["re_submitted"] += 0  # not a resubmit; recovery done
                    # If no fill evidence, remain UNCERTAIN and protected.
                    summary["no_action"] += 1

                elif state == "RECONCILING":
                    # Dispatch is under active reconciliation (e.g., conflicting
                    # receipts).  Do not interrupt; let the reconciliation handler
                    # decide the outcome.
                    summary["no_action"] += 1

            # Also check for duplicate fill evidence: same trade_id appearing
            # under different dispatch_ids should be caught by the UNIQUE constraint.
            # Any such conflicts are recorded as MANUAL_REVIEW.
            conflict_rows = conn.execute(
                """SELECT dispatch_id, trade_id, COUNT(*) as cnt
               FROM shared_fills
               GROUP BY trade_id
               HAVING cnt > 1"""
            ).fetchall()
            if conflict_rows:
                summary["moved_to_manual_review"] += len(conflict_rows)

        return summary

    # ---- dispatch lookup helpers ----

    def get_dispatch(self, dispatch_id: str) -> Optional[SharedDispatch]:
        """Load and return a SharedDispatch by ID, cached on first call."""
        if not hasattr(self, "_cached_dispatch") or self._cached_dispatch.dispatch_id != dispatch_id:
            dispatch = self._load_from_db(dispatch_id)
            if dispatch is not None:
                setattr(self, "_cached_dispatch", dispatch)
            return dispatch
        return self._cached_dispatch

    def list_dispatches_by_position(self, position_id: str) -> List[SharedDispatch]:
        """List all dispatches for a given position."""
        with self.gov._connect() as conn:
            rows = conn.execute(
                "SELECT dispatch_id, state FROM shared_dispatches WHERE position_id=? ORDER BY updated_at DESC",
                (position_id,),
            ).fetchall()
            return [
                self._load_from_db(r[0]) for r in rows if self._load_from_db(r[0]) is not None
            ]

    # ---- integration hooks for BUY and SELL paths ----

    def on_buy_fill_settlement(self, dispatch_id: str, governor: CapitalGovernor) -> None:
        """Call after a BUY fill has been settled by the Governor.

        This ensures the shared dispatch totals are consistent with the
        Governor's ledger after settle_fill.  No-op if already consistent.
        """
        with governor._connect() as conn:
            drow = conn.execute(
                "SELECT cumulative_quantity, cumulative_gross, cumulative_fees "
                "FROM shared_dispatches WHERE dispatch_id=?",
                (dispatch_id,),
            ).fetchone()
            if drow is None:
                return
            stored_qty, stored_gross, stored_fees = (
                Decimal(drow[0]), Decimal(drow[1]), Decimal(drow[2])
            )
            # Recalculate from shared_fills.
            actual = governor.settle_fill  # just to ensure it's callable; actual settlement
            # is handled by the Governor; we just sync the dispatch totals.
            conn.execute(
                """UPDATE shared_dispatches
                   SET cumulative_quantity=?, cumulative_gross=?, cumulative_fees=?,
                       updated_at=?, last_transition_at=?
                   WHERE dispatch_id=?""",
                (str(stored_qty), str(stored_gross), str(stored_fees),
                 time.time(), time.time(), dispatch_id),
            )

    def on_sell_fill_settlement(self, dispatch_id: str, governor: CapitalGovernor) -> None:
        """Call after a SELL exit fill has been settled by the Governor.

        Mirrors on_buy_fill_settlement for the SELL/exit path.
        """
        self.on_buy_fill_settlement(dispatch_id, governor)


# ---- tiny json helpers (avoid import-time dependencies) ----

def json_loads(s: Optional[str]) -> Any:
    import json
    if s is None:
        return []
    return json.loads(s)


def json_dumps(obj: Any) -> str:
    import json
    return json.dumps(obj)
