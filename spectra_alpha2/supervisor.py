"""Deterministic portfolio lifecycle: monitoring, exits, discovery and paper execution."""
from __future__ import annotations

import asyncio
import uuid
from dataclasses import dataclass, field
from decimal import Decimal

from .condor import CondorAnalyzer
from .execution import ExecutionRejected, ExecutionUncertain, HummingbotPaperExecutionClient
from .governor import CapitalDenied, CapitalGovernor
from .market_data import ResearchScanner
from .order_builder import build_buy_market_order, build_take_profit_limit_order
from .policy import (
    INITIAL_TARGET_POSITIONS,
    MAX_NEW_POSITIONS_PER_CYCLE,
    MAX_OPEN_POSITIONS,
    VCAP_OUTER_BOUNDARY,
)
from .safety import PaperSafetySettings
from .strategy import calculate_drawdown
from .historical_quarantine import HistoricalReconciliationQuarantine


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
        recovery_engine=None,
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
        self.recovery_engine = recovery_engine
        # Serialize autonomous and operator-triggered cycles. Without this gate,
        # concurrent scans can both observe the same free slot and over-admit.
        self._cycle_lock = asyncio.Lock()

    def admission_status(self) -> dict:
        """Read-only containment state for status/diagnostics."""
        return {
            "paused": self.pause_new_admissions,
            "reason": self.admission_pause_reason,
            "reconciliation_continues": True,
            "exit_processing_continues": True,
            "connector_monitoring_continues": True,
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
                    draft = build_take_profit_limit_order(
                        trading_pair=asset_id,
                        remaining_quantity=available,
                        fee_inclusive_cost_basis=allocated_basis,
                        base_amount_increment=candidate.base_amount_increment,
                        price_increment=candidate.price_increment,
                        strategy_origin=state["strategy_origin"],
                    )
                    # Do not park a resting exit order. Submit the LIMIT SELL only
                    # when the current bid has reached the fee-aware target.
                    if candidate.best_bid < draft.limit_price:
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
                blocked_assets.add(asset_id)
        return exit_orders, pending_orders, skipped, realized_fills, blocked_assets

    async def run_once(self) -> CycleReport:
        """Run one portfolio cycle; serialize all callers against the same ledger."""
        from .shutdown import is_shutdown_requested
        if is_shutdown_requested():
            raise RuntimeError("shutdown requested; portfolio cycle blocked")
        async with self._cycle_lock:
            return await self._run_once()

    async def _run_once(self) -> CycleReport:
        self.safety.assert_paper_mode()
        from .shutdown import is_shutdown_requested
        if is_shutdown_requested():
            raise RuntimeError("shutdown requested; portfolio cycle blocked")
        stages = {
            "reconciliation": "success", "historical_quarantine": "active",
            "recovery_monitoring": "success", "governed_exits": "success",
            "market_data": "fresh", "discovery": "success",
            "recovery_engine": "success" if self.recovery_engine else "not_configured",
            "admission": "blocked" if self.pause_new_admissions else "pending",
        }
        degraded: list[str] = []
        reconciled = []
        try:
            reconciled = await self.execution.reconcile_pending(
                self.governor, timeout_seconds=self.reconcile_timeout_seconds)
        except Exception as exc:
            stages["reconciliation"] = "unavailable"
            degraded.append("reconciliation: " + type(exc).__name__)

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
                blocks = 0
                proposals: list[tuple[dict, object, object, str]] = []
                demands: list[dict] = []
                for position in eligible:
                    asset_id = position["asset_id"]
                    try:
                        candidate = await self.scanner.inspect_pair(asset_id)
                    except Exception:
                        candidate = None
                    if candidate is None:
                        blocks += 1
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
                        blocks += 1
                        continue
                    demand_id = f"recovery-{position['position_id']}-{decision.step_id}"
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
                    allocation = self.governor.reserve_scheduled_batch(demands)
                    approved = {item["demand_id"]: item for item in allocation["approved"]}
                    for position, candidate, decision, demand_id in proposals:
                        if demand_id not in approved:
                            continue
                        await self.recovery_engine.execute_authorized(
                            position=position, candidate=candidate,
                            proposal=decision, authorization=approved[demand_id]["authorization"])
                    if allocation["rejected"]:
                        degraded.append("recovery_engine: %d scheduled demand(s) rejected" % len(allocation["rejected"]))
                if blocks:
                    stages["recovery_engine"] = "partial"
                    degraded.append("recovery_engine: %d asset(s) unavailable" % blocks)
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
        admission_safe = all(stages[key] in {"success", "no_candidates"} for key in critical)
        if self.pause_new_admissions or not admission_safe:
            if not self.pause_new_admissions:
                stages["admission"] = "blocked_degraded"
                degraded.append("admission: blocked by degraded critical stage")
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
                admissions_paused=self.pause_new_admissions,
                admission_pause_reason=self.admission_pause_reason,
                stages=stages,
                degraded_reasons=degraded,
                market_data_freshness=freshness,
            )

        recommendations = self.condor.recommend(candidates, limit=max(1, len(candidates)))
        candidate_by_pair = {candidate.trading_pair: candidate for candidate in candidates}
        active_positions = self.governor.list_positions()
        existing_assets = {position["asset_id"] for position in active_positions}
        slots = max(0, self.target_positions - len(active_positions))
        admission_budget = min(slots, self.max_new_positions_per_cycle)
        admitted = 0
        # A submitted-but-unresolved order already owns a durable position slot.
        # Count it against this cycle's admission budget just like a confirmed fill;
        # otherwise the loop can submit another asset while the first reservation
        # is still pending, exceeding the configured target.
        admission_slots_used = 0
        pending_orders = exit_pending + sum(1 for result in reconciled if result.status == "PENDING")
        skipped_existing = 0
        skipped_limits = exit_skipped

        if hasattr(self.governor, "reserve_initial_scheduled_batch"):
            demands=[]; selected=[]
            for recommendation in recommendations:
                candidate=candidate_by_pair.get(recommendation.trading_pair)
                if candidate is None:
                    continue
                if candidate.trading_pair in existing_assets or candidate.trading_pair in blocked_assets:
                    skipped_existing+=1
                    continue
                if admission_slots_used>=admission_budget:
                    break
                position_id=str(uuid.uuid4())
                key=f"alpha2-initial-{position_id}"
                demands.append({"demand_id":key,"position_id":position_id,
                                "asset_id":candidate.trading_pair,
                                "reference_price":candidate.last_price,
                                "idempotency_key":key,"strategy_origin":"TOP_GAINER","priority":0})
                selected.append((candidate,key))
                admission_slots_used += 1
            if demands:
                allocation=self.governor.reserve_initial_scheduled_batch(demands)
                approved={item["demand_id"]:item for item in allocation["approved"]}
                skipped_limits+=len(allocation["rejected"])
                submitted=set()
                try:
                    for candidate,key in selected:
                        if key not in approved:
                            continue
                        auth=approved[key]["authorization"]
                        draft=build_buy_market_order(
                            candidate,gross_quote_budget=auth.gross_notional,
                            max_slippage_fraction=self.max_slippage_fraction,
                            strategy_origin="TOP_GAINER")
                        submitted.add(key)
                        try:
                            result=await self.execution.submit_authorized_buy(
                                self.governor,auth,draft.request_body,timeout_seconds=self.order_timeout_seconds)
                        except ExecutionRejected:
                            self.governor.release_unfilled_reservation(auth.authorization_id,confirmed_no_fill=True)
                            skipped_limits+=1
                            continue
                        except ExecutionUncertain:
                            raise
                        if result.filled_quantity>0:
                            admitted+=1; existing_assets.add(candidate.trading_pair)
                        elif result.status=="PENDING":
                            pending_orders+=1; existing_assets.add(candidate.trading_pair)
                        else:
                            skipped_limits+=1
                except ExecutionUncertain:
                    # Never leave unsubmitted batch reservations behind after an
                    # uncertain execution; the uncertain one itself is retained.
                    for key,item in approved.items():
                        if key not in submitted:
                            self.governor.release_unfilled_reservation(
                                item["authorization_id"], confirmed_no_fill=True)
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
                except (CapitalDenied, ValueError):
                    if authorization is not None:
                        self.governor.release_unfilled_reservation(authorization.authorization_id, confirmed_no_fill=True)
                    skipped_limits += 1
                    continue
                try:
                    result = await self.execution.submit_authorized_buy(
                        self.governor,authorization,draft.request_body,timeout_seconds=self.order_timeout_seconds)
                except ExecutionRejected:
                    self.governor.release_unfilled_reservation(authorization.authorization_id, confirmed_no_fill=True)
                    skipped_limits += 1
                    continue
                except ExecutionUncertain:
                    raise
                if result.filled_quantity > 0:
                    admitted += 1; admission_slots_used += 1; existing_assets.add(candidate.trading_pair)
                elif result.status == "PENDING":
                    pending_orders += 1; admission_slots_used += 1; existing_assets.add(candidate.trading_pair)
                else:
                    skipped_limits += 1

        active_after = len(self.governor.list_positions())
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
            stages=stages,
            degraded_reasons=degraded,
            market_data_freshness=freshness,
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
