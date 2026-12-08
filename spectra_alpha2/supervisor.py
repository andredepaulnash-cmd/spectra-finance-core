"""Deterministic portfolio lifecycle: monitoring, exits, discovery and paper execution."""
from __future__ import annotations

import time

import asyncio
import json
import os
import uuid
from dataclasses import dataclass, field
from decimal import Decimal

from .condor import CondorAnalyzer
from .execution import ExecutionRejected, ExecutionUncertain, HummingbotPaperExecutionClient
from .governor import CapitalDenied, CapitalGovernor
from .market_data import ResearchScanner
from .order_builder import build_buy_market_order, build_take_profit_limit_order, build_take_profit_market_order
from .order_recovery import REPLACEMENT_AFTER_SECONDS, replacement_decision
from .policy import (
    INITIAL_TARGET_POSITIONS,
    MAX_NEW_POSITIONS_PER_CYCLE,
    MAX_OPEN_POSITIONS,
    VCAP_OUTER_BOUNDARY,
)
from .safety import PaperSafetySettings
from .strategy import calculate_drawdown, net_return_pct_after_fees
from .historical_quarantine import HistoricalReconciliationQuarantine
from .dispatch_gate import load_dispatch_authorization, DispatchHeld


@dataclass(frozen=True, slots=True)
class CycleReport:
    discovered_markets: int
    eligible_markets: int
    existing_positions: int
    available_slots: int
    admitted_positions: int
    pending_orders: int
    skipped_existing_assets: int
    skipped_capital_or_rule_limits: int
    active_positions_after_cycle: int
    reconciled_orders: int
    recovery_actions: int = 0
    manual_review_flags: int = 0
    exit_orders: int = 0
    realized_exit_fills: int = 0
    admissions_paused: bool = False
    admission_pause_reason: str = ""
    stages: dict = field(default_factory=dict)
    degraded_reasons: list = field(default_factory=list)
    market_data_freshness: str = "unavailable"
    exit_replacements: int = 0
    confirmed_holdings: int = 0
    vacant_slots: int = 0
    replacement_eligible_slots: int = 0
    vacancy_timer_slots: int = 0
    replacement_blocked_reasons: list = field(default_factory=list)
    slot_states: dict = field(default_factory=dict)
    cycle_id: str = ""
    started_at: float = 0.0
    completed_at: float = 0.0
    candidate_counts: dict = field(default_factory=dict)
    rejection_reasons: list = field(default_factory=list)
    capital_governor_decisions: list = field(default_factory=list)


