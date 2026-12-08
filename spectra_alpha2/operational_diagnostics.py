"""Read-only operational diagnostics for Spectra Finance Alpha 2.0.

Detection-only: never mutates financial state, never submits/cancels orders,
never releases/settles capital, never clears quarantine.
"""
from __future__ import annotations

import time
from dataclasses import asdict, dataclass
from decimal import Decimal
from typing import Any


ZERO = Decimal("0")


@dataclass
class SubsystemStatus:
    name: str
    state: str  # HEALTHY | DEGRADED | BLOCKED | UNKNOWN
    summary: str
    detail: str = ""
    action: str = ""
    requires_approval: bool = False


def _dec(value: Any) -> Decimal:
    try:
        return Decimal(str(value if value is not None else "0"))
    except Exception:
        return ZERO


def build_readiness(ledger: dict, *, api: dict, core_online: bool, ws: dict, quarantine_records: list, paper_flags: dict) -> dict:
    subsystems: list[SubsystemStatus] = []
    now = time.time()

    # Paper-only
    paper_ok = bool(paper_flags.get("paper_only")) and not bool(paper_flags.get("live_execution"))
    subsystems.append(SubsystemStatus(
        "paper_only",
        "HEALTHY" if paper_ok else "BLOCKED",
        "Paper-only enforcement verified" if paper_ok else "Paper-only enforcement not verified",
        detail=str({k: paper_flags.get(k) for k in ["paper_only", "live_execution", "connector"]}),
        action="" if paper_ok else "Stop and verify paper-only config before any operation",
        requires_approval=False,
    ))

    # Core/API
    subsystems.append(SubsystemStatus(
        "core_service",
        "HEALTHY" if core_online else "BLOCKED",
        "Core service online" if core_online else "Core service unavailable",
        action="" if core_online else "Inspect core container/process; do not mutate financial state",
    ))
    api_online = bool(api.get("online"))
    subsystems.append(SubsystemStatus(
        "hummingbot_api",
        "HEALTHY" if api_online else "BLOCKED",
        "Hummingbot API online" if api_online else "Hummingbot API unavailable",
        detail=str(api.get("paper_error") or ""),
        action="" if api_online else "Inspect hummingbot-api container and paper-only config",
    ))

    # Market data freshness
    ws_state = str(ws.get("state") or "UNAVAILABLE")
    last_age = ws.get("last_message_age_seconds")
    if ws_state in {"LIVE", "FRESH"}:
        md_state, md_summary = "HEALTHY", "Market data fresh"
    elif ws_state == "DELAYED":
        md_state, md_summary = "DEGRADED", "Market data delayed"
    elif ws_state in {"STALE", "UNAVAILABLE", "ERROR"}:
        md_state, md_summary = "BLOCKED", f"Market data {ws_state.lower()}"
    else:
        md_state, md_summary = "UNKNOWN", f"Market data state {ws_state}"
    subsystems.append(SubsystemStatus(
        "market_data",
        md_state,
        md_summary,
        detail=f"state={ws_state} last_message_age_seconds={last_age} subscriptions={ws.get('subscription_count')}",
        action="" if md_state == "HEALTHY" else "Do not use stale/unavailable data for execution decisions",
    ))

    # Capital accounting
    reservations = list((ledger.get("reservations") or {}).values())
    active_res = [r for r in reservations if str(r.get("status")) in {"RESERVED", "SUBMITTED"}]
    pools = list(ledger.get("pools") or [])
    initial = next((p for p in pools if str(p.get("pool_id")) == "INITIAL"), None)
    pool_reserved = _dec(initial.get("reserved")) if initial else ZERO
    active_total = sum((_dec(r.get("gross_notional")) + _dec(r.get("fee_reserve")) for r in active_res), ZERO)
    if active_res and pool_reserved == ZERO and active_total > ZERO:
        cap_state, cap_summary = "BLOCKED", "Capital accounting drift detected; spendable capital UNVERIFIED"
    elif active_res:
        cap_state, cap_summary = "DEGRADED", "Active reservations require reconciliation verification"
    else:
        cap_state, cap_summary = "HEALTHY", "No active reservation drift signal detected"
    subsystems.append(SubsystemStatus(
        "capital_accounting",
        cap_state,
        cap_summary,
        detail=f"INITIAL.reserved={pool_reserved} active_reservations={len(active_res)} active_gross_plus_fee={active_total}",
        action="" if cap_state == "HEALTHY" else "Do not infer spendable capital; Architect-approved Governor repair required before capital mutation",
        requires_approval=cap_state != "HEALTHY",
    ))

    # Quarantine
    q_count = len(quarantine_records)
    subsystems.append(SubsystemStatus(
        "quarantine",
        "DEGRADED" if q_count else "HEALTHY",
        f"{q_count} quarantined/protected record(s)" if q_count else "No quarantine records active",
        action="" if not q_count else "Protected records excluded from automatic mutation; Architect decision required",
        requires_approval=bool(q_count),
    ))

    # Pending exits
    exits = list(ledger.get("exit_authorizations") or [])
    pending_exits = [e for e in exits if str(e.get("status")) in {"AUTHORIZED", "SUBMITTED", "PENDING", "PARTIALLY_FILLED", "RESERVED"}]
    subsystems.append(SubsystemStatus(
        "pending_exits",
        "DEGRADED" if pending_exits else "HEALTHY",
        f"{len(pending_exits)} pending/unresolved exit authorization(s)" if pending_exits else "No pending exits",
        action="" if not pending_exits else "Reconcile before any exit mutation; no order cancel/replace/retry",
    ))

    # Ledger/read model basic consistency
    lots = list(ledger.get("lots") or [])
    positions = dict(ledger.get("positions") or {})
    lot_issues = []
    for lot in lots:
        pid = str(lot.get("position_id") or "")
        if pid and pid not in positions:
            lot_issues.append(f"lot {lot.get('lot_id')} missing position {pid}")
        rem = _dec(lot.get("remaining_quantity"))
        filled = _dec(lot.get("filled_quantity"))
        if rem < 0 or filled < 0 or rem > filled + Decimal("0.00000001"):
            lot_issues.append(f"lot {lot.get('lot_id')} quantity inconsistency")
    subsystems.append(SubsystemStatus(
        "ledger_consistency",
        "BLOCKED" if lot_issues else "HEALTHY",
        "Ledger consistency issues detected" if lot_issues else "Basic ledger consistency checks passed",
        detail="; ".join(lot_issues[:10]),
        action="" if not lot_issues else "Investigate read-only; no financial mutation",
    ))

    overall = "HEALTHY"
    for s in subsystems:
        if s.state == "BLOCKED":
            overall = "BLOCKED"; break
        if s.state == "UNKNOWN" and overall != "BLOCKED":
            overall = "UNKNOWN"
        if s.state == "DEGRADED" and overall == "HEALTHY":
            overall = "DEGRADED"

    return {
        "overall": overall,
        "generated_at": now,
        "subsystems": [asdict(s) for s in subsystems],
    }


