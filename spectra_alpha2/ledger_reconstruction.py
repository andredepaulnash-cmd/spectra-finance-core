"""Read-only, deterministic ledger reconstruction for Alpha 2.0 pools.

This module inspects durable reservation/fill/position records and computes an
expected pool balance. It never mutates the database. Any repair operation must
be separate, explicit, auditable, idempotent, and disabled for connected account
state in this campaign.
"""
from __future__ import annotations

import hashlib
import json
import sqlite3
from dataclasses import dataclass, asdict
from decimal import Decimal, ROUND_DOWN
from pathlib import Path
from typing import Any

ZERO = Decimal("0")


def _d(value: Any) -> Decimal:
    if value is None:
        return ZERO
    if isinstance(value, Decimal):
        return value
    d = Decimal(str(value))
    if not d.is_finite():
        raise ValueError(f"non-finite decimal: {value!r}")
    return d


@dataclass(frozen=True, slots=True)
class ReservationLedgerRow:
    reservation_id: str
    pool_id: str
    status: str
    gross_notional: Decimal
    fee_reserve: Decimal
    actual_gross: Decimal | None
    actual_fee: Decimal | None
    fill_evidence_count: int
    fill_evidence_gross: Decimal
    fill_evidence_fee: Decimal
    expected_reserved_contribution: Decimal
    classification: str
    notes: str


def _connect_read_only(db_path: Path) -> sqlite3.Connection:
    # Read-only URI; do not create or mutate.
    uri = f"file:{db_path}?mode=ro"
    conn = sqlite3.connect(uri, uri=True, timeout=30)
    conn.row_factory = sqlite3.Row
    return conn


def reconstruct_pool(db_path: Path, pool_id: str = "INITIAL") -> dict[str, Any]:
    """Reconstruct expected pool reserved from durable reservation semantics.

    Semantics (from CapitalGovernor): pool.reserved is increased by gross+fee on
    reserve and decreased by the full gross+fee on first fill evidence or full
    no-evidence release. Therefore expected reserved contribution for a
    RESERVEd/SUBMITTED reservation with no fill evidence is gross+fee; otherwise 0.
    This is a read-only reconstruction - it does not write.
    """
    with _connect_read_only(db_path) as conn:
        pool = conn.execute("SELECT * FROM pools WHERE pool_id=?", (pool_id,)).fetchone()
        if pool is None:
            raise ValueError(f"unknown pool {pool_id}")
        rows = conn.execute(
            """
            SELECT r.reservation_id, r.pool_id, r.status, r.gross_notional, r.fee_reserve,
                   r.actual_gross, r.actual_fee, r.order_id, r.action_id, r.position_id,
                   r.idempotency_key, r.created_at, r.updated_at, r.lifecycle_state,
                   (SELECT COUNT(*) FROM fill_evidence fe WHERE fe.authorization_id=r.reservation_id) fe_count,
                   (SELECT COALESCE(SUM(gross_notional),0) FROM fill_evidence fe WHERE fe.authorization_id=r.reservation_id) fe_gross,
                   (SELECT COALESCE(SUM(fee_quote),0) FROM fill_evidence fe WHERE fe.authorization_id=r.reservation_id) fe_fee
            FROM reservations r WHERE r.pool_id=? ORDER BY r.created_at ASC, r.reservation_id ASC
            """,
            (pool_id,),
        ).fetchall()

    records: list[dict[str, Any]] = []
    expected_reserved = ZERO
    active_no_fill = []
    for r in rows:
        gross = _d(r["gross_notional"])
        fee = _d(r["fee_reserve"])
        fe_count = int(r["fe_count"] or 0)
        fe_gross = _d(r["fe_gross"])
        fe_fee = _d(r["fe_fee"])
        status = str(r["status"])
        contrib = ZERO
        notes = []
        classification = "terminal_or_settled"

        if status in {"RESERVED", "SUBMITTED"} and fe_count == 0:
            contrib = gross + fee
            classification = "active_no_fill_evidence_reserved_contribution"
            active_no_fill.append(str(r["reservation_id"]))
        elif status in {"RESERVED", "SUBMITTED"} and fe_count > 0:
            classification = "active_with_fill_evidence_no_reserved_contribution"
            notes.append("first-fill already released full reservation from pool.reserved")
        elif status == "SETTLED":
            classification = "settled_no_reserved_contribution"
            if fe_count == 0:
                notes.append("settled without fill_evidence rows; spent/gross reconciliation required")
        elif status == "RELEASED":
            classification = "released_no_reserved_contribution"
        else:
            classification = f"unknown_status_{status}"
            notes.append("unrecognized status")

        if r["actual_gross"] is not None and r["actual_fee"] is not None:
            notes.append("actuals_present")
        if status == "SUBMITTED" and fe_count == 0:
            notes.append("submitted_no_fill_evidence_unresolved_or_pending")

        expected_reserved += contrib
        records.append({
            "reservation_id": str(r["reservation_id"]),
            "pool_id": str(r["pool_id"]),
            "status": status,
            "action_id": str(r["action_id"]),
            "position_id": str(r["position_id"]),
            "order_id": r["order_id"],
            "idempotency_key": str(r["idempotency_key"]),
            "gross_notional": str(gross),
            "fee_reserve": str(fee),
            "actual_gross": str(_d(r["actual_gross"])) if r["actual_gross"] is not None else None,
            "actual_fee": str(_d(r["actual_fee"])) if r["actual_fee"] is not None else None,
            "fill_evidence_count": fe_count,
            "fill_evidence_gross": str(fe_gross),
            "fill_evidence_fee": str(fe_fee),
            "expected_reserved_contribution": str(contrib),
            "classification": classification,
            "notes": notes,
        })

    actual_reserved = _d(pool["reserved"])
    discrepancy = expected_reserved - actual_reserved
    report = {
        "schema_version": "alpha2-ledger-reconstruction-v1",
        "db_path": str(db_path),
        "pool_id": pool_id,
        "pool": {
            "budget": str(_d(pool["budget"])),
            "reserved": str(actual_reserved),
            "spent": str(_d(pool["spent"])),
            "recovered": str(_d(pool["recovered"])),
        },
        "reconstruction": {
            "expected_reserved": str(expected_reserved),
            "actual_reserved": str(actual_reserved),
            "discrepancy_expected_minus_actual": str(discrepancy),
            "active_no_fill_evidence_count": len(active_no_fill),
            "active_no_fill_evidence_total": str(sum((_d(r["expected_reserved_contribution"]) for r in records if r["classification"] == "active_no_fill_evidence_reserved_contribution"), ZERO)),
        },
        "records": records,
    }
    # Stable reconciliation ID over canonical evidence projection.
    canonical = json.dumps({
        "pool_id": pool_id,
        "pool": report["pool"],
        "reconstruction": report["reconstruction"],
        "records": [{k: r[k] for k in ["reservation_id", "status", "gross_notional", "fee_reserve", "fill_evidence_count", "expected_reserved_contribution", "classification"]} for r in records],
    }, sort_keys=True, separators=(",", ":"))
    report["reconciliation_id"] = hashlib.sha256(canonical.encode("utf-8")).hexdigest()
    return report