class PortfolioSupervisor:
    """Coordinates held-position exits and gainer admissions; Condor never executes."""

    def __init__(
        self,
        governor: CapitalGovernor,
        scanner: ResearchScanner,
        condor: CondorAnalyzer,
        execution: HummingbotPaperExecutionClient,
        *,
        target_positions: int = INITIAL_TARGET_POSITIONS,
        max_new_positions_per_cycle: int = MAX_NEW_POSITIONS_PER_CYCLE,
        max_slippage_fraction: Decimal = Decimal("0.001"),
        order_timeout_seconds: float = 60,
        pause_new_admissions: bool = False,
        admission_pause_reason: str = "",
        reconcile_timeout_seconds: float = 5,
        reservation_timeout_seconds: int = 120,
        recovery_engine=None,
        vacancy_recycle_seconds: int = 30,
        recovery_dispatch_enabled: bool = True,
    ):
        if isinstance(target_positions, bool) or not isinstance(target_positions, int) or not 1 <= target_positions <= MAX_OPEN_POSITIONS:
            raise ValueError(f"target_positions must be between 1 and {MAX_OPEN_POSITIONS}")
        if isinstance(max_new_positions_per_cycle, bool) or not isinstance(max_new_positions_per_cycle, int) or not 1 <= max_new_positions_per_cycle <= MAX_NEW_POSITIONS_PER_CYCLE:
            raise ValueError(f"max_new_positions_per_cycle must be between 1 and {MAX_NEW_POSITIONS_PER_CYCLE}")
        if not isinstance(max_slippage_fraction, Decimal) or not max_slippage_fraction.is_finite() or not Decimal("0") <= max_slippage_fraction <= Decimal("0.02"):
            raise ValueError("max_slippage_fraction must be between 0% and 2%")
        self.safety = governor.safety
        self.safety.assert_paper_mode()
        self.governor = governor
        self.scanner = scanner
        self.condor = condor
        self.execution = execution
        self.target_positions = target_positions
        self.max_new_positions_per_cycle = max_new_positions_per_cycle
        self.max_slippage_fraction = max_slippage_fraction
        self.order_timeout_seconds = order_timeout_seconds
        # Containment is independent of the execution lifecycle: reconciliation,
        # confirmed-fill settlement, monitoring, and governed exits all continue.
        self.pause_new_admissions = bool(pause_new_admissions)
        self.admission_pause_reason = str(admission_pause_reason or "")[:200] or (
            "new-admission containment active" if self.pause_new_admissions else "new admissions enabled")
        if not 1 <= reconcile_timeout_seconds <= 30:
            raise ValueError("reconcile_timeout_seconds must be between 1 and 30")
        self.reconcile_timeout_seconds = float(reconcile_timeout_seconds)
        self.reservation_timeout_seconds = int(reservation_timeout_seconds)
        self.recovery_engine = recovery_engine
        self.recovery_dispatch_enabled = bool(recovery_dispatch_enabled)
        # Serialize autonomous and operator-triggered cycles. Without this gate,
        # concurrent scans can both observe the same free slot and over-admit.
        self._cycle_lock = asyncio.Lock()
        # Durable per-slot vacancy timer (Architect 2026-12-02).
        self.vacancy_recycle_seconds = max(0, int(vacancy_recycle_seconds))
        self._vacancy_state_path = os.path.join(
            os.path.dirname(str(getattr(governor, "db_path", "/tmp/spectra_alpha2.sqlite3"))),
            "spectra_alpha2_vacancy_state.json",
        )

    def admission_status(self) -> dict:
        """Read-only containment state for status/diagnostics."""
        return {
            "paused": self.pause_new_admissions,
            "reason": self.admission_pause_reason,
            "reconciliation_continues": True,
            "exit_processing_continues": True,
            "connector_monitoring_continues": True,
        }

    def _load_vacancy_state(self) -> dict:
        try:
            with open(self._vacancy_state_path, "r", encoding="utf-8") as fh:
                data = json.load(fh)
            if isinstance(data, dict):
                return data
        except Exception:
            pass
        return {"slots": {}, "updated_at": None}

    def _save_vacancy_state(self, data: dict) -> None:
        tmp = self._vacancy_state_path + ".tmp"
        with open(tmp, "w", encoding="utf-8") as fh:
            json.dump(data, fh)
        os.replace(tmp, self._vacancy_state_path)

    def _vacancy_report(self) -> dict:
        """Durable per-slot 30s vacancy timer with idempotency keys (Architect 2026-12-02)."""
        now = time.time()
        try:
            state = self.governor.vacancy_state(self.target_positions)
        except Exception as exc:
            return {
                "confirmed_holdings": 0, "vacant_slots": 0,
                "replacement_eligible_slots": 0, "vacancy_timer_slots": 0,
                "replacement_blocked_reasons": [f"vacancy_state_unavailable:{type(exc).__name__}"],
                "slot_states": {},
            }
        target = max(0, int(state.get("target_positions", self.target_positions)))
        occupied = max(0, min(target, int(state.get("occupied_slots", 0))))
        vacant = max(0, target - occupied)
        try:
            persisted = self._load_vacancy_state()
        except Exception:
            persisted = {"slots": {}, "updated_at": None}
        slots = persisted.get("slots") if isinstance(persisted.get("slots"), dict) else {}
        new_slots: dict[str, dict] = {}
        eligible = 0
        timer_slots = 0
        reasons: list[str] = []
        for i in range(target):
            slot_id = f"slot-{i+1:02d}"
            is_occupied = i < occupied
            prev = slots.get(slot_id) if isinstance(slots.get(slot_id), dict) else {}
            if is_occupied:
                new_slots[slot_id] = {
                    "slot_id": slot_id,
                    "occupied": True,
                    "vacant_since": None,
                    "replacement_idempotency_key": None,
                    "status": "OCCUPIED",
                }
                continue
            vacant_since = prev.get("vacant_since")
            try:
                vacant_since = float(vacant_since) if vacant_since is not None else None
            except Exception:
                vacant_since = None
            if vacant_since is None:
                if occupied == 0:
                    vacant_since = now - self.vacancy_recycle_seconds
                else:
                    vacant_since = now
            elapsed = now - vacant_since
            slot_eligible = elapsed >= self.vacancy_recycle_seconds
            replacement_key = prev.get("replacement_idempotency_key")
            if not replacement_key:
                replacement_key = f"slot-replace-{slot_id}-{int(vacant_since)}"
            if slot_eligible:
                eligible += 1
                status = "REPLACEMENT_ELIGIBLE"
            else:
                timer_slots += 1
                status = "VACANT_TIMER_RUNNING"
            new_slots[slot_id] = {
                "slot_id": slot_id,
                "occupied": False,
                "vacant_since": vacant_since,
                "eligible": slot_eligible,
                "seconds_until_eligible": 0 if slot_eligible else max(0, int(self.vacancy_recycle_seconds - elapsed)),
                "replacement_idempotency_key": replacement_key,
                "status": status,
            }
        try:
            self._save_vacancy_state({"slots": new_slots, "updated_at": now, "target_positions": target})
        except Exception as exc:
            reasons.append(f"vacancy_state_persist_failed:{type(exc).__name__}")
        # Durable DB vacancy slots (Loop 08/09 foundation).
        try:
            db_slots = self.governor.sync_vacancy_slots(target_positions=target, vacancy_seconds=self.vacancy_recycle_seconds)
            # Prefer DB slot states when available for durability.
            if isinstance(db_slots.get("slots"), list) and db_slots["slots"]:
                new_slots = {s["slot_id"]: s for s in db_slots["slots"] if isinstance(s, dict) and s.get("slot_id")}
                eligible = int(db_slots.get("replacement_eligible_slots", eligible))
                timer_slots = sum(1 for s in db_slots["slots"] if s.get("status") == "VACANT")
                vacant = int(db_slots.get("vacant_slots", vacant))
        except Exception as exc:
            reasons.append(f"vacancy_db_sync_failed:{type(exc).__name__}")
        if timer_slots > 0 and "vacancy_timer_running" not in reasons:
            reasons.append("vacancy_timer_running")
        if eligible > 0 and "replacement_eligible_via_normal_admission" not in reasons:
            reasons.append("replacement_eligible_via_normal_admission")
        return {
            "confirmed_holdings": int(state.get("confirmed_holdings", 0)),
            "vacant_slots": vacant,
            "replacement_eligible_slots": eligible,
            "vacancy_timer_slots": timer_slots,
            "replacement_blocked_reasons": reasons,
            "slot_states": new_slots,
        }

    async def _process_recovery(self, positions: list[dict]) -> int:
        """Apply the confirmed outer-boundary safety review; do not invent VCAP policy."""
        manual_review_flags = 0
        inspect_pair = getattr(self.scanner, "inspect_pair", None)
        if inspect_pair is None:
            return manual_review_flags

        self.last_recovery_failures = 0
        self.last_recovery_exceptions_skipped = []
        protected_assets = {record.asset for record in HistoricalReconciliationQuarantine().records}
        for position in positions:
            if position["status"] != "OPEN" or position.get("manual_review_required"):
                continue
            if position["asset_id"] in protected_assets:
                # Known quarantined reconciliation exceptions are not ordinary
                # risk-monitor targets; skipping them must not block new
                # admissions for healthy assets nor normalize their status.
                self.last_recovery_exceptions_skipped.append(position["asset_id"])
                continue
            try:
                candidate = await inspect_pair(position["asset_id"])
            except Exception:
                # One asset's market-data failure must not stop monitoring others.
                self.last_recovery_failures += 1
                continue
            if candidate is None:
                self.last_recovery_failures += 1
                continue
            drawdown = calculate_drawdown(position["reference_price"], candidate.last_price)
            if drawdown <= VCAP_OUTER_BOUNDARY:
                self.governor.flag_manual_review(
                    position["position_id"],
                    drawdown=drawdown,
                    reason="VCAP_OUTER_BOUNDARY_REACHED",
                )
                manual_review_flags += 1
        return manual_review_flags

    async def _process_exits(self, positions: list[dict]) -> tuple[int, int, int, int, set[str]]:
        """Apply fixed +1.74% net take-profit to TOP_GAINER lots only."""
        inspect_pair = getattr(self.scanner, "inspect_pair", None)
        if inspect_pair is None:
            return 0, 0, 0, 0, set()
        exit_orders = pending_orders = skipped = 0
        realized_fills = 0
        blocked_assets: set[str] = set()
        snapshots: dict[str, object] = {}

        for position in positions:
            if position["status"] != "OPEN" or position.get("manual_review_required"):
                continue
            state = self.governor.get_position_state(position["position_id"])
            if state is None or state["manual_review_required"]:
                continue
            # Adaptive DTTP/DTSL is reserved exclusively for reversal-path entries.
            # That engine is not enabled until its approved ratchet policy is wired.
            if state["strategy_origin"] != "TOP_GAINER":
                continue
            asset_id = position["asset_id"]
            if asset_id not in snapshots:
                snapshots[asset_id] = await inspect_pair(asset_id)
            candidate = snapshots[asset_id]
            if candidate is None:
                continue

            for lot in state["active_lots"]:
                remaining = lot["remaining_quantity"]
                available = remaining - lot["reserved_exit_quantity"]
                if available <= 0 or remaining <= 0:
                    continue
                allocated_basis = lot["remaining_cost_basis_quote"] * available / remaining
                try:
                    # Immediate independent lot exit: net return after applicable fees.
                    # net_return_pct = (estimated_net_exit_value - remaining_cost_basis) / remaining_cost_basis * 100
                    net_pct = net_return_pct_after_fees(
                        remaining_quantity=available,
                        remaining_cost_basis=allocated_basis,
                        market_price=candidate.best_bid,
                    )
                    if net_pct < Decimal("1.74"):
                        continue
                    draft = build_take_profit_market_order(
                        trading_pair=asset_id,
                        remaining_quantity=available,
                        fee_inclusive_cost_basis=allocated_basis,
                        base_amount_increment=candidate.base_amount_increment,
                        price_increment=candidate.price_increment,
                        strategy_origin=state["strategy_origin"],
                    )
                    # Fresh/valid price required: inspect_pair already fails closed on stale/missing ticker.
                    # Do not submit a duplicate while an active/unresolved exit covers this quantity.
                    if self.governor.recent_events(lot["lot_id"], "EXIT_SUBMISSION_FAILED", 300) > 0:
                        skipped += 1
                        continue
                    authorization = self.governor.authorize_exit(
                        lot["lot_id"],
                        quantity=draft.base_quantity,
                        limit_price=draft.limit_price,
                        idempotency_key=f"alpha2-exit-{uuid.uuid4()}",
                    )
                except (CapitalDenied, ValueError):
                    skipped += 1
                    continue
                try:
                    result = await self.execution.submit_authorized_sell(
                        self.governor,
                        authorization,
                        draft.request_body,
                        timeout_seconds=self.order_timeout_seconds,
                    )
                except ExecutionUncertain:
                    self.last_exit_uncertain = getattr(self, "last_exit_uncertain", 0) + 1
                    self.governor.recovery_event(lot["lot_id"], "EXIT_SUBMISSION_FAILED", {
                        "asset_id": asset_id, "authorization_id": authorization.authorization_id,
                        "reason": "execution_uncertain",
                    })
                    continue
                exit_orders += 1
                blocked_assets.add(asset_id)
                if result.filled_quantity > 0:
                    realized_fills += 1
                elif result.status == "PENDING":
                    pending_orders += 1
                else:
                    skipped += 1
            latest_state = self.governor.get_position_state(position["position_id"])
            if latest_state is not None and latest_state["total_quantity"] == 0:
                self.governor.close_position(
                    position["position_id"],
                    confirmed_all_exits_reconciled=True,
                )
                # Durable vacancy slot creation (Architect 2026-12-02).
                # Position is now CLOSED; refresh vacancy slots with 30-second timer.
                self.governor.sync_vacancy_slots(
                    target_positions=self.target_positions, vacancy_seconds=30,
                )
                blocked_assets.add(asset_id)
        return exit_orders, pending_orders, skipped, realized_fills, blocked_assets

    async def expire_stale_reservations(self) -> int:
        """Expire only clearly unsubmitted entry reservations.

        A reservation with no submitted order and no confirmed fill can be
        released safely. Submitted or uncertain reservations are left for
        reconciliation; they are never expired blindly.
        """
        expired = 0
        now = time.time()
        timeout = getattr(self, "reservation_timeout_seconds", 120)
        candidates = []
        try:
            candidates.extend(self.governor.list_pending_authorizations())
        except Exception:
            pass
        try:
            candidates.extend(self.governor.list_unsubmitted_reserved_buys())
        except Exception:
            pass
        seen: set[str] = set()
        for pending in candidates:
            if pending.get("kind") != "BUY":
                continue
            auth_id = str(pending.get("authorization_id") or "")
            if not auth_id or auth_id in seen:
                continue
            seen.add(auth_id)
            if pending.get("order_id"):
                continue
            if now - float(pending.get("created_at") or 0) < timeout:
                continue
            try:
                self.governor.release_unfilled_reservation(
                    auth_id, confirmed_no_fill=True)
                expired += 1
                self.governor.recovery_event(auth_id, "RESERVATION_EXPIRED", {
                    "reason": "no_order_submitted_within_timeout",
                    "timeout_seconds": timeout,
                    "action_id": pending.get("action_id"),
                    "asset_id": pending.get("asset_id"),
                })
            except Exception:
                continue
        return expired

    async def run_exit_monitor_once(self) -> dict:
        """Lightweight, frequent monitor: reconcile, recover exits, expire stale reservations, evaluate exits.
        No discovery/admission. Uses same cycle lock to avoid races."""
        from .shutdown import is_shutdown_requested
        if is_shutdown_requested():
            return {"skipped": "shutdown"}
        async with self._cycle_lock:
            self.safety.assert_paper_mode()
            reconciled = []
            try:
                reconciled = await self.execution.reconcile_pending(self.governor, timeout_seconds=self.reconcile_timeout_seconds)
            except Exception:
                pass
            try:
                await self.recover_pending_exit_orders()
            except Exception:
                pass
            try:
                await self.expire_stale_reservations()
            except Exception:
                pass
            positions = self.governor.list_positions()
            try:
                exit_orders, exit_pending, exit_skipped, realized_fills, _blocked = await self._process_exits(positions)
            except Exception:
                exit_orders = exit_pending = exit_skipped = realized_fills = 0
            return {"reconciled": len(reconciled), "exit_orders": exit_orders, "exit_pending": exit_pending, "realized_exit_fills": realized_fills}

    async def run_once(self) -> CycleReport:
        """Run one portfolio cycle; serialize all callers against the same ledger."""
        from .shutdown import is_shutdown_requested
        if is_shutdown_requested():
            raise RuntimeError("shutdown requested; portfolio cycle blocked")
        async with self._cycle_lock:
            return await self._run_once()

    async def request_governed_exit(self, lot_id: str) -> dict:
        """Explicit operator-requested exit. The Governor still authorizes it and
        the fixed +1.74% net threshold still applies; no direct order is sent."""
        state = None
        position = None
        for candidate_position in self.governor.list_positions():
            candidate_state = self.governor.get_position_state(candidate_position["position_id"])
            if not candidate_state:
                continue
            if any(item["lot_id"] == lot_id for item in candidate_state["active_lots"]):
                state, position = candidate_state, candidate_position
                break
        if state is None or position is None:
            raise ValueError("lot is not a confirmed open position")
        if state["manual_review_required"] or state["strategy_origin"] != "TOP_GAINER":
            raise ValueError("this lot is not eligible for the fixed TOP_GAINER exit")
        lot = next(item for item in state["active_lots"] if item["lot_id"] == lot_id)
        remaining = Decimal(str(lot["remaining_quantity"]))
        reserved = Decimal(str(lot["reserved_exit_quantity"]))
        available = remaining - reserved
        if available <= Decimal("0"):
            raise ValueError("the lot already has an exit in flight; no duplicate sell is allowed")
        if position.get("manual_review_required"):
            raise ValueError("manual review position; operator exit is blocked")
        market = await self.scanner.inspect_pair(position["asset_id"])
        if market is None:
            raise RuntimeError("fresh market data unavailable; no exit was submitted")
        allocated_basis = Decimal(str(lot["remaining_cost_basis_quote"])) * available / remaining
        net_pct = net_return_pct_after_fees(
            remaining_quantity=available,
            remaining_cost_basis=allocated_basis,
            market_price=market.best_bid,
        )
        if net_pct < Decimal("1.74"):
            raise ValueError(
                "lot has not reached the +1.74% net target (net_return_pct=%s); no sell was submitted"
                % (net_pct))
        draft = build_take_profit_market_order(
            trading_pair=position["asset_id"], remaining_quantity=available,
            fee_inclusive_cost_basis=allocated_basis,
            base_amount_increment=market.base_amount_increment,
            price_increment=market.price_increment,
            strategy_origin=state["strategy_origin"])
        authorization = self.governor.authorize_exit(
            lot_id, quantity=draft.base_quantity, limit_price=draft.limit_price,
            idempotency_key=f"alpha2-manual-exit-{uuid.uuid4()}")
        result = await self.execution.submit_authorized_sell(
            self.governor, authorization, draft.request_body,
            timeout_seconds=min(self.order_timeout_seconds, self.reconcile_timeout_seconds))
        return {"authorization_id": authorization.authorization_id,
                "order_id": result.order_id, "status": result.status,
                "quantity": str(draft.base_quantity), "order_type": "MARKET",
                "minimum_price": str(draft.limit_price)}

    async def recover_pending_exit_orders(self) -> int:
        """Replace verified-unfilled paper LIMIT exits with MARKET SELLs.

        Only orders with confirmed connector evidence, no unaccounted fills and
        a confirmed terminal/cancelled state are replaced. The original and
        replacement IDs are linked in the audit event stream. Nothing here
        touches unrelated OPEN holdings, asset/pool policy or DCA/VCAP.
        """
        if not all(hasattr(self.execution, name) for name in (
                "order_evidence", "cancel_order", "settle_exit_evidence")):
            return 0
        replaced = 0
        now = time.time()
        hq = getattr(self.execution, "historical_quarantine", None)
        blocked_auth = getattr(self.execution, "quarantined_authorization_ids", frozenset())
        blocked_orders = getattr(self.execution, "quarantined_order_ids", frozenset())
        for pending in self.governor.list_pending_authorizations():
            if replaced >= 10 or pending.get("kind") != "EXIT":
                continue
            order_id = str(pending.get("order_id") or "")
            auth_id = str(pending.get("authorization_id") or "")
            asset_id = str(pending.get("asset_id") or "")
            lot_id = str(pending.get("lot_id") or "")
            if not order_id or not lot_id:
                continue
            if hq is not None and hq.is_protected(
                    authorization_id=auth_id, order_id=order_id,
                    position_id=str(pending.get("position_id") or "")):
                continue
            if auth_id in blocked_auth or order_id in blocked_orders:
                continue
            # Durable failed-submission cooldown: a persisted event survives
            # restart and blocks another authorization for the same lot.
            if self.governor.recent_events(lot_id, "EXIT_SUBMISSION_FAILED", 300) > 0:
                continue
            try:
                evidence = await self.execution.order_evidence(asset_id, order_id)
            except Exception as exc:
                self.governor.recovery_event(auth_id, "EXIT_RECOVERY_BLOCKED",
                    {"reason": "connector_unavailable", "order_id": order_id,
                     "detail": type(exc).__name__})
                continue
            status = str(evidence.get("status") or "").upper()
            fills = list(evidence.get("fills") or [])
            submitted_at_check = float(pending.get("created_at") or 0)
            if (status in {"FAILED", "REJECTED", "EXPIRED"} and not fills
                    and submitted_at_check > 0 and now - submitted_at_check < 7200):
                # A fresh MARKET replacement rejected by the connector is not
                # retryable: PaperTradeExchange currently has no asset balance
                # for these ledger holdings. Keep the reservation and quarantine
                # instead of manufacturing a fill or resubmitting in a loop.
                self.governor.recovery_event(auth_id, "EXIT_RECOVERY_QUARANTINED", {
                    "order_id": order_id, "connector_status": status,
                    "reason": "connector_rejected_market_exit",
                    "detail": "paper connector has no confirmed asset balance for this holding",
                })
                continue
            settled_ids: set[str] = set()
            if fills or status == "FILLED":
                try:
                    self.execution.settle_exit_evidence(
                        self.governor, auth_id, order_id=order_id, trading_pair=asset_id,
                        fills=fills, final=status in {"FILLED", "CANCELLED", "CANCELED"})
                    settled_ids = {str(t.get("trade_id") or "") for t in fills}
                except (ExecutionUncertain, CapitalDenied, ValueError) as exc:
                    self.governor.recovery_event(auth_id, "EXIT_RECOVERY_BLOCKED",
                        {"reason": "fill_evidence_uncertain", "order_id": order_id,
                         "detail": str(exc)[:200]})
                    continue
                if status == "FILLED":
                    continue
            submitted = float(pending.get("created_at") or 0)
            if submitted <= 0 or now - submitted < REPLACEMENT_AFTER_SECONDS:
                continue
            current_fills = [t for t in fills if str(t.get("trade_id") or "") not in settled_ids]
            confirmed = sum((Decimal(str(t.get("amount") or 0)) for t in current_fills), Decimal("0"))
            authorized = Decimal(str(pending.get("quantity") or 0))
            decision = replacement_decision(
                submitted_at=submitted, now=now, connector_status=status,
                authorized_quantity=authorized, confirmed_filled_quantity=confirmed,
                has_trade_evidence=bool(current_fills))
            if not decision.eligible:
                if status not in {"OPEN", "PARTIALLY_FILLED"} or confirmed >= authorized:
                    continue
                try:
                    cancelled = await self.execution.cancel_order(
                        self.governor, auth_id, order_id=order_id,
                        trading_pair=asset_id, kind="EXIT")
                except Exception as exc:
                    self.governor.recovery_event(auth_id, "EXIT_CANCEL_FAILED",
                        {"order_id": order_id, "detail": type(exc).__name__})
                    continue
                evidence2 = await self.execution.order_evidence(asset_id, order_id)
                status = str(evidence2.get("status") or "").upper()
                late = [t for t in (evidence2.get("fills") or [])
                        if str(t.get("trade_id") or "") not in settled_ids]
                if late:
                    try:
                        self.execution.settle_exit_evidence(
                            self.governor, auth_id, order_id=order_id, trading_pair=asset_id,
                            fills=late, final=False)
                    except (ExecutionUncertain, CapitalDenied, ValueError) as exc:
                        self.governor.recovery_event(auth_id, "EXIT_RECOVERY_BLOCKED",
                            {"reason": "late_fill_uncertain", "order_id": order_id,
                             "detail": str(exc)[:200]})
                        continue
                confirmed += sum((Decimal(str(t.get("amount") or 0)) for t in late), Decimal("0"))
                decision = replacement_decision(
                    submitted_at=submitted, now=now, connector_status=status,
                    authorized_quantity=authorized, confirmed_filled_quantity=confirmed,
                    cancel_confirmed=cancelled, has_trade_evidence=bool(late or current_fills))
            if not decision.eligible or decision.replaceable_quantity <= Decimal("0"):
                self.governor.recovery_event(auth_id, "EXIT_RECOVERY_BLOCKED",
                    {"order_id": order_id, "reason": decision.reason, "connector_status": status})
                continue
            try:
                self.governor.release_exit_remainder(auth_id, confirmed_no_fill=True)
            except CapitalDenied as exc:
                self.governor.recovery_event(auth_id, "EXIT_RECOVERY_BLOCKED",
                    {"order_id": order_id, "reason": "release_denied", "detail": str(exc)[:200]})
                continue
            state = self.governor.get_position_state(str(pending.get("position_id") or ""))
            lot = next((item for item in (state or {}).get("active_lots", [])
                        if item["lot_id"] == lot_id), None)
            if lot is None:
                continue
            remaining = Decimal(str(lot["remaining_quantity"]))
            reserved = Decimal(str(lot["reserved_exit_quantity"]))
            available = remaining - reserved
            if available <= Decimal("0") or available != decision.replaceable_quantity:
                self.governor.recovery_event(auth_id, "EXIT_RECOVERY_BLOCKED",
                    {"order_id": order_id, "reason": "lot_quantity_mismatch",
                     "available": str(available), "expected": str(decision.replaceable_quantity)})
                continue
            try:
                candidate = await self.scanner.inspect_pair(asset_id)
            except Exception:
                candidate = None
            if candidate is None:
                continue
            try:
                allocated_basis = Decimal(str(lot["remaining_cost_basis_quote"])) * available / remaining
                draft = build_take_profit_market_order(
                    trading_pair=asset_id, remaining_quantity=available,
                    fee_inclusive_cost_basis=allocated_basis,
                    base_amount_increment=candidate.base_amount_increment,
                    price_increment=candidate.price_increment,
                    strategy_origin=str(state["strategy_origin"]),
                )
                authorization = self.governor.authorize_exit(
                    lot_id, quantity=draft.base_quantity, limit_price=draft.limit_price,
                    idempotency_key=f"alpha2-exit-recovery-{uuid.uuid4()}",
                )
            except (CapitalDenied, ValueError) as exc:
                self.governor.recovery_event(auth_id, "EXIT_RECOVERY_BLOCKED",
                    {"order_id": order_id, "reason": "authorization_denied", "detail": str(exc)[:200]})
                continue
            self.governor.recovery_event(auth_id, "EXIT_REPLACEMENT_AUTHORIZED", {
                "original_order_id": order_id,
                "replacement_authorization_id": authorization.authorization_id,
                "quantity": str(draft.base_quantity), "order_type": "MARKET",
            })
            try:
                result = await self.execution.submit_authorized_sell(
                    self.governor, authorization, draft.request_body,
                    timeout_seconds=min(self.order_timeout_seconds, self.reconcile_timeout_seconds),
                )
            except ExecutionUncertain as exc:
                self.governor.recovery_event(auth_id, "EXIT_RECOVERY_BLOCKED",
                    {"order_id": order_id, "reason": "replacement_uncertain",
                     "detail": str(exc)[:200]})
                continue
            replaced += 1
            self.governor.recovery_event(auth_id, "EXIT_ORDER_REPLACED", {
                "original_order_id": order_id, "replacement_order_id": result.order_id,
                "replacement_authorization_id": authorization.authorization_id,
                "quantity": str(draft.base_quantity), "status": result.status,
            })
        return replaced

    async def _recover_stale_orders(self) -> int:
        """Evaluate four-minute recovery eligibility from connector evidence.

        Read-only classification: it never resubmits, cancels, or settles an
        order. Automatic replacement remains an explicit Architect action while
        historical uncertain orders are unresolved.
        """
        if not hasattr(self.execution, "order_evidence"):
            return 0
        from decimal import Decimal
        now=time.time()
        evaluated=0
        for pending in self.governor.list_pending_authorizations():
            oid=str(pending.get("order_id") or "")
            if not oid:
                continue
            submitted=float(pending.get("created_at") or 0)
            if now-submitted < REPLACEMENT_AFTER_SECONDS:
                continue
            try:
                evidence=await self.execution.order_evidence(str(pending.get("asset_id") or ""),oid)
            except Exception:
                continue
            fills=evidence.get("fills") or []
            confirmed=sum((Decimal(str(t.get("amount") or 0)) for t in fills),Decimal("0"))
            decision=replacement_decision(
                submitted_at=submitted,now=now,connector_status=str(evidence.get("status") or ""),
                authorized_quantity=Decimal(str(pending.get("quantity") or pending.get("gross_notional") or 0)) or Decimal("1"),
                confirmed_filled_quantity=confirmed,
                uncertain=bool(pending.get("uncertain") or pending.get("reconciliation_exception")),
                has_trade_evidence=bool(fills))
            self.governor.recovery_event(
                str(pending.get("authorization_id") or ""),
                "RECOVERY_ELIGIBILITY" if decision.eligible else "RECOVERY_BLOCKED",
                {"order_id":oid,"asset_id":pending.get("asset_id"),"decision":decision.to_dict(),
                 "connector_state":evidence.get("status"),"trade_ids":[str(t.get("trade_id")) for t in fills][:8]})
            evaluated+=1
        return evaluated

    async def _run_once(self) -> CycleReport:
        self.safety.assert_paper_mode()
        from .shutdown import is_shutdown_requested
        if is_shutdown_requested():
            raise RuntimeError("shutdown requested; portfolio cycle blocked")
        cycle_id = str(uuid.uuid4())
        started_at = time.time()
        rejection_reasons: list[dict] = []
        capital_governor_decisions: list[dict] = []
        candidate_counts: dict = {}
        stages = {
            "reconciliation": "success", "historical_quarantine": "active",
            "exit_recovery": "success",
            "recovery_monitoring": "success", "governed_exits": "success",
            "market_data": "fresh", "discovery": "success",
            "recovery_engine": "success" if self.recovery_engine else "not_configured",
            "admission": "blocked" if self.pause_new_admissions else "pending",
        }
        degraded: list[str] = []
        await self._recover_stale_orders()
        reconciled = []
        try:
            reconciled = await self.execution.reconcile_pending(
                self.governor, timeout_seconds=self.reconcile_timeout_seconds)
        except Exception as exc:
            stages["reconciliation"] = "unavailable"
            degraded.append("reconciliation: " + type(exc).__name__)

        exit_replacements = 0
        try:
            exit_replacements = await self.recover_pending_exit_orders()
        except Exception as exc:
            stages["exit_recovery"] = "unavailable"
            degraded.append("exit_recovery: " + type(exc).__name__)

        try:
            await self.expire_stale_reservations()
        except Exception:
            pass

        positions_before = self.governor.list_positions()
        try:
            manual_review_flags = await self._process_recovery(positions_before)
            if getattr(self, "last_recovery_failures", 0):
                stages["recovery_monitoring"] = "partial"
                degraded.append("recovery_monitoring: %d asset(s) unavailable" % self.last_recovery_failures)
        except Exception as exc:
            manual_review_flags = 0
            stages["recovery_monitoring"] = "unavailable"
            degraded.append("recovery_monitoring: " + type(exc).__name__)

        positions_for_exit = self.governor.list_positions()
        try:
            self.last_exit_uncertain = 0
            exit_orders, exit_pending, exit_skipped, realized_fills, blocked_assets = await self._process_exits(positions_for_exit)
            if getattr(self, "last_exit_uncertain", 0):
                stages["governed_exits"] = "partial"
                degraded.append("governed_exits: %d uncertain execution(s)" % self.last_exit_uncertain)
        except Exception as exc:
            exit_orders = exit_pending = exit_skipped = realized_fills = 0
            blocked_assets = set()
            stages["governed_exits"] = "unavailable"
            degraded.append("governed_exits: " + type(exc).__name__)

        if self.recovery_engine is not None and getattr(self.recovery_engine, "policy", None) and self.recovery_engine.policy.enabled:
            try:
                eligible = [p for p in positions_for_exit if p["status"] == "OPEN" and not p.get("manual_review_required")]
                unavailable = 0
                awaiting_inflight = 0
                proposals: list[tuple[dict, object, object, str]] = []
                demands: list[dict] = []
                for position in eligible:
                    asset_id = position["asset_id"]
                    try:
                        candidate = await self.scanner.inspect_pair(asset_id)
                    except Exception:
                        candidate = None
                    if candidate is None:
                        unavailable += 1
                        self.governor.recovery_event(position["position_id"], "RECOVERY_ASSET_UNAVAILABLE", {"asset_id": asset_id})
                        continue
                    state = self.governor.recovery_state(position["position_id"])
                    snapshot = self.governor.snapshot()
                    decision = self.recovery_engine.propose(
                        position=position, candidate=candidate,
                        lots=state["lots"], shards=state["shards"], steps=state["steps"],
                        recovery_available=Decimal(snapshot["pools"]["RECOVERY"]["available"]),
                        initial_available=Decimal(snapshot["pools"]["INITIAL"]["available"]),
                        asset_exposure=Decimal(position.get("gross_committed") or 0))
                    if hasattr(decision, "step_id") is False:
                        decision_code = str(getattr(decision, "decision", "") or "")
                        # NONE = no threshold reached: normal no-op, not a defect/unavailable.
                        if decision_code == "NONE":
                            continue
                        # Real blocks/unavailable conditions are per-asset; record but don't masquerade as "unavailable".
                        self.governor.recovery_event(position["position_id"], "RECOVERY_BLOCKED", {
                            "asset_id": asset_id, "decision": decision_code,
                            "reason": str(getattr(decision, "reason", ""))[:300],
                        })
                        continue
                    # If step already has an in-flight reservation, it's awaiting, not dispatchable.
                    step_row = next((s for s in state.get("steps", []) if str(s.get("step_id")) == decision.step_id), None)
                    step_status = str((step_row or {}).get("status", "")).upper()
                    if step_status in {"RESERVED", "SUBMITTED", "FILLED"}:
                        awaiting_inflight += 1
                        continue
                    # Deterministic retry key: if prior reservation for this step was released, use retry key.
                    base_demand_id = f"recovery-{position['position_id']}-{decision.step_id}"
                    demand_id = base_demand_id
                    if step_status == "AVAILABLE":
                        prior_res = str((step_row or {}).get("reservation_id") or "")
                        if prior_res:
                            demand_id = f"{base_demand_id}-retry-{prior_res[:12]}"
                    demands.append({
                        "demand_id": demand_id, "position_id": position["position_id"],
                        "asset_id": asset_id, "action_id": decision.step_id,
                        "action_type": decision.stage, "gross_notional": decision.gross_notional,
                        "current_price": Decimal(str(candidate.last_price)),
                        "idempotency_key": demand_id,
                        "priority": 0 if decision.stage == "DCA" else 1,
                    })
                    proposals.append((position, candidate, decision, demand_id))
                if demands:
                    dispatch_gate = load_dispatch_authorization()
                    if dispatch_gate.held:
                        degraded.append("dispatch_gate: held (%s) - %d recovery demand(s) not dispatched" % (str(dispatch_gate.reason)[:80], len(demands)))
                    elif not self.recovery_dispatch_enabled:
                        degraded.append("recovery_engine: %d actionable stage(s) dispatch disabled" % len(demands))
                    else:
                        allocation = self.governor.allocate(demands)
                        approved = {item["demand_id"]: item for item in allocation["approved"]}
                        for position, candidate, decision, demand_id in proposals:
                            if demand_id not in approved:
                                continue
                            await self.recovery_engine.execute_authorized(
                                position=position, candidate=candidate,
                                proposal=decision, authorization=approved[demand_id]["authorization"])
                        if allocation["rejected"]:
                            for rej in allocation["rejected"]:
                                reason = str(rej.get("reason") or "")
                                if "duplicate recovery idempotency key" in reason or "already completed" in reason or "earlier recovery step is not completed" in reason:
                                    awaiting_inflight += 1
                                else:
                                    self.governor.recovery_event(str(rej.get("demand_id") or ""), "RECOVERY_BLOCKED", {"reason": reason[:300]})
                if awaiting_inflight:
                    degraded.append("recovery_engine: %d awaiting/in-flight stage(s)" % awaiting_inflight)
                if unavailable:
                    # Per-asset unavailability is reported; does not globally block unrelated admissions.
                    degraded.append("recovery_engine: %d asset(s) unavailable" % unavailable)
                elif awaiting_inflight:
                    # In-flight work is normal; do not mark engine partial solely for awaiting.
                    pass
            except Exception as exc:
                stages["recovery_engine"] = "unavailable"
                degraded.append("recovery_engine: " + type(exc).__name__)

        diagnostics = getattr(getattr(self.scanner, "client", None), "market_data_diagnostics", {}) or {}
        ticker_info = diagnostics.get("tickers") or {}
        fetched_at = ticker_info.get("fetched_at")
        import time as _time
        freshness = "unavailable"
        if fetched_at:
            age = _time.time() - float(fetched_at)
            freshness = "fresh" if age <= 60 else "stale"
            if freshness != "fresh":
                stages["market_data"] = freshness
                degraded.append("market_data: " + freshness)

        try:
            candidates = await self.scanner.scan()
            scan_info = getattr(self.scanner, "last_scan_diagnostics", {}) or {}
            scan_result = scan_info.get("result", "unknown")
            if scan_result not in {"scanned", "unknown"}:
                stages["discovery"] = "unavailable" if scan_result == "not_configured" else "partial"
                degraded.append("discovery: " + scan_result)
            elif not candidates:
                stages["discovery"] = "no_candidates"
            else:
                stages["discovery"] = "success"
        except Exception as exc:
            candidates = []
            stages["discovery"] = "unavailable"
            degraded.append("discovery: " + type(exc).__name__)

        active_after = len(self.governor.list_positions())
        critical = ("reconciliation", "recovery_monitoring", "governed_exits", "discovery")
        if self.recovery_engine is not None and getattr(self.recovery_engine, "policy", None) and self.recovery_engine.policy.enabled:
            critical += ("recovery_engine",)
        # A partially degraded monitoring domain is not a sufficient basis for
        # NEW exposure. Existing lifecycle work continues; admission does not.
        # recovery_monitoring "partial" means some existing assets were unavailable
        # for recovery evaluation; that must not globally block unrelated new admissions.
        _safe = {"success", "no_candidates"}
        admission_safe = all(
            stages[key] in (_safe | ({"partial"} if key == "recovery_monitoring" else set()))
            for key in critical
        )
        if self.pause_new_admissions or not admission_safe:
            if not self.pause_new_admissions:
                stages["admission"] = "blocked_degraded"
                degraded.append("admission: blocked by degraded critical stage")
            vac = self._vacancy_report()
            candidate_counts.update({"discovered": len(candidates), "eligible": 0, "admitted": 0})
            return CycleReport(
                discovered_markets=len(candidates),
                eligible_markets=0,
                existing_positions=len(positions_before),
                available_slots=max(0, self.target_positions - active_after),
                admitted_positions=0,
                pending_orders=exit_pending + sum(1 for result in reconciled if result.status == "PENDING"),
                skipped_existing_assets=0,
                skipped_capital_or_rule_limits=0,
                active_positions_after_cycle=active_after,
                reconciled_orders=len(reconciled),
                recovery_actions=0,
                manual_review_flags=manual_review_flags,
                exit_orders=exit_orders,
                realized_exit_fills=realized_fills,
                exit_replacements=exit_replacements,
                admissions_paused=self.pause_new_admissions,
                admission_pause_reason=self.admission_pause_reason,
                stages=stages,
                degraded_reasons=degraded,
                market_data_freshness=freshness,
                confirmed_holdings=vac["confirmed_holdings"],
                vacant_slots=vac["vacant_slots"],
                replacement_eligible_slots=vac["replacement_eligible_slots"],
                vacancy_timer_slots=vac["vacancy_timer_slots"],
                replacement_blocked_reasons=vac["replacement_blocked_reasons"],
                slot_states=vac.get("slot_states", {}),
                cycle_id=cycle_id,
                started_at=started_at,
                completed_at=time.time(),
                candidate_counts=candidate_counts,
                rejection_reasons=rejection_reasons,
                capital_governor_decisions=capital_governor_decisions,
            )

        recommendations = self.condor.recommend(candidates, limit=max(1, len(candidates)))
        candidate_by_pair = {candidate.trading_pair: candidate for candidate in candidates}
        active_positions = self.governor.list_positions()
        existing_assets = {position["asset_id"] for position in active_positions}
        slots = max(0, self.target_positions - len(active_positions))
        admission_budget = min(slots, self.max_new_positions_per_cycle)
        vac_pre = self._vacancy_report()
        if vac_pre["vacant_slots"] > 0 and vac_pre["replacement_eligible_slots"] <= 0:
            admission_budget = 0
            stages["slot_recycling"] = "timer_running"
            degraded.append("slot_recycling: 30s vacancy timer running")
        elif vac_pre["vacant_slots"] > 0:
            admission_budget = min(admission_budget, vac_pre["replacement_eligible_slots"])
            stages["slot_recycling"] = "eligible"
        else:
            stages["slot_recycling"] = "no_vacancy"
        admitted = 0
        # A submitted-but-unresolved order already owns a durable position slot.
        # Count it against this cycle's admission budget just like a confirmed fill;
        # otherwise the loop can submit another asset while the first reservation
        # is still pending, exceeding the configured target.
        admission_slots_used = 0
        pending_orders = exit_pending + sum(1 for result in reconciled if result.status == "PENDING")
        skipped_existing = 0
        skipped_limits = exit_skipped

        admission_dispatch_gate = load_dispatch_authorization()
        if admission_dispatch_gate.held:
            stages["admission"] = "dispatch_held"
            degraded.append("dispatch_gate: held (%s) - admissions not dispatched" % str(admission_dispatch_gate.reason)[:120])
            admission_budget = 0

        if hasattr(self.governor, "allocate"):
            demands=[]; selected=[]
            used_slot_keys=set()
            slot_states = vac_pre.get("slot_states") if isinstance(vac_pre, dict) else {}
            eligible_slot_keys=[(sid, info.get("replacement_idempotency_key"))
                                for sid, info in (slot_states or {}).items()
                                if isinstance(info, dict) and info.get("eligible") and info.get("replacement_idempotency_key")]
            eligible_slot_keys.sort(key=lambda x: str(x[0]))
            def _next_slot_key():
                for sid, k in eligible_slot_keys:
                    if k and k not in used_slot_keys:
                        used_slot_keys.add(k)
                        return k
                return None
            for recommendation in recommendations:
                candidate=candidate_by_pair.get(recommendation.trading_pair)
                if candidate is None:
                    continue
                if candidate.trading_pair in existing_assets or candidate.trading_pair in blocked_assets:
                    skipped_existing+=1
                    rejection_reasons.append({"asset_id": candidate.trading_pair, "stage": "admission", "reason": "existing_or_blocked"})
                    continue
                if admission_slots_used>=admission_budget:
                    break
                position_id=str(uuid.uuid4())
                slot_key=_next_slot_key()
                key=slot_key or f"alpha2-initial-{position_id}"
                skip_slot = False
                if slot_key and hasattr(self.governor, "released_unfilled_reservation_for_key"):
                    # Resolve slot idempotency key across released/no-fill reservations.
                    # Never reuse a key belonging to an active (submitted/reserved/settled+position-open) attempt.
                    candidate_key = slot_key
                    for _depth in range(6):
                        try:
                            prior = self.governor.released_unfilled_reservation_for_key(candidate_key)
                        except Exception:
                            prior = None
                        if prior is None:
                            key = candidate_key
                            break
                        if isinstance(prior, dict) and prior.get("supersedable"):
                            rid = str(prior.get("reservation_id", ""))[:12] or "released"
                            legacy = f"{slot_key}-retry-{rid}"
                            try:
                                prior_legacy = self.governor.released_unfilled_reservation_for_key(legacy)
                            except Exception:
                                prior_legacy = None
                            if prior_legacy is None:
                                candidate_key = legacy
                                key = candidate_key
                                break
                            if isinstance(prior_legacy, dict) and prior_legacy.get("supersedable"):
                                rid2 = str(prior_legacy.get("reservation_id", ""))[:12] or "released2"
                                candidate_key = f"{slot_key}-retry-{rid}-r{rid2}"
                                key = candidate_key
                                continue
                            prior = prior_legacy  # fall through to active-check below
                        # Existing real reservation for key: skip only if its position is still active.
                        if isinstance(prior, dict):
                            rid0 = str(prior.get("reservation_id", ""))
                            try:
                                active = self.governor.reservation_position_is_active(rid0)
                            except Exception:
                                active = True  # fail closed
                            if active:
                                skip_slot = True
                                break
                            # Position closed/cancelled but key burned -> generate a fresh replacement key.
                            candidate_key = f"{slot_key}-reuse-{rid0[:12]}-d{_depth}"
                            key = candidate_key
                            continue
                        skip_slot = True
                        break
                    else:
                        skip_slot = True
                if skip_slot:
                    continue
                demands.append({"demand_id":key,"position_id":position_id,
                                "asset_id":candidate.trading_pair,
                                "reference_price":candidate.last_price,
                                "idempotency_key":key,"strategy_origin":"TOP_GAINER","priority":0})
                selected.append((candidate,key))
                admission_slots_used += 1
            if demands:
                allocation=self.governor.allocate(demands)
                approved={item["demand_id"]:item for item in allocation["approved"]}
                skipped_limits+=len(allocation["rejected"])
                for item in allocation.get("approved", []):
                    capital_governor_decisions.append({"demand_id": item.get("demand_id"), "approved": True, "asset_id": (item.get("authorization").asset_id if item.get("authorization") else None)})
                for item in allocation.get("rejected", []):
                    reason = str(item.get("reason") or "rejected")
                    capital_governor_decisions.append({"demand_id": item.get("demand_id"), "approved": False, "reason": reason})
                    rejection_reasons.append({"asset_id": item.get("asset_id"), "stage": "capital_governor", "reason": reason})
                submitted=set()
                def _release_unsubmitted():
                    for key2,item in approved.items():
                        if key2 in submitted:
                            continue
                        try:
                            aid = item.get("authorization_id") or (item.get("authorization").authorization_id if item.get("authorization") else key2)
                            self.governor.release_unfilled_reservation(aid, confirmed_no_fill=True)
                        except Exception:
                            pass
                try:
                    for candidate,key in selected:
                        if key not in approved:
                            continue
                        auth=approved[key]["authorization"]
                        try:
                            draft=build_buy_market_order(
                                candidate,gross_quote_budget=auth.gross_notional,
                                max_slippage_fraction=self.max_slippage_fraction,
                                strategy_origin="TOP_GAINER")
                        except Exception as exc:
                            try:
                                self.governor.release_unfilled_reservation(auth.authorization_id,confirmed_no_fill=True)
                            except Exception:
                                pass
                            submitted.add(key)  # prevent double-release
                            skipped_limits+=1
                            rejection_reasons.append({"asset_id": candidate.trading_pair, "stage": "admission_build", "reason": type(exc).__name__})
                            continue
                        try:
                            result=await self.execution.submit_authorized_buy(
                                self.governor,auth,draft.request_body,timeout_seconds=self.order_timeout_seconds)
                        except DispatchHeld:
                            self.governor.release_unfilled_reservation(auth.authorization_id,confirmed_no_fill=True)
                            submitted.add(key)
                            skipped_limits+=1
                            continue
                        except ExecutionRejected:
                            self.governor.release_unfilled_reservation(auth.authorization_id,confirmed_no_fill=True)
                            submitted.add(key)
                            skipped_limits+=1
                            continue
                        except ExecutionUncertain:
                            submitted.add(key)
                            raise
                        except Exception as exc:
                            # Unexpected submit failure: release only if no order was bound/submitted.
                            try:
                                self.governor.release_unfilled_reservation(auth.authorization_id,confirmed_no_fill=True)
                            except Exception:
                                pass
                            submitted.add(key)
                            skipped_limits+=1
                            rejection_reasons.append({"asset_id": candidate.trading_pair, "stage": "admission_submit", "reason": type(exc).__name__})
                            continue
                        submitted.add(key)
                        if result.filled_quantity>0:
                            admitted+=1; existing_assets.add(candidate.trading_pair)
                        elif result.status=="PENDING":
                            pending_orders+=1; existing_assets.add(candidate.trading_pair)
                        else:
                            # No fill and no pending order => release reservation to avoid leak.
                            try:
                                self.governor.release_unfilled_reservation(auth.authorization_id,confirmed_no_fill=True)
                            except Exception:
                                pass
                            skipped_limits+=1
                except ExecutionUncertain:
                    # Never leave unsubmitted batch reservations behind after an
                    # uncertain execution; the uncertain one itself is retained.
                    _release_unsubmitted()
                    raise
                except Exception:
                    _release_unsubmitted()
                    raise
        else:
            for recommendation in recommendations:
                candidate = candidate_by_pair.get(recommendation.trading_pair)
                if candidate is None:
                    continue
                if candidate.trading_pair in existing_assets or candidate.trading_pair in blocked_assets:
                    skipped_existing += 1
                    continue
                if admission_slots_used >= admission_budget:
                    break
                position_id = str(uuid.uuid4())
                idempotency_key = f"alpha2-initial-{position_id}"
                authorization = None
                try:
                    authorization = self.governor.reserve_initial_position(
                        position_id=position_id,asset_id=candidate.trading_pair,
                        reference_price=candidate.last_price,idempotency_key=idempotency_key,
                        strategy_origin="TOP_GAINER")
                    draft = build_buy_market_order(
                        candidate,gross_quote_budget=authorization.gross_notional,
                        max_slippage_fraction=self.max_slippage_fraction,strategy_origin="TOP_GAINER")
                except CapitalDenied:
                    if authorization is not None:
                        try:
                            self.governor.release_unfilled_reservation(authorization.authorization_id, confirmed_no_fill=True)
                        except Exception:
                            pass
                    skipped_limits += 1
                    continue
                except Exception:
                    if authorization is not None:
                        try:
                            self.governor.release_unfilled_reservation(authorization.authorization_id, confirmed_no_fill=True)
                        except Exception:
                            pass
                    skipped_limits += 1
                    continue
                try:
                    result = await self.execution.submit_authorized_buy(
                        self.governor,authorization,draft.request_body,timeout_seconds=self.order_timeout_seconds)
                except DispatchHeld:
                    self.governor.release_unfilled_reservation(authorization.authorization_id, confirmed_no_fill=True)
                    skipped_limits += 1
                    continue
                except ExecutionRejected:
                    self.governor.release_unfilled_reservation(authorization.authorization_id, confirmed_no_fill=True)
                    skipped_limits += 1
                    continue
                except ExecutionUncertain:
                    raise
                except Exception:
                    try:
                        self.governor.release_unfilled_reservation(authorization.authorization_id, confirmed_no_fill=True)
                    except Exception:
                        pass
                    skipped_limits += 1
                    continue
                if result.filled_quantity > 0:
                    admitted += 1; admission_slots_used += 1; existing_assets.add(candidate.trading_pair)
                elif result.status == "PENDING":
                    pending_orders += 1; admission_slots_used += 1; existing_assets.add(candidate.trading_pair)
                else:
                    try:
                        self.governor.release_unfilled_reservation(authorization.authorization_id, confirmed_no_fill=True)
                    except Exception:
                        pass
                    skipped_limits += 1

        active_after = len(self.governor.list_positions())
        vac = self._vacancy_report()
        candidate_counts.update({
            "discovered": len(candidates),
            "eligible": len(recommendations),
            "admitted": admitted,
            "skipped_existing": skipped_existing,
            "skipped_limits": skipped_limits,
        })
        return CycleReport(
            discovered_markets=len(candidates),
            eligible_markets=len(recommendations),
            existing_positions=len(positions_before),
            available_slots=slots,
            admitted_positions=admitted,
            pending_orders=pending_orders,
            skipped_existing_assets=skipped_existing,
            skipped_capital_or_rule_limits=skipped_limits,
            active_positions_after_cycle=active_after,
            reconciled_orders=len(reconciled),
            recovery_actions=0,
            manual_review_flags=manual_review_flags,
            exit_orders=exit_orders,
            realized_exit_fills=realized_fills,
            exit_replacements=exit_replacements,
            stages=stages,
            degraded_reasons=degraded,
            market_data_freshness=freshness,
            confirmed_holdings=vac["confirmed_holdings"],
            vacant_slots=vac["vacant_slots"],
            replacement_eligible_slots=vac["replacement_eligible_slots"],
            vacancy_timer_slots=vac["vacancy_timer_slots"],
            replacement_blocked_reasons=vac["replacement_blocked_reasons"],
            slot_states=vac.get("slot_states", {}),
            cycle_id=cycle_id,
            started_at=started_at,
            completed_at=time.time(),
            candidate_counts=candidate_counts,
            rejection_reasons=rejection_reasons,
            capital_governor_decisions=capital_governor_decisions,
        )

    async def run_forever(self, *, interval_seconds: float = 30, stop_event: asyncio.Event | None = None) -> None:
        if interval_seconds <= 0:
            raise ValueError("interval_seconds must be positive")
        while stop_event is None or not stop_event.is_set():
            await self.run_once()
            try:
                await asyncio.wait_for(
                    stop_event.wait() if stop_event is not None else asyncio.sleep(interval_seconds),
                    timeout=interval_seconds if stop_event is not None else interval_seconds + 1,
                )
            except asyncio.TimeoutError:
                pass