def build_watchdog(ledger: dict, *, quarantine_records: list) -> dict:
    """Detection-only execution/reservation watchdog. No mutation, no order actions."""
    now = time.time()
    incidents = []
    quarantine_ids = {str(getattr(r, "reservation_id", "") or "") for r in quarantine_records}
    quarantine_auths = {str(getattr(r, "authorization_id", "") or "") for r in quarantine_records}
    quarantine_orders = {str(getattr(r, "order_id", "") or "") for r in quarantine_records}

    reservations = list((ledger.get("reservations") or {}).values())
    for r in reservations:
        rid = str(r.get("reservation_id") or "")
        status = str(r.get("status") or "")
        order_id = str(r.get("order_id") or "")
        protected = rid in quarantine_ids or order_id in quarantine_orders
        if status == "SUBMITTED" and not str(r.get("actual_gross") or ""):
            incidents.append({
                "id": f"watchdog.reservation.submitted_unsettled.{rid}",
                "severity": "warning" if protected else "critical",
                "asset": r.get("asset_id"),
                "reservation_id": rid,
                "order_id": order_id,
                "expected": "submitted reservation has confirmed fill evidence and settlement or confirmed terminal no-fill",
                "observed": f"status={status} actual_gross={r.get('actual_gross')} actual_fee={r.get('actual_fee')}",
                "protected": protected,
                "recommended": "Read-only reconcile against Hummingbot order/trade/receipt evidence; no release/settle without Architect approval",
                "requires_approval": True,
            })
        if status == "RESERVED" and not order_id:
            incidents.append({
                "id": f"watchdog.reservation.reserved_no_order.{rid}",
                "severity": "warning" if protected else "warning",
                "asset": r.get("asset_id"),
                "reservation_id": rid,
                "order_id": "",
                "expected": "reserved entry has dispatch/order evidence or verified safe expiry path",
                "observed": "RESERVED with no order_id",
                "protected": protected,
                "recommended": "Verify no dispatch/fill before any expiry; protected records require Architect decision",
                "requires_approval": True,
            })

    exits = list(ledger.get("exit_authorizations") or [])
    for e in exits:
        aid = str(e.get("authorization_id") or "")
        status = str(e.get("status") or "")
        order_id = str(e.get("order_id") or "")
        protected = aid in quarantine_auths or order_id in quarantine_orders
        if status in {"AUTHORIZED", "SUBMITTED", "PENDING", "PARTIALLY_FILLED"}:
            incidents.append({
                "id": f"watchdog.exit.pending.{aid}",
                "severity": "warning" if protected else "critical",
                "asset": e.get("asset_id"),
                "authorization_id": aid,
                "lot_id": e.get("lot_id"),
                "order_id": order_id,
                "expected": "exit reaches confirmed settled fill or verified terminal no-fill with complete evidence",
                "observed": f"status={status} actual_quantity={e.get('actual_quantity')} actual_gross={e.get('actual_gross')}",
                "protected": protected,
                "recommended": "Read-only reconcile; no cancel/replace/retry/release/settle",
                "requires_approval": True,
            })

    return {
        "generated_at": now,
        "incident_count": len(incidents),
        "critical_count": len([i for i in incidents if i["severity"] == "critical"]),
        "warning_count": len([i for i in incidents if i["severity"] == "warning"]),
        "incidents": incidents[:200],
        "detection_only": True,
    }