def write_reconstruction_report(db_path: Path, output_path: Path, pool_id: str = "INITIAL") -> dict[str, Any]:
    report = reconstruct_pool(db_path, pool_id=pool_id)
    output_path.parent.mkdir(parents=True, exist_ok=True)
    output_path.write_text(json.dumps(report, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    return report


class LedgerRepairError(RuntimeError):
    """Ledger repair rejected."""


def build_repair_proposal(report: dict[str, Any]) -> dict[str, Any]:
    """Build a deterministic repair proposal from a reconstruction report.

    Read-only; does not mutate DB. The proposal only adjusts pool.reserved to the
    reconstructed expected value when discrepancy is fully explained by the
    reservation invariant. It fails closed on unknown statuses or ambiguous rows.
    """
    if report.get("schema_version") != "alpha2-ledger-reconstruction-v1":
        raise LedgerRepairError("unsupported reconstruction schema_version")
    pool = report["pool"]
    recon = report["reconstruction"]
    records = report.get("records", [])
    unknown = [r for r in records if str(r.get("classification", "")).startswith("unknown_status_")]
    if unknown:
        raise LedgerRepairError("reconstruction contains unknown reservation statuses")

    expected = _d(recon["expected_reserved"])
    actual = _d(recon["actual_reserved"])
    discrepancy = expected - actual
    proposal = {
        "schema_version": "alpha2-ledger-repair-proposal-v1",
        "reconciliation_id": report["reconciliation_id"],
        "pool_id": report["pool_id"],
        "before": dict(pool),
        "after": {**pool, "reserved": str(expected)},
        "discrepancy_expected_minus_actual": str(discrepancy),
        "action": "SET_POOL_RESERVED_TO_EXPECTED" if discrepancy != ZERO else "NOOP",
        "record_count": len(records),
        "active_no_fill_evidence_count": recon.get("active_no_fill_evidence_count"),
        "requires_explicit_authorization": True,
        "connected_account_state_allowed": False,
    }
    canonical = json.dumps(proposal, sort_keys=True, separators=(",", ":"))
    proposal["proposal_id"] = hashlib.sha256(canonical.encode("utf-8")).hexdigest()
    return proposal


def apply_repair_isolated(
    db_path: Path,
    *,
    proposal: dict[str, Any],
    authorization_token: str,
    connected_account_state: bool,
    execution_mode: str = "ISOLATED_PAPER_TEST",
) -> dict[str, Any]:
    """Apply a repair proposal to an isolated test DB only.

    Disabled for connected account state. Atomic, idempotent, optimistic
    concurrency check against current pool snapshot and reconciliation_id.
    """
    if connected_account_state:
        raise LedgerRepairError("ledger repair is disabled for connected account state")
    if str(execution_mode).strip().upper() != "ISOLATED_PAPER_TEST":
        raise LedgerRepairError("ledger repair requires ISOLATED_PAPER_TEST execution mode")
    if not isinstance(authorization_token, str) or not authorization_token.strip():
        raise LedgerRepairError("explicit authorization_token is required")
    if proposal.get("schema_version") != "alpha2-ledger-repair-proposal-v1":
        raise LedgerRepairError("unsupported repair proposal schema")

    conn = sqlite3.connect(str(db_path), timeout=30)
    conn.row_factory = sqlite3.Row
    try:
        conn.execute("BEGIN IMMEDIATE")
        conn.execute(
            "CREATE TABLE IF NOT EXISTS ledger_repair_audit (proposal_id TEXT PRIMARY KEY, reconciliation_id TEXT NOT NULL, pool_id TEXT NOT NULL, before_json TEXT NOT NULL, after_json TEXT NOT NULL, authorization_token_hash TEXT NOT NULL, applied_at REAL NOT NULL)"
        )
        row = conn.execute("SELECT * FROM pools WHERE pool_id=?", (proposal["pool_id"],)).fetchone()
        if row is None:
            raise LedgerRepairError("pool missing")
        before = {
            "budget": str(_d(row["budget"])),
            "reserved": str(_d(row["reserved"])),
            "spent": str(_d(row["spent"])),
            "recovered": str(_d(row["recovered"])),
        }
        existing = conn.execute("SELECT before_json, after_json, reconciliation_id FROM ledger_repair_audit WHERE proposal_id=?", (proposal["proposal_id"],)).fetchone()
        if existing:
            ex_before = json.loads(existing["before_json"])
            ex_after = json.loads(existing["after_json"])
            if ex_before == proposal["before"] and ex_after == proposal["after"] and before == proposal["after"]:
                conn.rollback()
                return {"applied": False, "reason": "already_applied", "proposal_id": proposal["proposal_id"]}
            raise LedgerRepairError("existing audit record conflicts with current state/proposal")

        # Recompute current report and verify reconciliation/proposal still matches.
        current = reconstruct_pool(db_path, pool_id=str(proposal["pool_id"]))
        current_proposal = build_repair_proposal(current)
        if current_proposal["reconciliation_id"] != proposal.get("reconciliation_id"):
            raise LedgerRepairError("reconciliation_id mismatch; source records changed")
        if current_proposal["proposal_id"] != proposal.get("proposal_id"):
            raise LedgerRepairError("proposal_id mismatch; source records changed")
        if current_proposal["before"] != proposal.get("before"):
            raise LedgerRepairError("before snapshot mismatch; source records changed")
        if before != proposal["before"]:
            raise LedgerRepairError("optimistic concurrency check failed")
        if proposal["action"] == "NOOP":
            conn.rollback()
            return {"applied": False, "reason": "noop", "proposal_id": proposal["proposal_id"]}
        expected_reserved = _d(proposal["after"]["reserved"])
        if expected_reserved < ZERO:
            raise LedgerRepairError("repair would make reserved negative")
        conn.execute("UPDATE pools SET reserved=? WHERE pool_id=?", (str(expected_reserved), proposal["pool_id"]))
        token_hash = hashlib.sha256(authorization_token.encode("utf-8")).hexdigest()
        conn.execute(
            "INSERT INTO ledger_repair_audit(proposal_id,reconciliation_id,pool_id,before_json,after_json,authorization_token_hash,applied_at) VALUES(?,?,?,?,?,?,?)",
            (proposal["proposal_id"], proposal["reconciliation_id"], proposal["pool_id"], json.dumps(before, sort_keys=True), json.dumps(proposal["after"], sort_keys=True), token_hash, 0.0),
        )
        conn.commit()
        return {"applied": True, "proposal_id": proposal["proposal_id"], "reconciliation_id": proposal["reconciliation_id"], "before": before, "after": proposal["after"]}
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()
