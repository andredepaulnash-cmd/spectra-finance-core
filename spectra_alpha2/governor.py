"""Transactional SQLite CapitalGovernor for isolated paper capital."""
from __future__ import annotations

import json
import sqlite3
import threading
import time
import uuid
from dataclasses import dataclass
from decimal import Decimal
from enum import StrEnum
from pathlib import Path
from typing import Mapping

from .safety import PaperSafetySettings
from .shards import ShardStatus
from .recovery import RecoveryPolicy, combined_exposure_ceiling, drawdown, pool_for_stage
from .policy import (
    BUY_FEE_RATE,
    SELL_FEE_RATE,
    INITIAL_ENTRY_BUDGET,
    INITIAL_ENTRY_NOTIONAL,
    MAX_ASSET_GROSS_NOTIONAL, DUST_QUANTUM,
    MAX_OPEN_POSITIONS,
    VCAP_RECOVERY_POOL,
    gross_sell_notional_for_net_target,
    validate_asset_exposure,
)


ZERO = Decimal("0")
PAPER_CONNECTOR = "kraken_paper_trade"


class CapitalDenied(RuntimeError):
    pass


class CapitalPool(StrEnum):
    INITIAL = "INITIAL"
    RECOVERY = "RECOVERY"


class ReservationStatus(StrEnum):
    RESERVED = "RESERVED"
    SUBMITTED = "SUBMITTED"
    SETTLED = "SETTLED"
    RELEASED = "RELEASED"


class EntryLifecycleState(StrEnum):
    """Durable reservation-to-entry lifecycle. Additive to ReservationStatus."""

    APPROVED = "APPROVED"
    CAPITAL_RESERVED = "CAPITAL_RESERVED"
    DISPATCH_ATTEMPTED = "DISPATCH_ATTEMPTED"
    MARKET_BUY_SUBMITTED = "MARKET_BUY_SUBMITTED"
    PARTIALLY_FILLED = "PARTIALLY_FILLED"
    FILL_RECONCILED = "FILL_RECONCILED"
    OPEN_POSITION = "OPEN_POSITION"
    TERMINAL_NO_FILL = "TERMINAL_NO_FILL"
    UNKNOWN_EXCHANGE_STATUS = "UNKNOWN_EXCHANGE_STATUS"
    BLOCKED = "BLOCKED"


TERMINAL_ENTRY_LIFECYCLE_STATES = frozenset(
    {
        EntryLifecycleState.FILL_RECONCILED.value,
        EntryLifecycleState.OPEN_POSITION.value,
        EntryLifecycleState.TERMINAL_NO_FILL.value,
    }
)


_ALLOWED_ENTRY_LIFECYCLE_TRANSITIONS: dict[str, set[str]] = {
    "": {
        EntryLifecycleState.APPROVED.value,
        EntryLifecycleState.CAPITAL_RESERVED.value,
        EntryLifecycleState.DISPATCH_ATTEMPTED.value,
        EntryLifecycleState.MARKET_BUY_SUBMITTED.value,
        EntryLifecycleState.PARTIALLY_FILLED.value,
        EntryLifecycleState.FILL_RECONCILED.value,
        EntryLifecycleState.OPEN_POSITION.value,
        EntryLifecycleState.TERMINAL_NO_FILL.value,
        EntryLifecycleState.UNKNOWN_EXCHANGE_STATUS.value,
        EntryLifecycleState.BLOCKED.value,
    },
    EntryLifecycleState.APPROVED.value: {
        EntryLifecycleState.CAPITAL_RESERVED.value,
        EntryLifecycleState.BLOCKED.value,
    },
    EntryLifecycleState.CAPITAL_RESERVED.value: {
        EntryLifecycleState.DISPATCH_ATTEMPTED.value,
        EntryLifecycleState.MARKET_BUY_SUBMITTED.value,
        EntryLifecycleState.PARTIALLY_FILLED.value,
        EntryLifecycleState.FILL_RECONCILED.value,
        EntryLifecycleState.OPEN_POSITION.value,
        EntryLifecycleState.BLOCKED.value,
        EntryLifecycleState.TERMINAL_NO_FILL.value,
    },
    EntryLifecycleState.DISPATCH_ATTEMPTED.value: {
        EntryLifecycleState.DISPATCH_ATTEMPTED.value,
        EntryLifecycleState.MARKET_BUY_SUBMITTED.value,
        EntryLifecycleState.PARTIALLY_FILLED.value,
        EntryLifecycleState.FILL_RECONCILED.value,
        EntryLifecycleState.OPEN_POSITION.value,
        EntryLifecycleState.UNKNOWN_EXCHANGE_STATUS.value,
        EntryLifecycleState.TERMINAL_NO_FILL.value,
        EntryLifecycleState.BLOCKED.value,
    },
    EntryLifecycleState.MARKET_BUY_SUBMITTED.value: {
        EntryLifecycleState.MARKET_BUY_SUBMITTED.value,
        EntryLifecycleState.PARTIALLY_FILLED.value,
        EntryLifecycleState.FILL_RECONCILED.value,
        EntryLifecycleState.OPEN_POSITION.value,
        EntryLifecycleState.TERMINAL_NO_FILL.value,
        EntryLifecycleState.UNKNOWN_EXCHANGE_STATUS.value,
        EntryLifecycleState.BLOCKED.value,
    },
    EntryLifecycleState.PARTIALLY_FILLED.value: {
        EntryLifecycleState.PARTIALLY_FILLED.value,
        EntryLifecycleState.FILL_RECONCILED.value,
        EntryLifecycleState.OPEN_POSITION.value,
        EntryLifecycleState.UNKNOWN_EXCHANGE_STATUS.value,
        EntryLifecycleState.BLOCKED.value,
    },
    EntryLifecycleState.UNKNOWN_EXCHANGE_STATUS.value: {
        EntryLifecycleState.UNKNOWN_EXCHANGE_STATUS.value,
        EntryLifecycleState.MARKET_BUY_SUBMITTED.value,
        EntryLifecycleState.PARTIALLY_FILLED.value,
        EntryLifecycleState.FILL_RECONCILED.value,
        EntryLifecycleState.OPEN_POSITION.value,
        EntryLifecycleState.TERMINAL_NO_FILL.value,
        EntryLifecycleState.BLOCKED.value,
    },
    EntryLifecycleState.BLOCKED.value: {
        EntryLifecycleState.BLOCKED.value,
        EntryLifecycleState.CAPITAL_RESERVED.value,
        EntryLifecycleState.DISPATCH_ATTEMPTED.value,
        EntryLifecycleState.UNKNOWN_EXCHANGE_STATUS.value,
        EntryLifecycleState.TERMINAL_NO_FILL.value,
    },
    EntryLifecycleState.FILL_RECONCILED.value: {
        EntryLifecycleState.FILL_RECONCILED.value,
        EntryLifecycleState.OPEN_POSITION.value,
    },
    EntryLifecycleState.OPEN_POSITION.value: {EntryLifecycleState.OPEN_POSITION.value},
    EntryLifecycleState.TERMINAL_NO_FILL.value: {EntryLifecycleState.TERMINAL_NO_FILL.value},
}


def _guard_entry_lifecycle_transition(current: str | None, target: str) -> str:
    """Prevent terminal/invalid lifecycle regressions; tolerate legacy unknown states."""
    cur = str(current or "")
    tgt = str(target)
    if cur in TERMINAL_ENTRY_LIFECYCLE_STATES and tgt not in TERMINAL_ENTRY_LIFECYCLE_STATES:
        raise CapitalDenied(f"terminal entry lifecycle {cur} cannot transition to {tgt}")
    allowed = _ALLOWED_ENTRY_LIFECYCLE_TRANSITIONS.get(cur)
    if allowed is None:
        # Legacy/unrecognized state: do not fabricate history; allow forward move but never regress terminal.
        return tgt
    if tgt not in allowed:
        raise CapitalDenied(f"invalid entry lifecycle transition {cur or '<empty>'}->{tgt}")
    return tgt


@dataclass(frozen=True, slots=True)
class CapitalAuthorization:
    authorization_id: str
    idempotency_key: str
    position_id: str
    asset_id: str
    action_id: str
    pool: CapitalPool
    gross_notional: Decimal
    fee_reserve: Decimal
    connector: str = PAPER_CONNECTOR


@dataclass(frozen=True, slots=True)
class ExitAuthorization:
    authorization_id: str
    idempotency_key: str
    position_id: str
    asset_id: str
    lot_id: str
    quantity: Decimal
    minimum_price: Decimal
    expected_gross_proceeds: Decimal
    fee_reserve: Decimal
    connector: str = PAPER_CONNECTOR


class CapitalGovernor:
    """Single-writer transactional capital and order-authorization boundary."""

    def __init__(self, database_path: str | Path, *, environment: Mapping[str, str],
                 reservation_ttl_seconds: int = 90, recovery_policy: RecoveryPolicy | None = None,
                 initial_entry_gross: Decimal = INITIAL_ENTRY_NOTIONAL):
        if isinstance(reservation_ttl_seconds, bool) or not isinstance(reservation_ttl_seconds, int) or reservation_ttl_seconds <= 0:
            raise ValueError("reservation_ttl_seconds must be a positive integer")
        self.safety = PaperSafetySettings.from_environment(environment)
        self.safety.assert_paper_mode()
        self.database_path = str(database_path)
        self.reservation_ttl_seconds = reservation_ttl_seconds
        self.recovery_policy = recovery_policy
        self._batch_lock = threading.Lock()
        self.initial_entry_gross = self._positive(initial_entry_gross, "initial_entry_gross")
        if self.database_path != ":memory:":
            Path(self.database_path).parent.mkdir(parents=True, exist_ok=True)
        self._initialize()
        # Lazy import to break any circular dependency between governor and reconciliation.
        from .reconciliation import ReconciliationService  # imported at runtime, after both modules are loaded
        self.reconciliation = ReconciliationService(self)

    def _assert_paper(self) -> None:
        self.safety.assert_paper_mode()

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(self.database_path, timeout=30, isolation_level=None)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA busy_timeout=30000")
        conn.execute("PRAGMA foreign_keys=ON")
        if self.database_path != ":memory:":
            conn.execute("PRAGMA journal_mode=WAL")
            conn.execute("PRAGMA synchronous=FULL")
        return conn

    def _initialize(self) -> None:
        with self._connect() as conn:
            conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS pools (
                    pool_id TEXT PRIMARY KEY,
                    budget TEXT NOT NULL,
                    reserved TEXT NOT NULL DEFAULT '0',
                    spent TEXT NOT NULL DEFAULT '0',
                    recovered TEXT NOT NULL DEFAULT '0'
                );
                CREATE TABLE IF NOT EXISTS positions (
                    position_id TEXT PRIMARY KEY,
                    asset_id TEXT NOT NULL,
                    strategy_origin TEXT NOT NULL DEFAULT 'TOP_GAINER',
                    reference_price TEXT NOT NULL,
                    status TEXT NOT NULL,
                    gross_committed TEXT NOT NULL,
                    manual_review_required INTEGER NOT NULL DEFAULT 0,
                    manual_review_reason TEXT,
                    manual_review_at REAL,
                    created_at REAL NOT NULL,
                    updated_at REAL NOT NULL
                );
                CREATE UNIQUE INDEX IF NOT EXISTS idx_positions_one_active_asset
                    ON positions(asset_id) WHERE status IN ('RESERVED','OPEN');
                CREATE TABLE IF NOT EXISTS reservations (
                    reservation_id TEXT PRIMARY KEY,
                    idempotency_key TEXT NOT NULL UNIQUE,
                    position_id TEXT NOT NULL REFERENCES positions(position_id),
                    asset_id TEXT NOT NULL,
                    strategy_origin TEXT NOT NULL DEFAULT 'TOP_GAINER',
                    action_id TEXT NOT NULL,
                    pool_id TEXT NOT NULL REFERENCES pools(pool_id),
                    gross_notional TEXT NOT NULL,
                    fee_reserve TEXT NOT NULL,
                    status TEXT NOT NULL,
                    expires_at REAL NOT NULL,
                    order_id TEXT,
                    actual_gross TEXT,
                    actual_fee TEXT,
                    created_at REAL NOT NULL,
                    updated_at REAL NOT NULL,
                    lifecycle_state TEXT NOT NULL DEFAULT 'CAPITAL_RESERVED',
                    last_transition_at REAL,
                    last_transition_reason TEXT NOT NULL DEFAULT '',
                    dispatch_attempt_count INTEGER NOT NULL DEFAULT 0,
                    last_dispatch_at REAL,
                    dispatch_receipt_id TEXT NOT NULL DEFAULT '',
                    last_exchange_status TEXT NOT NULL DEFAULT '',
                    last_reconciliation_at REAL,
                    next_action TEXT NOT NULL DEFAULT '',
                    failure_reason TEXT NOT NULL DEFAULT ''
                );
                CREATE TABLE IF NOT EXISTS position_lots (
                    lot_id TEXT PRIMARY KEY,
                    position_id TEXT NOT NULL REFERENCES positions(position_id),
                    asset_id TEXT NOT NULL,
                    action_id TEXT NOT NULL,
                    pool_id TEXT NOT NULL REFERENCES pools(pool_id),
                    reservation_id TEXT NOT NULL UNIQUE REFERENCES reservations(reservation_id),
                    status TEXT NOT NULL,
                    gross_buy_notional TEXT NOT NULL DEFAULT '0',
                    buy_fee_quote TEXT NOT NULL DEFAULT '0',
                    filled_quantity TEXT NOT NULL DEFAULT '0',
                    remaining_quantity TEXT NOT NULL DEFAULT '0',
                    remaining_cost_basis_quote TEXT NOT NULL DEFAULT '0',
                    reserved_exit_quantity TEXT NOT NULL DEFAULT '0',
                    gross_sell_proceeds TEXT NOT NULL DEFAULT '0',
                    sell_fee_quote TEXT NOT NULL DEFAULT '0',
                    realized_pnl_quote TEXT NOT NULL DEFAULT '0',
                    dust_quantity TEXT NOT NULL DEFAULT '0',
                    created_at REAL NOT NULL,
                    updated_at REAL NOT NULL
                );
                CREATE INDEX IF NOT EXISTS idx_position_lots_position_status
                    ON position_lots(position_id,status);
                CREATE UNIQUE INDEX IF NOT EXISTS idx_reservations_unique_order
                    ON reservations(order_id) WHERE order_id IS NOT NULL;
                CREATE TABLE IF NOT EXISTS position_steps (
                    position_id TEXT NOT NULL REFERENCES positions(position_id),
                    step_id TEXT NOT NULL,
                    action_type TEXT NOT NULL,
                    status TEXT NOT NULL,
                    reservation_id TEXT,
                    drawdown TEXT NOT NULL,
                    updated_at REAL NOT NULL,
                    PRIMARY KEY(position_id,step_id)
                );
                CREATE TABLE IF NOT EXISTS vcap_shards (
                    shard_id TEXT PRIMARY KEY,
                    position_id TEXT NOT NULL REFERENCES positions(position_id),
                    asset_id TEXT NOT NULL,
                    step_id TEXT NOT NULL,
                    status TEXT NOT NULL,
                    reservation_id TEXT UNIQUE REFERENCES reservations(reservation_id),
                    created_at REAL NOT NULL,
                    updated_at REAL NOT NULL
                );
                CREATE INDEX IF NOT EXISTS idx_vcap_shards_asset_status
                    ON vcap_shards(asset_id, status);
                CREATE TABLE IF NOT EXISTS vcap_shard_slots (
                    slot_key TEXT PRIMARY KEY,
                    position_id TEXT NOT NULL,
                    asset_id TEXT NOT NULL,
                    slot_id TEXT NOT NULL,
                    status TEXT NOT NULL,
                    active_step_id TEXT,
                    updated_at REAL NOT NULL,
                    UNIQUE(position_id, slot_id)
                );
                CREATE INDEX IF NOT EXISTS idx_vcap_shard_slots_asset
                    ON vcap_shard_slots(asset_id, status);
                CREATE TABLE IF NOT EXISTS recovery_dispatches (
                    dispatch_id TEXT PRIMARY KEY,
                    idempotency_key TEXT NOT NULL UNIQUE,
                    position_id TEXT NOT NULL,
                    asset_id TEXT NOT NULL,
                    strategy TEXT NOT NULL,
                    stage_id TEXT NOT NULL,
                    shard_id TEXT,
                    level_id TEXT,
                    state TEXT NOT NULL,
                    threshold TEXT,
                    reference_price TEXT,
                    drawdown TEXT,
                    gross_notional TEXT NOT NULL,
                    fee_reserve TEXT NOT NULL DEFAULT '0',
                    pool_id TEXT,
                    reservation_id TEXT,
                    order_id TEXT,
                    exchange_order_ref TEXT,
                    cumulative_filled_qty TEXT NOT NULL DEFAULT '0',
                    cumulative_filled_gross TEXT NOT NULL DEFAULT '0',
                    cumulative_filled_fee TEXT NOT NULL DEFAULT '0',
                    reason TEXT NOT NULL DEFAULT '',
                    evidence_json TEXT NOT NULL DEFAULT '{}',
                    created_at REAL NOT NULL,
                    updated_at REAL NOT NULL,
                    last_transition_at REAL NOT NULL
                );
                CREATE INDEX IF NOT EXISTS idx_recovery_dispatches_position
                    ON recovery_dispatches(position_id, stage_id, state);
                CREATE INDEX IF NOT EXISTS idx_recovery_dispatches_order
                    ON recovery_dispatches(order_id) WHERE order_id IS NOT NULL;
                CREATE TABLE IF NOT EXISTS recovery_dispatch_events (
                    event_id TEXT PRIMARY KEY,
                    dispatch_id TEXT NOT NULL,
                    from_state TEXT,
                    to_state TEXT NOT NULL,
                    reason TEXT NOT NULL DEFAULT '',
                    metadata_json TEXT NOT NULL DEFAULT '{}',
                    created_at REAL NOT NULL
                );
                CREATE INDEX IF NOT EXISTS idx_recovery_dispatch_events_dispatch
                    ON recovery_dispatch_events(dispatch_id, created_at);
                CREATE TRIGGER IF NOT EXISTS trg_vcap_shard_slots_max_active_ins
                BEFORE INSERT ON vcap_shard_slots
                WHEN NEW.status = 'ACTIVE'
                BEGIN
                    SELECT CASE WHEN (
                        SELECT COUNT(*) FROM vcap_shard_slots
                        WHERE asset_id = NEW.asset_id AND status = 'ACTIVE'
                    ) >= 2 THEN RAISE(ABORT, 'VCAP_MAX_ACTIVE_SHARDS') END;
                END;
                CREATE TRIGGER IF NOT EXISTS trg_vcap_shard_slots_max_active_upd
                BEFORE UPDATE OF status ON vcap_shard_slots
                WHEN NEW.status = 'ACTIVE' AND OLD.status != 'ACTIVE'
                BEGIN
                    SELECT CASE WHEN (
                        SELECT COUNT(*) FROM vcap_shard_slots
                        WHERE asset_id = NEW.asset_id AND status = 'ACTIVE'
                    ) >= 2 THEN RAISE(ABORT, 'VCAP_MAX_ACTIVE_SHARDS') END;
                END;
                CREATE TABLE IF NOT EXISTS exit_dispatches (
                    dispatch_id TEXT PRIMARY KEY,
                    idempotency_key TEXT NOT NULL UNIQUE,
                    position_id TEXT NOT NULL,
                    asset_id TEXT NOT NULL,
                    lot_id TEXT NOT NULL,
                    authorization_id TEXT,
                    order_id TEXT,
                    state TEXT NOT NULL,
                    quantity TEXT NOT NULL,
                    gross_notional TEXT NOT NULL DEFAULT '0',
                    fee_quote TEXT NOT NULL DEFAULT '0',
                    net_pnl_quote TEXT NOT NULL DEFAULT '0',
                    reason TEXT NOT NULL DEFAULT '',
                    evidence_json TEXT NOT NULL DEFAULT '{}',
                    created_at REAL NOT NULL,
                    updated_at REAL NOT NULL,
                    last_transition_at REAL NOT NULL
                );
                CREATE INDEX IF NOT EXISTS idx_exit_dispatches_lot
                    ON exit_dispatches(lot_id, updated_at DESC);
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
                );
                CREATE UNIQUE INDEX IF NOT EXISTS idx_shared_dispatch_idexp
                    ON shared_dispatches (idempotency_key);
                CREATE INDEX IF NOT EXISTS idx_shared_dispatch_asset
                    ON shared_dispatches (asset_id, state);
                CREATE TABLE IF NOT EXISTS vacancy_slots (
                    slot_id TEXT PRIMARY KEY,
                    target_scope TEXT NOT NULL DEFAULT 'default',
                    status TEXT NOT NULL,
                    position_id TEXT,
                    asset_id TEXT,
                    vacant_since REAL,
                    eligible_at REAL,
                    replacement_idempotency_key TEXT,
                    candidate_asset_id TEXT,
                    reason TEXT NOT NULL DEFAULT '',
                    metadata_json TEXT NOT NULL DEFAULT '{}',
                    updated_at REAL NOT NULL
                );
                CREATE INDEX IF NOT EXISTS idx_vacancy_slots_status
                    ON vacancy_slots(status, eligible_at);
                CREATE TABLE IF NOT EXISTS exit_authorizations (
                    authorization_id TEXT PRIMARY KEY,
                    idempotency_key TEXT NOT NULL UNIQUE,
                    position_id TEXT NOT NULL REFERENCES positions(position_id),
                    asset_id TEXT NOT NULL,
                    lot_id TEXT NOT NULL REFERENCES position_lots(lot_id),
                    quantity TEXT NOT NULL,
                    minimum_price TEXT NOT NULL,
                    expected_gross_proceeds TEXT NOT NULL,
                    fee_reserve TEXT NOT NULL,
                    status TEXT NOT NULL,
                    expires_at REAL NOT NULL,
                    order_id TEXT,
                    actual_quantity TEXT,
                    actual_gross TEXT,
                    actual_fee TEXT,
                    created_at REAL NOT NULL,
                    updated_at REAL NOT NULL
                );
                CREATE UNIQUE INDEX IF NOT EXISTS idx_exit_authorizations_unique_order
                    ON exit_authorizations(order_id) WHERE order_id IS NOT NULL;
                CREATE TABLE IF NOT EXISTS events (
                    event_id INTEGER PRIMARY KEY AUTOINCREMENT,
                    event_type TEXT NOT NULL,
                    entity_id TEXT NOT NULL,
                    payload TEXT NOT NULL,
                    occurred_at REAL NOT NULL
                );
                CREATE TABLE IF NOT EXISTS pool_ledger (
                    ledger_id TEXT PRIMARY KEY,
                    pool_id TEXT NOT NULL REFERENCES pools(pool_id),
                    owner_type TEXT NOT NULL,
                    owner_id TEXT NOT NULL,
                    reservation_id TEXT,
                    position_id TEXT,
                    order_id TEXT,
                    trade_id TEXT,
                    lot_id TEXT,
                    transition_type TEXT NOT NULL,
                    amount TEXT NOT NULL DEFAULT '0',
                    fee TEXT NOT NULL DEFAULT '0',
                    before_json TEXT NOT NULL,
                    after_json TEXT NOT NULL,
                    idempotency_key TEXT NOT NULL,
                    occurred_at REAL NOT NULL,
                    metadata_json TEXT NOT NULL DEFAULT '{}'
                );
                CREATE INDEX IF NOT EXISTS idx_pool_ledger_pool_time
                    ON pool_ledger(pool_id, occurred_at);
                CREATE INDEX IF NOT EXISTS idx_pool_ledger_reservation
                    ON pool_ledger(reservation_id, occurred_at);
                CREATE UNIQUE INDEX IF NOT EXISTS idx_pool_ledger_idempotency
                    ON pool_ledger(idempotency_key);
                CREATE INDEX IF NOT EXISTS idx_exit_authorizations_status_created
                    ON exit_authorizations(status, created_at);
                CREATE INDEX IF NOT EXISTS idx_events_entity_type_time
                    ON events(entity_id, event_type, occurred_at);
                CREATE INDEX IF NOT EXISTS idx_reservations_status_created
                    ON reservations(status, created_at);
                CREATE TABLE IF NOT EXISTS fill_evidence (
                    evidence_id TEXT PRIMARY KEY,
                    authorization_id TEXT NOT NULL REFERENCES reservations(reservation_id),
                    trade_id TEXT NOT NULL,
                    quantity TEXT NOT NULL,
                    price TEXT NOT NULL,
                    fee_quote TEXT NOT NULL,
                    gross_notional TEXT NOT NULL,
                    recorded_at REAL NOT NULL,
                    sequence INTEGER NOT NULL DEFAULT 0,
                    UNIQUE(authorization_id, trade_id)
                );
                CREATE INDEX IF NOT EXISTS idx_fill_evidence_authorization
                    ON fill_evidence(authorization_id);
                CREATE TABLE IF NOT EXISTS exit_fill_evidence (
                    evidence_id TEXT PRIMARY KEY,
                    authorization_id TEXT NOT NULL REFERENCES exit_authorizations(authorization_id),
                    trade_id TEXT NOT NULL,
                    quantity TEXT NOT NULL,
                    price TEXT NOT NULL,
                    fee_quote TEXT NOT NULL,
                    gross_notional TEXT NOT NULL,
                    recorded_at REAL NOT NULL,
                    sequence INTEGER NOT NULL DEFAULT 0,
                    UNIQUE(authorization_id, trade_id)
                );
                """
            )
            vcap_columns={row[1]:row for row in conn.execute("PRAGMA table_info(vcap_shards)")}
            if vcap_columns.get("reservation_id") is not None and vcap_columns["reservation_id"][3] == 1:
                conn.execute("ALTER TABLE vcap_shards RENAME TO vcap_shards_legacy")
                conn.execute("""CREATE TABLE vcap_shards (
                    shard_id TEXT PRIMARY KEY,
                    position_id TEXT NOT NULL REFERENCES positions(position_id),
                    asset_id TEXT NOT NULL,
                    step_id TEXT NOT NULL,
                    status TEXT NOT NULL,
                    reservation_id TEXT UNIQUE REFERENCES reservations(reservation_id),
                    created_at REAL NOT NULL,
                    updated_at REAL NOT NULL
                )""")
                conn.execute("INSERT INTO vcap_shards SELECT * FROM vcap_shards_legacy")
                conn.execute("DROP TABLE vcap_shards_legacy")
                conn.execute("CREATE INDEX IF NOT EXISTS idx_vcap_shards_asset_status ON vcap_shards(asset_id,status)")
            position_columns={row[1] for row in conn.execute("PRAGMA table_info(positions)")}
            for column,declaration in (
                ("strategy_origin","TEXT NOT NULL DEFAULT 'TOP_GAINER'"),
                ("manual_review_required","INTEGER NOT NULL DEFAULT 0"),
                ("manual_review_reason","TEXT"),
                ("manual_review_at","REAL"),
            ):
                if column not in position_columns:
                    conn.execute(f"ALTER TABLE positions ADD COLUMN {column} {declaration}")
            reservation_columns={row[1] for row in conn.execute("PRAGMA table_info(reservations)")}
            if "strategy_origin" not in reservation_columns:
                conn.execute("ALTER TABLE reservations ADD COLUMN strategy_origin TEXT NOT NULL DEFAULT 'TOP_GAINER'")
            if "unfilled_released" not in reservation_columns:
                conn.execute("ALTER TABLE reservations ADD COLUMN unfilled_released INTEGER NOT NULL DEFAULT 0")
            if "release_evidence_ids" not in reservation_columns:
                conn.execute("ALTER TABLE reservations ADD COLUMN release_evidence_ids TEXT NOT NULL DEFAULT '[]'")
            if "confirmed_cancelled_quantity" not in reservation_columns:
                conn.execute("ALTER TABLE reservations ADD COLUMN confirmed_cancelled_quantity TEXT NOT NULL DEFAULT '0'")
            if "lifecycle_state" not in reservation_columns:
                conn.execute("ALTER TABLE reservations ADD COLUMN lifecycle_state TEXT NOT NULL DEFAULT 'CAPITAL_RESERVED'")
            if "last_transition_at" not in reservation_columns:
                conn.execute("ALTER TABLE reservations ADD COLUMN last_transition_at REAL")
            if "last_transition_reason" not in reservation_columns:
                conn.execute("ALTER TABLE reservations ADD COLUMN last_transition_reason TEXT NOT NULL DEFAULT ''")
            if "dispatch_attempt_count" not in reservation_columns:
                conn.execute("ALTER TABLE reservations ADD COLUMN dispatch_attempt_count INTEGER NOT NULL DEFAULT 0")
            if "last_dispatch_at" not in reservation_columns:
                conn.execute("ALTER TABLE reservations ADD COLUMN last_dispatch_at REAL")
            if "dispatch_receipt_id" not in reservation_columns:
                conn.execute("ALTER TABLE reservations ADD COLUMN dispatch_receipt_id TEXT NOT NULL DEFAULT ''")
            if "last_exchange_status" not in reservation_columns:
                conn.execute("ALTER TABLE reservations ADD COLUMN last_exchange_status TEXT NOT NULL DEFAULT ''")
            if "last_reconciliation_at" not in reservation_columns:
                conn.execute("ALTER TABLE reservations ADD COLUMN last_reconciliation_at REAL")
            if "next_action" not in reservation_columns:
                conn.execute("ALTER TABLE reservations ADD COLUMN next_action TEXT NOT NULL DEFAULT ''")
            if "failure_reason" not in reservation_columns:
                conn.execute("ALTER TABLE reservations ADD COLUMN failure_reason TEXT NOT NULL DEFAULT ''")
            lot_columns={row[1] for row in conn.execute("PRAGMA table_info(position_lots)")}
            if "dust_quantity" not in lot_columns:
                conn.execute("ALTER TABLE position_lots ADD COLUMN dust_quantity TEXT NOT NULL DEFAULT '0'")
            exit_columns={row[1] for row in conn.execute("PRAGMA table_info(exit_authorizations)")}
            if "shortfall_reported" not in exit_columns:
                conn.execute("ALTER TABLE exit_authorizations ADD COLUMN shortfall_reported INTEGER NOT NULL DEFAULT 0")
            conn.execute(
                "INSERT OR IGNORE INTO pools(pool_id,budget,reserved,spent,recovered) VALUES(?,?,?,?,?)",
                (CapitalPool.INITIAL.value, str(INITIAL_ENTRY_BUDGET), "0", "0", "0"),
            )
            conn.execute(
                "INSERT OR IGNORE INTO pools(pool_id,budget,reserved,spent,recovered) VALUES(?,?,?,?,?)",
                (CapitalPool.RECOVERY.value, str(VCAP_RECOVERY_POOL), "0", "0", "0"),
            )
            # Shared dispatch table for BUY/SELL reconciliation service.
            conn.execute(
                """CREATE TABLE IF NOT EXISTS shared_dispatches (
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
                )"""
            )
            conn.execute(
                "CREATE UNIQUE INDEX IF NOT EXISTS idx_shared_dispatch_idexp"
                " ON shared_dispatches (idempotency_key)"
            )
            conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_shared_dispatch_asset"
                " ON shared_dispatches (asset_id, state)"
            )
        # Initialize the shared reconciliation service so that the shared_dispatches
        # table and associated bookkeeping are ready for use by BUY and SELL pathways.
        from .reconciliation import ReconciliationService  # lazy import at runtime
        self.reconciliation = ReconciliationService(self)

    @staticmethod
    def _positive(value: Decimal, name: str) -> Decimal:
        if not isinstance(value, Decimal) or not value.is_finite() or value <= ZERO:
            raise ValueError(f"{name} must be a finite positive Decimal")
        return value

    def recent_events(self, entity_id: str, event_type: str, seconds: float) -> int:
        """Count recent audit events for an entity. Used for safe retry cooldowns."""
        self._assert_paper()
        cutoff = time.time() - float(seconds)
        with self._connect() as conn:
            row = conn.execute(
                "SELECT COUNT(*) FROM events WHERE entity_id=? AND event_type=? AND occurred_at>=?",
                (entity_id, event_type, cutoff),
            ).fetchone()
        return int(row[0] or 0)

    def recovery_event(self, authorization_id: str, event_type: str, payload: dict) -> None:
        """Append a structured recovery event without changing capital state."""
        self._assert_paper()
        with self._connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            try:
                self._event(conn,event_type,authorization_id,payload)
                conn.commit()
            except Exception:
                conn.rollback()
                raise

    @staticmethod
    def _event(conn: sqlite3.Connection, event_type: str, entity_id: str, payload: dict) -> None:
        conn.execute(
            "INSERT INTO events(event_type,entity_id,payload,occurred_at) VALUES(?,?,?,?)",
            (event_type, entity_id, json.dumps(payload, sort_keys=True), time.time()),
        )

    @staticmethod
    def _pool_snapshot(conn: sqlite3.Connection, pool_id: str) -> dict[str, str]:
        row = conn.execute("SELECT budget,reserved,spent,recovered FROM pools WHERE pool_id=?", (pool_id,)).fetchone()
        if row is None:
            raise CapitalDenied(f"unknown pool {pool_id}")
        return {k: str(Decimal(row[k])) for k in ("budget", "reserved", "spent", "recovered")}

    @staticmethod
    def _pool_ledger(
        conn: sqlite3.Connection,
        *,
        pool_id: str,
        owner_type: str,
        owner_id: str,
        transition_type: str,
        amount: Decimal = ZERO,
        fee: Decimal = ZERO,
        before: dict[str, str],
        after: dict[str, str],
        idempotency_key: str,
        reservation_id: str | None = None,
        position_id: str | None = None,
        order_id: str | None = None,
        trade_id: str | None = None,
        lot_id: str | None = None,
        metadata: dict | None = None,
        occurred_at: float | None = None,
    ) -> None:
        conn.execute(
            """INSERT OR IGNORE INTO pool_ledger
            (ledger_id,pool_id,owner_type,owner_id,reservation_id,position_id,order_id,trade_id,lot_id,
             transition_type,amount,fee,before_json,after_json,idempotency_key,occurred_at,metadata_json)
            VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
            (
                str(uuid.uuid4()),
                pool_id,
                owner_type,
                owner_id,
                reservation_id,
                position_id,
                order_id,
                trade_id,
                lot_id,
                transition_type,
                str(amount),
                str(fee),
                json.dumps(before, sort_keys=True),
                json.dumps(after, sort_keys=True),
                idempotency_key,
                float(time.time() if occurred_at is None else occurred_at),
                json.dumps(metadata or {}, sort_keys=True),
            ),
        )

    @staticmethod
    def _available_pool(conn: sqlite3.Connection, pool: CapitalPool) -> Decimal:
        row = conn.execute("SELECT budget,reserved,spent,recovered FROM pools WHERE pool_id=?", (pool.value,)).fetchone()
        return Decimal(row["budget"]) - Decimal(row["reserved"]) - Decimal(row["spent"]) + Decimal(row["recovered"])

    @staticmethod
    def _nonnegative_decimal(value, name: str) -> Decimal:
        try:
            result = Decimal(str(value))
        except Exception as exc:
            raise CapitalDenied(f"cannot reliably calculate outstanding asset exposure: {name}") from exc
        if not result.is_finite() or result < ZERO:
            raise CapitalDenied(f"cannot reliably calculate outstanding asset exposure: {name}")
        return result

    def _ensure_vcap_slots(self, conn: sqlite3.Connection, position_id: str, asset_id: str, now: float) -> None:
        from .policy import VCAP_CONFIGURED_SHARDS_PER_ASSET
        for i in range(1, VCAP_CONFIGURED_SHARDS_PER_ASSET + 1):
            slot_id = f"VCAP_S{i}"
            slot_key = f"{position_id}:{slot_id}"
            conn.execute(
                """INSERT OR IGNORE INTO vcap_shard_slots(slot_key,position_id,asset_id,slot_id,status,active_step_id,updated_at)
                VALUES(?,?,?,?,?,?,?)""",
                (slot_key, position_id, asset_id, slot_id, "WAITING", None, now),
            )

    def _asset_outstanding_gross(self, conn: sqlite3.Connection, asset_id: str) -> Decimal:
        """Outstanding gross exposure for one asset, counted exactly once.

        RESERVED positions contribute their reservation once. For OPEN positions,
        each independent lot contributes either (a) its full authorized gross while
        still RESERVED/SUBMITTED with no confirmed fill, or (b) the pro-rata gross
        of its confirmed remaining quantity plus any still-unfilled authorized
        remainder while the reservation remains SUBMITTED. Closed, cancelled,
        released and resolved fragments contribute nothing. Fees are never counted
        as gross notional. Called inside BEGIN IMMEDIATE; fail closed on doubt.
        """
        try:
            total = ZERO
            for row in conn.execute(
                "SELECT gross_committed FROM positions WHERE asset_id=? AND status='RESERVED'",
                (asset_id,)).fetchall():
                total += self._nonnegative_decimal(row["gross_committed"], "positions.gross_committed")
            rows = conn.execute(
                """SELECT l.status AS lot_status, l.gross_buy_notional, l.filled_quantity,
                          l.remaining_quantity, r.status AS reservation_status,
                          r.gross_notional AS reserved_gross
                FROM position_lots l
                JOIN positions p ON p.position_id=l.position_id
                LEFT JOIN reservations r ON r.reservation_id=l.reservation_id
                WHERE p.asset_id=? AND p.status='OPEN'
                  AND l.status IN ('RESERVED','SUBMITTED','FILLED','ACTIVE')""",
                (asset_id,)).fetchall()
            for row in rows:
                lot_status = str(row["lot_status"])
                reservation_status = str(row["reservation_status"] or "")
                reserved = self._nonnegative_decimal(row["reserved_gross"], "reservations.gross_notional")
                if lot_status in {"RESERVED", "SUBMITTED"}:
                    gross_buy = self._nonnegative_decimal(row["gross_buy_notional"], "gross_buy_notional")
                    if gross_buy == ZERO:
                        # No confirmed fill yet: count the authorization once.
                        total += reserved
                    else:
                        filled = self._nonnegative_decimal(row["filled_quantity"], "filled_quantity")
                        remaining = self._nonnegative_decimal(row["remaining_quantity"], "remaining_quantity")
                        if filled <= ZERO or remaining > filled:
                            raise CapitalDenied("cannot reliably calculate outstanding asset exposure")
                        total += remaining * gross_buy / filled
                        if reservation_status == ReservationStatus.SUBMITTED.value:
                            unfilled = reserved - gross_buy
                            if unfilled < ZERO:
                                raise CapitalDenied("confirmed fill exceeds authorized gross")
                            total += unfilled
                    continue
                gross_buy = self._nonnegative_decimal(row["gross_buy_notional"], "gross_buy_notional")
                filled = self._nonnegative_decimal(row["filled_quantity"], "filled_quantity")
                remaining = self._nonnegative_decimal(row["remaining_quantity"], "remaining_quantity")
                if gross_buy <= ZERO or filled <= ZERO or remaining > filled:
                    raise CapitalDenied("cannot reliably calculate outstanding asset exposure: missing actual fill")
                total += remaining * gross_buy / filled
                if reservation_status == ReservationStatus.SUBMITTED.value:
                    unfilled = reserved - gross_buy
                    if unfilled < ZERO:
                        raise CapitalDenied("confirmed fill exceeds authorized gross")
                    total += unfilled
            if not total.is_finite() or total < ZERO:
                raise CapitalDenied("cannot reliably calculate outstanding asset exposure")
            return total
        except CapitalDenied:
            raise
        except Exception as exc:
            raise CapitalDenied("cannot reliably calculate outstanding asset exposure") from exc

    def released_unfilled_reservation_for_key(self, idempotency_key: str) -> dict | None:
        """Return RELEASED reservation for key if it was never submitted/filled (safe to supersede)."""
        with self._connect() as conn:
            row = conn.execute(
                "SELECT reservation_id,status,order_id,unfilled_released FROM reservations WHERE idempotency_key=?",
                (str(idempotency_key),)).fetchone()
            if row is None:
                return None
            if str(row["status"]) != ReservationStatus.RELEASED.value:
                return dict(row)
            if row["order_id"]:
                return dict(row)
            has_fill = conn.execute("SELECT 1 FROM fill_evidence WHERE authorization_id=? LIMIT 1", (str(row["reservation_id"]),)).fetchone()
            if has_fill:
                return dict(row)
            return {"reservation_id": row["reservation_id"], "status": row["status"], "order_id": row["order_id"], "supersedable": True}

    def reservation_position_is_active(self, reservation_id: str) -> bool:
        """True when reservation's position is still RESERVED/OPEN (fail closed on ambiguity)."""
        if not reservation_id:
            return True
        with self._connect() as conn:
            row = conn.execute(
                "SELECT p.status AS position_status, r.status AS reservation_status FROM reservations r " 
                "LEFT JOIN positions p ON p.position_id = r.position_id WHERE r.reservation_id=?",
                (str(reservation_id),),
            ).fetchone()
            if row is None:
                return True
            pstatus = str(row["position_status"] or "").upper()
            rstatus = str(row["reservation_status"] or "").upper()
            if pstatus in {"RESERVED", "OPEN"}:
                return True
            if pstatus in {"CLOSED", "CANCELLED"}:
                return False
            # Unknown/missing position row: fail closed.
            return True

    def _reserve_initial_in_tx(self, conn: sqlite3.Connection, *, position_id: str,
                                asset_id: str, price: Decimal, idempotency_key: str,
                                strategy_origin: str) -> CapitalAuthorization:
        """Create an initial reservation inside an already-open transaction."""
        count=conn.execute("SELECT COUNT(*) AS n FROM positions WHERE status IN ('RESERVED','OPEN')").fetchone()["n"]
        if count>=MAX_OPEN_POSITIONS:
            raise CapitalDenied(f"{MAX_OPEN_POSITIONS}-position hard ceiling reached")
        if conn.execute("SELECT 1 FROM positions WHERE asset_id=? AND status IN ('RESERVED','OPEN')",(asset_id,)).fetchone():
            raise CapitalDenied("asset already has a position")
        if conn.execute("SELECT 1 FROM reservations WHERE idempotency_key=?",(idempotency_key,)).fetchone():
            raise CapitalDenied("duplicate initial idempotency key")
        committed=self._asset_outstanding_gross(conn,asset_id)
        try:
            validate_asset_exposure(committed,self.initial_entry_gross)
        except ValueError as exc:
            raise CapitalDenied("per-asset gross-notional cap exceeded") from exc
        amount=self.initial_entry_gross
        fee=amount*BUY_FEE_RATE
        now=time.time()
        reservation_id=str(uuid.uuid4())
        if self._available_pool(conn,CapitalPool.INITIAL)<amount+fee:
            raise CapitalDenied("initial-entry pool has insufficient available capital")
        conn.execute(
            """INSERT INTO positions(position_id,asset_id,strategy_origin,reference_price,status,gross_committed,created_at,updated_at)
            VALUES(?,?,?,?,?,?,?,?)""",
            (position_id,asset_id,strategy_origin,str(price),"RESERVED",str(amount),now,now))
        conn.execute(
            """INSERT INTO reservations
            (reservation_id,idempotency_key,position_id,asset_id,strategy_origin,action_id,pool_id,
             gross_notional,fee_reserve,status,expires_at,created_at,updated_at,
             lifecycle_state,last_transition_at,last_transition_reason,next_action)
            VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
            (reservation_id,idempotency_key,position_id,asset_id,strategy_origin,"INITIAL",
             CapitalPool.INITIAL.value,str(amount),str(fee),ReservationStatus.RESERVED.value,
             now+self.reservation_ttl_seconds,now,now,
             EntryLifecycleState.CAPITAL_RESERVED.value,now,"reserved","DISPATCH_MARKET_BUY"))
        conn.execute(
            """INSERT INTO position_lots
            (lot_id,position_id,asset_id,action_id,pool_id,reservation_id,status,created_at,updated_at)
            VALUES(?,?,?,?,?,?,?,?,?)""",
            (f"{position_id}:INITIAL",position_id,asset_id,"INITIAL",CapitalPool.INITIAL.value,
             reservation_id,"RESERVED",now,now))
        before = self._pool_snapshot(conn, CapitalPool.INITIAL.value)
        new_reserved = Decimal(before["reserved"]) + amount + fee
        conn.execute("UPDATE pools SET reserved=? WHERE pool_id=?",
                     (str(new_reserved), CapitalPool.INITIAL.value))
        after = self._pool_snapshot(conn, CapitalPool.INITIAL.value)
        self._pool_ledger(conn, pool_id=CapitalPool.INITIAL.value, owner_type="reservation",
                          owner_id=reservation_id, transition_type="RESERVE_INITIAL",
                          amount=amount, fee=fee, before=before, after=after,
                          idempotency_key=f"pool-ledger:reserve_initial:{reservation_id}",
                          reservation_id=reservation_id, position_id=position_id,
                          metadata={"asset_id": asset_id, "action_id": "INITIAL"})
        self._event(conn,"POSITION_RESERVED",position_id,{"asset_id":asset_id,
                    "gross_notional":str(amount),"fee_reserve":str(fee)})
        return CapitalAuthorization(reservation_id,idempotency_key,position_id,asset_id,
                                    "INITIAL",CapitalPool.INITIAL,amount,fee)

    def reserve_initial_position(
        self,
        *,
        position_id: str,
        asset_id: str,
        reference_price: Decimal,
        idempotency_key: str,
        strategy_origin: str = "TOP_GAINER",
    ) -> CapitalAuthorization:
        self._assert_paper()
        from .shutdown import is_shutdown_requested
        if is_shutdown_requested():
            raise CapitalDenied("shutdown requested; capital reservation blocked")
        if strategy_origin not in {"TOP_GAINER","TOP_LOSER_REVERSAL"}:
            raise ValueError("strategy_origin must be TOP_GAINER or TOP_LOSER_REVERSAL")
        price=self._positive(reference_price,"reference_price")
        if not all((position_id,asset_id,idempotency_key)):
            raise ValueError("position_id, asset_id and idempotency_key are required")
        with self._connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            try:
                auth=self._reserve_initial_in_tx(conn,position_id=position_id,asset_id=asset_id,
                    price=price,idempotency_key=idempotency_key,strategy_origin=strategy_origin)
                conn.commit()
                return auth
            except Exception:
                conn.rollback()
                raise

    def reserve_initial_scheduled_batch(self, demands: list[dict]) -> dict:
        """Atomic portfolio-wide allocation for new initial positions."""
        self._assert_paper()
        return self.allocate(demands)

    def _reserve_addition_in_tx(self, conn: sqlite3.Connection, *, position_id: str,
                                 action_id: str, gross_notional: Decimal, current_price: Decimal,
                                 idempotency_key: str, action_type: str,
                                 step, pool: CapitalPool, amount: Decimal, price: Decimal,
                                 policy: RecoveryPolicy) -> CapitalAuthorization:
        fee = amount * BUY_FEE_RATE
        now = time.time()
        reservation_id = str(uuid.uuid4())
        if conn.execute("SELECT 1 FROM reservations WHERE idempotency_key=?", (idempotency_key,)).fetchone():
            raise CapitalDenied("duplicate recovery idempotency key")
        pos = conn.execute("SELECT * FROM positions WHERE position_id=?", (position_id,)).fetchone()
        if pos is None or pos["status"] != "OPEN":
            raise CapitalDenied("recovery requires an open position")
        if pos["manual_review_required"]:
            raise CapitalDenied("manual-review position cannot receive recovery capital")
        dd = drawdown(Decimal(pos["reference_price"]), price)
        if dd <= policy.outer_boundary:
            raise CapitalDenied("outer boundary reached; no automatic recovery")
        if dd > step.threshold:
            raise CapitalDenied("drawdown has not reached the approved recovery threshold")
        completed = {row["step_id"] for row in conn.execute(
            "SELECT step_id FROM position_steps WHERE position_id=? AND status IN ('FILLED','ACTIVE','RESOLVED','RECYCLED')",
            (position_id,))}
        # DCA is sequential globally; VCAP is sequential within each shard slot but slots are independent.
        if step.stage == "DCA":
            dca_sequence = [item.step_id for item in policy.steps if item.stage == "DCA"]
            for earlier in dca_sequence[:dca_sequence.index(step.step_id)]:
                if earlier not in completed:
                    raise CapitalDenied("earlier recovery step is not completed")
        else:
            slot = step.step_id.rsplit("_L", 1)[0] if "_L" in step.step_id else step.step_id
            slot_sequence = [item.step_id for item in policy.steps if item.stage != "DCA" and item.step_id.startswith(slot + "_L")]
            for earlier in slot_sequence[:slot_sequence.index(step.step_id)]:
                if earlier not in completed:
                    raise CapitalDenied("earlier recovery step is not completed")
            # All DCA must be completed before VCAP
            for dca in (item.step_id for item in policy.steps if item.stage == "DCA"):
                if dca not in completed:
                    raise CapitalDenied("earlier recovery step is not completed")
        if step.step_id in completed:
            raise CapitalDenied("recovery step already completed")
        # Next-eligible check: for DCA use DCA sequence; for VCAP allow any eligible slot-level per plan rules.
        if step.stage == "DCA":
            dca_steps = [item for item in policy.steps if item.stage == "DCA"]
            next_eligible = next((item.step_id for item in dca_steps if item.step_id not in completed and dd <= item.threshold), None)
            if next_eligible != step.step_id:
                raise CapitalDenied("drawdown does not select this recovery step")
        else:
            # VCAP: this specific step must be eligible by threshold and not already completed.
            if dd > step.threshold:
                raise CapitalDenied("drawdown does not select this recovery step")
        if step.stage != "DCA":
            # Count distinct active VCAP shard slots (max 2 simultaneously active; 4 configured).
            rows = conn.execute(
                "SELECT step_id, status FROM vcap_shards WHERE asset_id=? AND status IN ('RESERVED','SUBMITTED','FILLED','ACTIVE')",
                (pos["asset_id"],)).fetchall()
            active_slots = set()
            for r in rows:
                sid = str(r["step_id"])
                slot = sid.rsplit("_L", 1)[0] if "_L" in sid else sid
                active_slots.add(slot)
            this_slot = step.step_id.rsplit("_L", 1)[0] if "_L" in step.step_id else step.step_id
            if this_slot not in active_slots and len(active_slots) >= policy.max_active_shards:
                raise CapitalDenied("per-asset active shard limit reached")
        ceiling = Decimal(combined_exposure_ceiling(policy)["operative_ceiling"])
        committed = self._asset_outstanding_gross(conn, pos["asset_id"])
        if committed + amount > ceiling:
            raise CapitalDenied("per-asset combined exposure ceiling exceeded")
        if self._available_pool(conn, pool) < amount + fee:
            raise CapitalDenied(f"{pool.value} pool has insufficient available capital")
        conn.execute(
            """INSERT INTO reservations
            (reservation_id,idempotency_key,position_id,asset_id,strategy_origin,action_id,pool_id,
             gross_notional,fee_reserve,status,expires_at,created_at,updated_at,
             lifecycle_state,last_transition_at,last_transition_reason,next_action)
            VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
            (reservation_id,idempotency_key,position_id,pos["asset_id"],pos["strategy_origin"],
             step.step_id,pool.value,str(amount),str(fee),
             ReservationStatus.RESERVED.value,now+self.reservation_ttl_seconds,now,now,
             EntryLifecycleState.CAPITAL_RESERVED.value,now,"reserved","DISPATCH_MARKET_BUY"),
        )
        lot_id=f"{position_id}:{step.step_id}"
        conn.execute(
            """INSERT INTO position_lots
            (lot_id,position_id,asset_id,action_id,pool_id,reservation_id,status,created_at,updated_at)
            VALUES(?,?,?,?,?,?,?,?,?)
            ON CONFLICT(lot_id) DO UPDATE SET
              reservation_id=excluded.reservation_id,
              status=excluded.status,
              updated_at=excluded.updated_at,
              gross_buy_notional=CASE WHEN position_lots.filled_quantity='0' THEN '0' ELSE position_lots.gross_buy_notional END,
              buy_fee_quote=CASE WHEN position_lots.filled_quantity='0' THEN '0' ELSE position_lots.buy_fee_quote END,
              remaining_quantity=CASE WHEN position_lots.filled_quantity='0' THEN '0' ELSE position_lots.remaining_quantity END,
              remaining_cost_basis_quote=CASE WHEN position_lots.filled_quantity='0' THEN '0' ELSE position_lots.remaining_cost_basis_quote END
            """,
            (lot_id,position_id,pos["asset_id"],step.step_id,pool.value,
             reservation_id,"RESERVED",now,now),
        )
        conn.execute(
            """INSERT INTO position_steps(position_id,step_id,action_type,status,reservation_id,drawdown,updated_at)
            VALUES(?,?,?,?,?,?,?)
            ON CONFLICT(position_id,step_id) DO UPDATE SET
              status=excluded.status,
              reservation_id=excluded.reservation_id,
              drawdown=excluded.drawdown,
              updated_at=excluded.updated_at
            """,
            (position_id,step.step_id,step.stage,"RESERVED",reservation_id,str(dd),now),
        )
        if step.stage != "DCA":
            self._ensure_vcap_slots(conn, position_id, pos["asset_id"], now)
            slot_id = step.step_id.rsplit("_L", 1)[0] if "_L" in step.step_id else step.step_id
            conn.execute(
                """INSERT INTO vcap_shards(shard_id,position_id,asset_id,step_id,status,reservation_id,created_at,updated_at)
                VALUES(?,?,?,?,?,?,?,?)
                ON CONFLICT(shard_id) DO UPDATE SET
                  status=excluded.status,
                  reservation_id=excluded.reservation_id,
                  updated_at=excluded.updated_at
                """,
                (lot_id,position_id,pos["asset_id"],step.step_id,
                 ShardStatus.RESERVED.value,reservation_id,now,now),
            )
            try:
                conn.execute(
                    """UPDATE vcap_shard_slots SET status='ACTIVE', active_step_id=?, updated_at=?
                    WHERE position_id=? AND slot_id=?""",
                    (step.step_id, now, position_id, slot_id),
                )
            except Exception as exc:
                if "VCAP_MAX_ACTIVE_SHARDS" in str(exc):
                    raise CapitalDenied("per-asset active shard limit reached (db invariant)") from exc
                raise
        before = self._pool_snapshot(conn, pool.value)
        new_reserved = Decimal(before["reserved"]) + amount + fee
        conn.execute("UPDATE pools SET reserved=? WHERE pool_id=?", (str(new_reserved), pool.value))
        after = self._pool_snapshot(conn, pool.value)
        self._pool_ledger(conn, pool_id=pool.value, owner_type="reservation",
                          owner_id=reservation_id, transition_type="RESERVE_RECOVERY",
                          amount=amount, fee=fee, before=before, after=after,
                          idempotency_key=f"pool-ledger:reserve_recovery:{reservation_id}",
                          reservation_id=reservation_id, position_id=position_id,
                          metadata={"asset_id": pos["asset_id"], "step_id": step.step_id, "stage": step.stage})
        self._event(conn,"RECOVERY_RESERVED",reservation_id,{
            "asset_id":pos["asset_id"],"step_id":step.step_id,"stage":step.stage,
            "gross_notional":str(amount),"fee_reserve":str(fee),"drawdown":str(dd)})
        return CapitalAuthorization(reservation_id,idempotency_key,position_id,pos["asset_id"],
                                step.step_id,pool,amount,fee)

    def reserve_addition(
        self,
        *,
        position_id: str,
        action_id: str,
        gross_notional: Decimal,
        current_price: Decimal,
        idempotency_key: str,
        action_type: str,
        shard_id: str | None = None,
    ) -> CapitalAuthorization:
        """Authorize an approved recovery step from its policy-defined pool."""
        self._assert_paper()
        from .shutdown import is_shutdown_requested
        if is_shutdown_requested():
            raise CapitalDenied("shutdown requested; capital reservation blocked")
        policy=self.recovery_policy
        step=next((item for item in policy.steps if item.step_id==action_id),None) if policy else None
        if policy is None or not policy.enabled or step is None or not policy.ready_for(step.stage):
            raise CapitalDenied("recovery policy is not active with approved amounts for this strategy")
        if action_type!=step.stage:
            raise CapitalDenied("recovery action type does not match the approved step")
        pool=CapitalPool(pool_for_stage(step.stage))
        amount=self._positive(gross_notional,"gross_notional")
        if amount!=step.gross_notional:
            raise CapitalDenied("recovery amount differs from the approved step")
        price=self._positive(current_price,"current_price")
        if not all((position_id,action_id,idempotency_key)):
            raise ValueError("position_id, action_id and idempotency_key are required")
        with self._connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            try:
                auth=self._reserve_addition_in_tx(conn,position_id=position_id,action_id=action_id,
                    gross_notional=amount,current_price=price,idempotency_key=idempotency_key,
                    action_type=action_type,step=step,pool=pool,amount=amount,price=price,policy=policy)
                conn.commit()
                return auth
            except Exception:
                conn.rollback()
                raise

    def _addition_context(self, *, action_id: str, action_type: str,
                          gross_notional: Decimal, current_price: Decimal):
        from .shutdown import is_shutdown_requested
        if is_shutdown_requested():
            raise CapitalDenied("shutdown requested; capital reservation blocked")
        policy=self.recovery_policy
        step=next((item for item in policy.steps if item.step_id==action_id),None) if policy else None
        if policy is None or not policy.enabled or step is None or not policy.ready_for(step.stage):
            raise CapitalDenied("recovery policy is not active with approved amounts for this strategy")
        if action_type!=step.stage:
            raise CapitalDenied("recovery action type does not match the approved step")
        pool=CapitalPool(pool_for_stage(step.stage))
        amount=self._positive(gross_notional,"gross_notional")
        if amount!=step.gross_notional:
            raise CapitalDenied("recovery amount differs from the approved step")
        price=self._positive(current_price,"current_price")
        return step,pool,amount,price,policy

    def allocate(self, demands: list[dict]) -> dict:
        """Unified durable portfolio allocation across all demand types.

        One BEGIN IMMEDIATE transaction reads pool and exposure state, evaluates
        the complete priority-ordered batch, and creates every approved
        reservation. Rejections are recorded in the same transaction. No external
        execution is performed here; the transaction ends before Hummingbot is
        contacted.
        """
        self._assert_paper()
        approved=[]; rejected=[]
        with self._batch_lock:
            with self._connect() as conn:
                conn.execute("BEGIN IMMEDIATE")
                for demand in sorted(demands,key=lambda d:(d.get("priority",9),str(d.get("demand_id")))):
                    demand_id=str(demand.get("demand_id") or "")
                    initial=bool(demand.get("reference_price") is not None and not demand.get("action_id"))
                    try:
                        if initial:
                            if not all((demand.get("position_id"),demand.get("asset_id"),
                                        demand.get("idempotency_key"))):
                                raise ValueError("initial demand is incomplete")
                            auth=self._reserve_initial_in_tx(conn,
                                position_id=str(demand["position_id"]),
                                asset_id=str(demand["asset_id"]),
                                price=self._positive(demand["reference_price"],"reference_price"),
                                idempotency_key=str(demand["idempotency_key"]),
                                strategy_origin=str(demand.get("strategy_origin","TOP_GAINER")))
                        else:
                            step,pool,amount,price,policy=self._addition_context(
                                action_id=str(demand["action_id"]),
                                action_type=str(demand["action_type"]),
                                gross_notional=demand["gross_notional"],
                                current_price=demand["current_price"])
                            auth=self._reserve_addition_in_tx(conn,
                                position_id=str(demand["position_id"]),
                                action_id=str(demand["action_id"]),
                                gross_notional=amount,current_price=price,
                                idempotency_key=str(demand["idempotency_key"]),
                                action_type=str(demand["action_type"]),
                                step=step,pool=pool,amount=amount,price=price,policy=policy)
                        approved.append({"demand_id":demand_id,"authorization_id":auth.authorization_id,
                                         "asset_id":auth.asset_id,"pool":auth.pool.value,
                                         "authorization":auth})
                    except (CapitalDenied,ValueError) as exc:
                        self._event(conn,"CAPITAL_DEMAND_REJECTED",demand_id,{
                            "asset_id":str(demand.get("asset_id") or ""),
                            "action_id":str(demand.get("action_id") or "INITIAL"),
                            "reason":str(exc)[:300]})
                        rejected.append({"demand_id":demand_id,
                                         "asset_id":str(demand.get("asset_id") or ""),
                                         "action_id":str(demand.get("action_id") or "INITIAL"),
                                         "reason":str(exc)[:300]})
                conn.commit()
        return {"approved":approved,"rejected":rejected}

    def reserve_scheduled_batch(self, demands: list[dict]) -> dict:
        """Deprecated compatibility gate; all callers use :meth:`allocate`."""
        self._assert_paper()
        return self.allocate(demands)

    def consume_authorization(
        self, authorization_id: str, *, idempotency_key: str, connector: str
    ) -> CapitalAuthorization:
        self._assert_paper()
        try:
            self.safety.validate_order_boundary(connector, authorization_id)
        except Exception as exc:
            raise CapitalDenied(str(exc)) from exc
        if connector != PAPER_CONNECTOR:
            raise CapitalDenied("only kraken_paper_trade is permitted")
        now = time.time()
        with self._connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            try:
                row = conn.execute("SELECT * FROM reservations WHERE reservation_id=?", (authorization_id,)).fetchone()
                if row is None:
                    raise CapitalDenied("unknown CapitalGovernor authorization")
                if row["idempotency_key"] != idempotency_key:
                    raise CapitalDenied("authorization idempotency key mismatch")
                if row["status"] != ReservationStatus.RESERVED.value:
                    raise CapitalDenied("authorization is not unused")
                if row["expires_at"] < now:
                    raise CapitalDenied("authorization expired")
                attempt = int(row["dispatch_attempt_count"] or 0) + 1
                lc = _guard_entry_lifecycle_transition(row["lifecycle_state"] if "lifecycle_state" in row.keys() else None, EntryLifecycleState.DISPATCH_ATTEMPTED.value)
                conn.execute(
                    """UPDATE reservations SET status=?,updated_at=?,lifecycle_state=?,last_transition_at=?,
                       last_transition_reason=?,dispatch_attempt_count=?,last_dispatch_at=?,next_action=?,failure_reason=''
                       WHERE reservation_id=?""",
                    (ReservationStatus.SUBMITTED.value, now, lc, now,
                     "authorization_consumed_for_dispatch", attempt, now, "AWAIT_DISPATCH_RECEIPT_OR_ORDER_BIND", authorization_id),
                )
                conn.execute(
                    "UPDATE vcap_shards SET status='SUBMITTED',updated_at=? WHERE reservation_id=?",
                    (now,authorization_id),
                )
                conn.execute(
                    "UPDATE position_steps SET status='SUBMITTED',updated_at=? WHERE reservation_id=?",
                    (now,authorization_id),
                )
                self._event(conn,"AUTHORIZATION_CONSUMED",authorization_id,{"connector":connector,"idempotency_key":idempotency_key})
                conn.commit()
            except Exception:
                conn.rollback()
                raise
        return CapitalAuthorization(
            row["reservation_id"],row["idempotency_key"],row["position_id"],row["asset_id"],
            row["action_id"],CapitalPool(row["pool_id"]),Decimal(row["gross_notional"]),Decimal(row["fee_reserve"]),connector
        )


    def issue_dispatch_receipt(
        self,
        authorization_id: str,
        *,
        request_body: dict,
        now: float,
        ttl_seconds: int = 30,
    ):
        """Sign an order only after its matching Governor reservation is submitted."""
        self._assert_paper()
        from .dispatch_receipt import _issue_executor_dispatch_receipt

        if not isinstance(request_body, dict):
            raise CapitalDenied("paper order body must be an object")
        with self._connect() as conn:
            row=conn.execute(
                "SELECT * FROM reservations WHERE reservation_id=?",
                (authorization_id,),
            ).fetchone()
        if row is None or row["status"] != ReservationStatus.SUBMITTED.value:
            raise CapitalDenied("a submitted CapitalGovernor reservation is required to sign an order")
        if request_body.get("account_name") != "master_account":
            raise CapitalDenied("only the master paper account is authorized")
        if request_body.get("connector_name") != PAPER_CONNECTOR:
            raise CapitalDenied("only kraken_paper_trade is authorized")
        if request_body.get("trading_pair") != row["asset_id"]:
            raise CapitalDenied("order market does not match the reserved asset")
        if request_body.get("strategy_origin") != row["strategy_origin"]:
            raise CapitalDenied("order strategy origin does not match the persisted position reservation")
        if request_body.get("strategy_origin") not in {"TOP_GAINER","TOP_LOSER_REVERSAL"}:
            raise CapitalDenied("order strategy origin is unsupported")
        if request_body.get("trade_type") != "BUY" or request_body.get("position_action") != "OPEN":
            raise CapitalDenied("this reservation authorizes only an opening paper buy")
        if request_body.get("order_type") != "MARKET" or request_body.get("price") not in (None, ""):
            raise CapitalDenied("Alpha 2.0 entries and recovery purchases must be MARKET BUY orders without a limit price")
        try:
            base_amount=Decimal(str(request_body.get("amount")))
        except Exception as exc:
            raise CapitalDenied("market-buy base amount must be a decimal value") from exc
        if not base_amount.is_finite() or base_amount <= ZERO:
            raise CapitalDenied("market-buy base amount must be positive")
        try:
            maximum_execution_price=Decimal(str(request_body.get("max_execution_price")))
        except Exception as exc:
            raise CapitalDenied("market-buy maximum execution price must be a decimal value") from exc
        if not maximum_execution_price.is_finite() or maximum_execution_price <= ZERO:
            raise CapitalDenied("market-buy maximum execution price must be positive")
        if base_amount * maximum_execution_price > Decimal(row["gross_notional"]):
            raise CapitalDenied("market-buy quantity at its signed price ceiling exceeds the reserved quote amount")
        # Actual gross plus fee is checked again during fill settlement.
        intent="ENTRY" if row["action_id"] == "INITIAL" else "RECOVERY"
        receipt = _issue_executor_dispatch_receipt(
            request_body=request_body,
            proposal_id=authorization_id,
            intent=intent,
            amount_quote=Decimal(row["gross_notional"]),
            now=now,
            ttl_seconds=ttl_seconds,
            operation="place_trade",
            method="POST",
            path="/trading/orders",
            account_name="master_account",
            connector_name=PAPER_CONNECTOR,
            trading_pair=row["asset_id"],
        )
        with self._connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            try:
                conn.execute(
                    """UPDATE reservations SET dispatch_receipt_id=?,updated_at=?,lifecycle_state=?,
                       last_transition_at=?,last_transition_reason=?,next_action=?,failure_reason=''
                       WHERE reservation_id=? AND status=?""",
                    (str(getattr(receipt, "receipt_id", "") or ""), now, EntryLifecycleState.DISPATCH_ATTEMPTED.value,
                     now, "dispatch_receipt_issued", "AWAIT_EXCHANGE_ORDER_BIND", authorization_id, ReservationStatus.SUBMITTED.value),
                )
                self._event(conn, "DISPATCH_RECEIPT_PERSISTED", authorization_id, {
                    "dispatch_receipt_id": str(getattr(receipt, "receipt_id", "") or ""),
                })
                conn.commit()
            except Exception:
                conn.rollback()
                raise
        return receipt


    def bind_order_id(self, authorization_id: str, *, order_id: str) -> None:
        """Persist the Hummingbot order ID before any fill reconciliation."""
        self._assert_paper()
        if not order_id or not str(order_id).strip():
            raise ValueError("order_id is required")
        now=time.time()
        with self._connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            try:
                row=conn.execute("SELECT status,order_id,lifecycle_state FROM reservations WHERE reservation_id=?",(authorization_id,)).fetchone()
                if row is None or row["status"] != ReservationStatus.SUBMITTED.value:
                    raise CapitalDenied("order ID can only be bound to a submitted authorization")
                if row["order_id"] and row["order_id"] != order_id:
                    raise CapitalDenied("authorization is already bound to a different Hummingbot order")
                other=conn.execute(
                    "SELECT reservation_id FROM reservations WHERE order_id=? AND reservation_id!=?",
                    (order_id, authorization_id),
                ).fetchone()
                if other is not None:
                    raise CapitalDenied("exchange order ID is already bound to a different reservation")
                lc = _guard_entry_lifecycle_transition(row["lifecycle_state"] if "lifecycle_state" in row.keys() else None, EntryLifecycleState.MARKET_BUY_SUBMITTED.value)
                conn.execute(
                    """UPDATE reservations SET order_id=?,updated_at=?,lifecycle_state=?,last_transition_at=?,
                       last_transition_reason=?,last_exchange_status=?,next_action=?,failure_reason=''
                       WHERE reservation_id=?""",
                    (order_id, now, lc, now,
                     "order_id_bound", "SUBMITTED_UNKNOWN_FILL", "RECONCILE_ORDER", authorization_id),
                )
                self._event(conn,"ORDER_ID_BOUND",authorization_id,{"order_id":order_id})
                conn.commit()
            except Exception:
                conn.rollback()
                raise


    def authorize_exit(
        self,
        lot_id: str,
        *,
        quantity: Decimal,
        limit_price: Decimal,
        idempotency_key: str,
    ) -> ExitAuthorization:
        """Authorize the confirmed fixed net take-profit for TOP_GAINER lots only."""
        self._assert_paper()
        from .shutdown import is_shutdown_requested
        if is_shutdown_requested():
            raise CapitalDenied("shutdown requested; exit authorization blocked")
        qty=self._positive(quantity,"quantity")
        price=self._positive(limit_price,"limit_price")
        if not idempotency_key:
            raise ValueError("idempotency_key is required")
        now=time.time()
        authorization_id=str(uuid.uuid4())
        with self._connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            try:
                lot=conn.execute("SELECT * FROM position_lots WHERE lot_id=?",(lot_id,)).fetchone()
                # Confirmed BUY lots are ACTIVE for ordinary entries and FILLED
                # for recovery shards; both may hold remaining quantity and must
                # be exit-eligible. Closed/resolved lots never are.
                if lot is None or lot["status"] not in {"ACTIVE", "FILLED"}:
                    raise CapitalDenied("only a confirmed open lot can receive a take-profit authorization")
                position=conn.execute("SELECT strategy_origin FROM positions WHERE position_id=?",(lot["position_id"],)).fetchone()
                if position is None or position["strategy_origin"] != "TOP_GAINER":
                    raise CapitalDenied("fixed +1.74% net take-profit is reserved for TOP_GAINER; TOP_LOSER_REVERSAL requires DTTP/DTSL")
                remaining=Decimal(lot["remaining_quantity"])
                reserved_exit=Decimal(lot["reserved_exit_quantity"])
                available=remaining-reserved_exit
                if qty>available:
                    raise CapitalDenied("exit quantity exceeds unreserved remaining lot quantity")
                basis=Decimal(lot["remaining_cost_basis_quote"])*qty/remaining
                required_gross=gross_sell_notional_for_net_target(basis)
                minimum_price=required_gross/qty
                if price<minimum_price:
                    raise CapitalDenied("sell limit price does not achieve the +1.74% net take-profit after fees")
                expected_gross=qty*price
                fee_reserve=expected_gross*SELL_FEE_RATE
                conn.execute("UPDATE position_lots SET reserved_exit_quantity=?,updated_at=? WHERE lot_id=?",(str(reserved_exit+qty),now,lot_id))
                conn.execute(
                    """INSERT INTO exit_authorizations
                    (authorization_id,idempotency_key,position_id,asset_id,lot_id,quantity,
                     minimum_price,expected_gross_proceeds,fee_reserve,status,expires_at,created_at,updated_at)
                    VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                    (authorization_id,idempotency_key,lot["position_id"],lot["asset_id"],lot_id,
                     str(qty),str(minimum_price),str(expected_gross),str(fee_reserve),
                     ReservationStatus.RESERVED.value,now+self.reservation_ttl_seconds,now,now),
                )
                self._event(conn,"EXIT_QUANTITY_RESERVED",authorization_id,{"lot_id":lot_id,"quantity":str(qty),"minimum_price":str(minimum_price),"expected_gross_proceeds":str(expected_gross)})
                conn.commit()
            except Exception:
                conn.rollback()
                raise
        return ExitAuthorization(authorization_id,idempotency_key,lot["position_id"],lot["asset_id"],lot_id,qty,minimum_price,expected_gross,fee_reserve)
    def consume_exit_authorization(
        self,
        authorization_id: str,
        *,
        idempotency_key: str,
        connector: str,
    ) -> ExitAuthorization:
        self._assert_paper()
        try:
            self.safety.validate_order_boundary(connector,authorization_id)
        except Exception as exc:
            raise CapitalDenied(str(exc)) from exc
        if connector != PAPER_CONNECTOR:
            raise CapitalDenied("only kraken_paper_trade is permitted")
        now=time.time()
        with self._connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            try:
                row=conn.execute("SELECT e.*,p.strategy_origin FROM exit_authorizations e JOIN positions p ON p.position_id=e.position_id WHERE e.authorization_id=?",(authorization_id,)).fetchone()
                if row is None or row["status"] != ReservationStatus.RESERVED.value:
                    raise CapitalDenied("exit authorization is unknown or already consumed")
                if row["idempotency_key"] != idempotency_key:
                    raise CapitalDenied("exit authorization idempotency key mismatch")
                if row["expires_at"]<now:
                    raise CapitalDenied("exit authorization expired")
                conn.execute("UPDATE exit_authorizations SET status=?,updated_at=? WHERE authorization_id=?",(ReservationStatus.SUBMITTED.value,now,authorization_id))
                self._event(conn,"EXIT_AUTHORIZATION_CONSUMED",authorization_id,{"connector":connector})
                conn.commit()
            except Exception:
                conn.rollback()
                raise
        return ExitAuthorization(
            row["authorization_id"],row["idempotency_key"],row["position_id"],row["asset_id"],
            row["lot_id"],Decimal(row["quantity"]),Decimal(row["minimum_price"]),
            Decimal(row["expected_gross_proceeds"]),Decimal(row["fee_reserve"]),connector,
        )

    def issue_cancel_receipt(
        self,
        authorization_id: str,
        *,
        order_id: str,
        trading_pair: str,
        now: float,
        kind: str = "BUY",
        ttl_seconds: int = 30,
    ):
        """Sign a scoped single-use cancellation receipt for a submitted order."""
        self._assert_paper()
        from .dispatch_receipt import _issue_executor_dispatch_receipt
        table = "reservations" if str(kind).upper() == "BUY" else "exit_authorizations"
        with self._connect() as conn:
            row=conn.execute(
                f"SELECT * FROM {table} WHERE {'reservation_id' if table=='reservations' else 'authorization_id'}=?",
                (authorization_id,)).fetchone()
        if row is None or row["status"] != ReservationStatus.SUBMITTED.value:
            raise CapitalDenied("only a submitted authorization can request cancellation")
        if str(row["order_id"] or "") != str(order_id):
            raise CapitalDenied("cancellation order ID does not match the persisted authorization")
        if str(row["asset_id"]) != str(trading_pair):
            raise CapitalDenied("cancellation market does not match the authorization")
        authorized_quote = (Decimal(row["gross_notional"]) if table == "reservations"
                            else Decimal(row["expected_gross_proceeds"]))
        if authorized_quote <= ZERO:
            raise CapitalDenied("cancellation authorization has no positive quote amount")
        path=f"/trading/master_account/{PAPER_CONNECTOR}/orders/{order_id}/cancel"
        # Each cancellation attempt gets a unique proposal ID. The API receipt
        # ledger is single-use per proposal; reusing the authorization ID would
        # make a retry after a transport failure permanently unreceipted.
        return _issue_executor_dispatch_receipt(
            request_body={}, proposal_id=f"{authorization_id}:cancel:{uuid.uuid4()}",
            intent="CANCEL",
            amount_quote=authorized_quote, now=now, ttl_seconds=ttl_seconds,
            operation="cancel_order", method="POST", path=path,
            account_name="master_account", connector_name=PAPER_CONNECTOR,
            trading_pair=trading_pair, executor_id=order_id)

    def issue_exit_dispatch_receipt(
        self,
        authorization_id: str,
        *,
        request_body: dict,
        now: float,
        ttl_seconds: int=30,
    ):
        self._assert_paper()
        from .dispatch_receipt import _issue_executor_dispatch_receipt
        with self._connect() as conn:
            row=conn.execute("SELECT e.*,p.strategy_origin FROM exit_authorizations e JOIN positions p ON p.position_id=e.position_id WHERE e.authorization_id=?",(authorization_id,)).fetchone()
        if row is None or row["status"] != ReservationStatus.SUBMITTED.value:
            raise CapitalDenied("a submitted CapitalGovernor exit authorization is required")
        if request_body.get("account_name")!="master_account" or request_body.get("connector_name")!=PAPER_CONNECTOR:
            raise CapitalDenied("exit order is restricted to the master Kraken paper account")
        if request_body.get("trading_pair")!=row["asset_id"]:
            raise CapitalDenied("exit market does not match the authorized lot")
        if request_body.get("strategy_origin")!=row["strategy_origin"]:
            raise CapitalDenied("exit strategy origin does not match the persisted position")
        if request_body.get("trade_type")!="SELL" or request_body.get("position_action")!="OPEN":
            raise CapitalDenied("exit authorization requires a Kraken spot SELL order")
        order_type=str(request_body.get("order_type") or "").upper()
        if order_type not in {"MARKET", "LIMIT"}:
            raise CapitalDenied("exit authorization requires a MARKET or LIMIT paper order")
        amount=Decimal(str(request_body.get("amount")))
        if amount != Decimal(row["quantity"]):
            raise CapitalDenied("sell quantity differs from the authorized take-profit")
        # MARKET SELLs carry no resting price; the signed price floor is still
        # enforced against connector-confirmed fill prices at settlement.
        if order_type == "LIMIT":
            price=Decimal(str(request_body.get("price") or "0"))
            if price < Decimal(row["minimum_price"]):
                raise CapitalDenied("limit price differs from the authorized take-profit")
        return _issue_executor_dispatch_receipt(
            request_body=request_body,proposal_id=authorization_id,intent="EXIT",
            amount_quote=Decimal(row["expected_gross_proceeds"]),now=now,
            ttl_seconds=ttl_seconds,operation="place_trade",method="POST",
            path="/trading/orders",account_name="master_account",
            connector_name=PAPER_CONNECTOR,trading_pair=row["asset_id"],
        )

    def bind_exit_order_id(self, authorization_id: str, *, order_id: str) -> None:
        self._assert_paper()
        if not order_id:
            raise ValueError("order_id is required")
        now=time.time()
        with self._connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            try:
                row=conn.execute("SELECT status,order_id FROM exit_authorizations WHERE authorization_id=?",(authorization_id,)).fetchone()
                if row is None or row["status"] != ReservationStatus.SUBMITTED.value:
                    raise CapitalDenied("exit order ID can only bind to a submitted exit authorization")
                if row["order_id"] and row["order_id"]!=order_id:
                    raise CapitalDenied("exit authorization is already bound to another order")
                conn.execute("UPDATE exit_authorizations SET order_id=?,updated_at=? WHERE authorization_id=?",(order_id,now,authorization_id))
                self._event(conn,"EXIT_ORDER_ID_BOUND",authorization_id,{"order_id":order_id})
                conn.commit()
            except Exception:
                conn.rollback()
                raise

    def settle_exit_fill(
        self,
        authorization_id: str,
        *,
        actual_quantity: Decimal,
        average_price: Decimal,
        actual_fee: Decimal,
        order_id: str | None = None,
        trade_id: str | None = None,
        fills: list[dict] | None = None,
        final: bool | None = None,
    ) -> Decimal:
        """Apply cumulative connector-confirmed SELL evidence; credit each trade once."""
        self._assert_paper()
        qty=self._positive(actual_quantity,"actual_quantity")
        price=self._positive(average_price,"average_price")
        if not isinstance(actual_fee,Decimal) or not actual_fee.is_finite() or actual_fee<ZERO:
            raise ValueError("actual_fee must be a finite non-negative Decimal")
        if final is None:
            final = fills is None
        evidence=[]
        if fills is not None:
            for item in fills:
                if not isinstance(item,dict) or not str(item.get("trade_id") or ""):
                    raise CapitalDenied("confirmed sell fill requires a unique trade_id")
                amount=self._positive(Decimal(str(item.get("amount") or 0)),"sell fill amount")
                fill_price=self._positive(Decimal(str(item.get("price") or 0)),"sell fill price")
                fee=Decimal(str(item.get("fee_quote") or 0))
                if not fee.is_finite() or fee<ZERO:
                    raise CapitalDenied("sell fill fee must be finite and non-negative")
                gross=amount*fill_price
                if abs(gross-Decimal(str(item.get("gross_notional") or gross))) > max(Decimal("0.00000001"),gross*Decimal("0.00000001")):
                    raise CapitalDenied("sell fill gross does not match amount times price")
                evidence.append({"trade_id":str(item["trade_id"]),"amount":amount,
                                 "price":fill_price,"fee":fee,"gross":gross,
                                 "sequence":item.get("sequence") or 0})
        else:
            tid=str(trade_id or f"aggregate-exit:{order_id or ''}:{qty}:{price}:{actual_fee}")
            evidence=[{"trade_id":tid,"amount":qty,"price":price,"fee":actual_fee,"gross":qty*price}]
        now=time.time()
        with self._connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            try:
                auth=conn.execute("SELECT e.*,p.strategy_origin FROM exit_authorizations e JOIN positions p ON p.position_id=e.position_id WHERE e.authorization_id=?",(authorization_id,)).fetchone()
                if auth is None:
                    raise CapitalDenied("unknown exit authorization")
                if order_id is not None and auth["order_id"]!=order_id:
                    raise CapitalDenied("Hummingbot exit order ID does not match the persisted authorization")
                if auth["status"] not in {ReservationStatus.SUBMITTED.value,ReservationStatus.SETTLED.value} or not auth["order_id"]:
                    raise CapitalDenied("submitted exit authorization with bound order ID is required")
                lot=conn.execute("SELECT * FROM position_lots WHERE lot_id=?",(auth["lot_id"],)).fetchone()
                if lot is None:
                    raise CapitalDenied("exit lot is missing")
                seen={str(r["trade_id"]) for r in conn.execute(
                    "SELECT trade_id FROM exit_fill_evidence WHERE authorization_id=?",(authorization_id,))}
                new_evidence=[item for item in evidence if item["trade_id"] not in seen]
                if not new_evidence:
                    if final and auth["status"]==ReservationStatus.SUBMITTED.value:
                        conn.execute("UPDATE exit_authorizations SET status=?,updated_at=? WHERE authorization_id=?",
                                     (ReservationStatus.SETTLED.value,now,authorization_id))
                        self._sync_exit_dispatch_for_auth(conn, authorization_id, to_state="SETTLED", reason="final_without_new_evidence")
                        self._event(conn,"AUTHORIZED_EXIT_SETTLED",authorization_id,{
                            "final_without_new_evidence":True,"lot_id":auth["lot_id"]})
                        conn.commit()
                    return Decimal("0")
                prior=conn.execute(
                    "SELECT COALESCE(SUM(quantity),0),COALESCE(SUM(gross_notional),0),COALESCE(SUM(fee_quote),0) "
                    "FROM exit_fill_evidence WHERE authorization_id=?",(authorization_id,)).fetchone()
                prior_qty=self._nonnegative_decimal(prior[0],"prior sell qty")
                prior_gross=self._nonnegative_decimal(prior[1],"prior sell gross")
                prior_fee=self._nonnegative_decimal(prior[2],"prior sell fee")
                new_qty=sum((i["amount"] for i in new_evidence),ZERO)
                new_gross=sum((i["gross"] for i in new_evidence),ZERO)
                new_fee=sum((i["fee"] for i in new_evidence),ZERO)
                cumulative_qty=prior_qty+new_qty
                authorized_qty=Decimal(auth["quantity"])
                expected_gross=Decimal(auth["expected_gross_proceeds"])
                fee_reserve=Decimal(auth["fee_reserve"])
                minimum_price=Decimal(auth["minimum_price"])
                tol_qty=max(Decimal("0.00000001"),authorized_qty*Decimal("0.00000001"))
                tol_gross=max(Decimal("0.01"),expected_gross*Decimal("0.001"))
                if cumulative_qty > authorized_qty + tol_qty:
                    raise CapitalDenied(
                        f"cumulative sell evidence exceeds authorized quantity "
                        f"(qty={cumulative_qty}/{authorized_qty})")
                # expected_gross is the +1.74% net take-profit floor, not a
                # ceiling. A MARKET SELL may fill above it when the market has
                # moved; that is still a confirmed, more profitable fill and
                # must settle. Guard only against implausible proceeds and fees
                # above the signed SELL_FEE_RATE.
                if prior_gross + new_gross > expected_gross * Decimal("1.50"):
                    raise CapitalDenied(
                        f"cumulative sell proceeds are implausibly above the authorized target "
                        f"(gross={prior_gross+new_gross}/{expected_gross})")
                max_fee = max(fee_reserve, (prior_gross + new_gross) * SELL_FEE_RATE)
                if prior_fee + new_fee > max_fee + max(Decimal("0.0001"), fee_reserve * Decimal("0.01")):
                    raise CapitalDenied(
                        f"cumulative sell fee exceeds the signed fee allowance "
                        f"(fee={prior_fee+new_fee}/{max_fee})")
                remaining=Decimal(lot["remaining_quantity"])
                # Allow only floating-point/connector-precision tolerance; never allow
                # a genuinely larger sell than remaining lot quantity.
                qty_tol = max(Decimal("0.00000001"), authorized_qty * Decimal("0.00000001"))
                if new_qty > remaining + qty_tol or remaining <= ZERO:
                    raise CapitalDenied("sell quantity exceeds remaining position quantity")
                if new_qty > remaining:
                    # Float-precision noise only (within tol) — clamp to remaining so
                    # accounting stays exact; this is not a real overfill.
                    new_qty = remaining
                allocated_basis=Decimal(lot["remaining_cost_basis_quote"])*new_qty/remaining
                shortfall = ZERO
                for item in new_evidence:
                    fee_tolerance = max(Decimal("0.000001"), item["gross"] * Decimal("0.000001"))
                    if item["fee"] > item["gross"] * SELL_FEE_RATE + fee_tolerance:
                        raise CapitalDenied("sell fee exceeds the signed fee allowance; net take-profit cannot be proven")
                    # A genuine connector fill below the signed target must still
                    # settle. It is reported as an execution shortfall, never as
                    # the intended +1.74% net result.
                    prorated_expected = expected_gross * item["amount"] / authorized_qty if authorized_qty > ZERO else ZERO
                    expected_net = prorated_expected - item["gross"] * SELL_FEE_RATE
                    actual_net = item["gross"] - item["fee"]
                    if actual_net < expected_net:
                        shortfall += expected_net - actual_net
                remaining_qty=remaining-new_qty
                remaining_basis=Decimal(lot["remaining_cost_basis_quote"])-allocated_basis
                net=new_gross-new_fee
                realized=net-allocated_basis
                # Only connector-generated residuals at or below one exchange
                # amount quantum are non-executable dust. They are recorded
                # explicitly and never treated as a manufactured fill.
                dust = ZERO
                if ZERO < remaining_qty <= DUST_QUANTUM and new_qty > ZERO:
                    dust = remaining_qty
                    remaining_qty = ZERO
                    remaining_basis = ZERO
                lot_status="RESOLVED" if remaining_qty==ZERO else "ACTIVE"
                reserved_exit=max(ZERO,Decimal(lot["reserved_exit_quantity"])-new_qty)
                prior_dust=self._nonnegative_decimal(lot["dust_quantity"],"lot dust quantity")
                conn.execute(
                    """UPDATE position_lots SET status=?,reserved_exit_quantity=?,remaining_quantity=?,
                    remaining_cost_basis_quote=?,gross_sell_proceeds=?,sell_fee_quote=?,realized_pnl_quote=?,dust_quantity=?,updated_at=?
                    WHERE lot_id=?""",
                    (lot_status,str(reserved_exit),str(remaining_qty),str(remaining_basis),
                     str(Decimal(lot["gross_sell_proceeds"])+new_gross),
                     str(Decimal(lot["sell_fee_quote"])+new_fee),
                     str(Decimal(lot["realized_pnl_quote"])+realized),str(prior_dust+dust),now,auth["lot_id"]))
                pool=CapitalPool(lot["pool_id"])
                before = self._pool_snapshot(conn, pool.value)
                new_recovered = Decimal(before["recovered"]) + net
                conn.execute("UPDATE pools SET recovered=? WHERE pool_id=?",(str(new_recovered), pool.value))
                after = self._pool_snapshot(conn, pool.value)
                self._pool_ledger(conn, pool_id=pool.value, owner_type="exit_authorization",
                                  owner_id=authorization_id, transition_type="SETTLE_EXIT_FILL",
                                  amount=new_gross, fee=new_fee, before=before, after=after,
                                  idempotency_key=f"pool-ledger:settle_exit:{authorization_id}:{cumulative_qty}:{prior_gross+new_gross}:{prior_fee+new_fee}:{int(bool(final))}",
                                  reservation_id=None, position_id=lot["position_id"], order_id=auth["order_id"],
                                  lot_id=auth["lot_id"], metadata={"net": str(net), "realized": str(realized)})
                for item in new_evidence:
                    conn.execute(
                        """INSERT INTO exit_fill_evidence(evidence_id,authorization_id,trade_id,quantity,price,
                        fee_quote,gross_notional,recorded_at) VALUES(?,?,?,?,?,?,?,?)""",
                        (str(uuid.uuid4()),authorization_id,item["trade_id"],str(item["amount"]),
                         str(item["price"]),str(item["fee"]),str(item["gross"]),now))
                    self._event(conn,"EXIT_FILL_EVIDENCE_RECORDED",authorization_id,{
                        "trade_id":item["trade_id"],"gross_proceeds":str(item["gross"]),
                        "fee_quote":str(item["fee"]),"quantity":str(item["amount"])})
                if dust > ZERO:
                    self._event(conn,"NON_EXECUTABLE_DUST_RESOLVED",authorization_id,{
                        "lot_id":auth["lot_id"],"dust_quantity":str(dust),
                        "connector_amount_quantum":str(DUST_QUANTUM),
                        "reported_remaining_quantity":str(remaining+dust-new_qty),
                        "rationale":"residual at or below connector amount quantum cannot be submitted as a SELL"})
                complete=bool(final) or cumulative_qty>=authorized_qty-max(Decimal("0.00000001"),authorized_qty*Decimal("0.00000001"))
                status=ReservationStatus.SETTLED.value if complete else ReservationStatus.SUBMITTED.value
                prior_shortfall=int(auth["shortfall_reported"]) if "shortfall_reported" in auth.keys() else 0
                conn.execute(
                    """UPDATE exit_authorizations SET status=?,actual_quantity=?,actual_gross=?,actual_fee=?,shortfall_reported=?,updated_at=?
                    WHERE authorization_id=?""",
                    (status,str(cumulative_qty),str(prior_gross+new_gross),str(prior_fee+new_fee),
                     1 if (shortfall > ZERO or prior_shortfall) else 0,now,authorization_id))
                if shortfall > ZERO:
                    self._event(conn,"EXECUTION_SHORTFALL",authorization_id,{
                        "lot_id":auth["lot_id"],"shortfall_quote":str(shortfall),
                        "expected_minimum_price":str(minimum_price),
                        "connector_trade_ids":[i["trade_id"] for i in new_evidence],
                        "settled":True,"needs_review":True,
                        "rationale":"connector-confirmed fill settled below signed net take-profit floor"})
                if lot_status=="RESOLVED":
                    shard=conn.execute("SELECT shard_id FROM vcap_shards WHERE shard_id=?",(auth["lot_id"],)).fetchone()
                    if shard is not None:
                        conn.execute("UPDATE vcap_shards SET status='RECYCLED',updated_at=? WHERE shard_id=?",(now,auth["lot_id"]))
                        conn.execute("UPDATE position_steps SET status='RECYCLED',updated_at=? WHERE position_id=? AND step_id=?",
                                     (now,lot["position_id"],lot["action_id"]))
                        step_id = str(lot["action_id"] or "")
                        if "_L" in step_id and step_id.startswith("VCAP_S"):
                            slot_id = step_id.rsplit("_L", 1)[0]
                            in_flight = conn.execute(
                                "SELECT 1 FROM vcap_shards WHERE position_id=? AND step_id LIKE ? AND status IN ('RESERVED','SUBMITTED','FILLED','ACTIVE') LIMIT 1",
                                (lot["position_id"], f"{slot_id}_L%"),
                            ).fetchone()
                            if in_flight is None:
                                conn.execute(
                                    "UPDATE vcap_shard_slots SET status='WAITING', active_step_id=NULL, updated_at=? WHERE position_id=? AND slot_id=?",
                                    (now, lot["position_id"], slot_id),
                                )
                        self._event(conn,"VCAP_SHARD_RECYCLED",auth["lot_id"],{"reusable_capital_credited":str(net)})
                exit_state = "SETTLED" if complete else "PARTIALLY_FILLED"
                self._sync_exit_dispatch_for_auth(conn, authorization_id, to_state=exit_state, reason="exit_fill_settled",
                                                  metadata={"gross_notional": str(prior_gross+new_gross), "fee_quote": str(prior_fee+new_fee), "net_pnl_quote": str(realized)})
                if complete:
                    self._event(conn,"AUTHORIZED_EXIT_SETTLED",authorization_id,{
                        "lot_id":auth["lot_id"],"quantity":str(cumulative_qty),
                        "gross_proceeds":str(prior_gross+new_gross),"sell_fee_quote":str(prior_fee+new_fee),
                        "net_proceeds_credited":str(net),"realized_pnl_quote":str(realized),
                        "remaining_quantity":str(remaining_qty),"cumulative":True})
                conn.commit()
                return realized
            except Exception:
                conn.rollback()
                raise

    def backfill_exit_evidence(self, authorization_id: str, *, fills: list[dict],
                               source: str = "historical_connector_backfill") -> dict:
        """Insert missing connector evidence for an ALREADY SETTLED exit.

        Monetary columns are never touched. This is idempotent by trade ID and
        refuses any authorization that is not already settled or whose trade
        evidence is incomplete.
        """
        self._assert_paper()
        if not fills:
            raise CapitalDenied("backfill requires connector trade evidence")
        now=time.time()
        with self._connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            try:
                auth=conn.execute("SELECT * FROM exit_authorizations WHERE authorization_id=?",
                                  (authorization_id,)).fetchone()
                if auth is None or auth["status"] != ReservationStatus.SETTLED.value:
                    raise CapitalDenied("only an already-settled exit can receive evidence backfill")
                inserted=[]
                for item in fills:
                    tid=str(item.get("trade_id") or "").strip()
                    if not tid:
                        raise CapitalDenied("backfill trade evidence requires a trade ID")
                    amount=self._positive(Decimal(str(item.get("amount") or 0)),"backfill amount")
                    price=self._positive(Decimal(str(item.get("price") or 0)),"backfill price")
                    fee=Decimal(str(item.get("fee_quote") or 0))
                    if not fee.is_finite() or fee < ZERO:
                        raise CapitalDenied("backfill fee must be finite and non-negative")
                    exists=conn.execute(
                        "SELECT 1 FROM exit_fill_evidence WHERE authorization_id=? AND trade_id=?",
                        (authorization_id,tid)).fetchone()
                    if exists:
                        continue
                    conn.execute(
                        """INSERT INTO exit_fill_evidence(evidence_id,authorization_id,trade_id,quantity,price,
                        fee_quote,gross_notional,recorded_at) VALUES(?,?,?,?,?,?,?,?)""",
                        (str(uuid.uuid4()),authorization_id,tid,str(amount),str(price),str(fee),
                         str(amount*price),now))
                    inserted.append(tid)
                if inserted:
                    self._event(conn,"EXIT_EVIDENCE_BACKFILLED",authorization_id,{
                        "trade_ids":inserted,"source":source,
                        "monetary_changes":0,"provenance":"immutable_connector_trade_evidence"})
                conn.commit()
                return {"inserted":inserted,"monetary_changes":0}
            except Exception:
                conn.rollback()
                raise

    def release_exit_authorization(self,authorization_id: str,*,confirmed_no_fill: bool=False) -> None:
        self._assert_paper()
        now=time.time()
        with self._connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            try:
                auth=conn.execute("SELECT e.*,p.strategy_origin FROM exit_authorizations e JOIN positions p ON p.position_id=e.position_id WHERE e.authorization_id=?",(authorization_id,)).fetchone()
                if auth is None or auth["status"] not in {ReservationStatus.RESERVED.value,ReservationStatus.SUBMITTED.value}:
                    raise CapitalDenied("exit authorization is not releasable")
                if auth["status"]==ReservationStatus.SUBMITTED.value and not confirmed_no_fill:
                    raise CapitalDenied("submitted exit order must be confirmed unfilled/cancelled before release")
                lot=conn.execute("SELECT reserved_exit_quantity FROM position_lots WHERE lot_id=?",(auth["lot_id"],)).fetchone()
                new_reserved=Decimal(lot["reserved_exit_quantity"])-Decimal(auth["quantity"])
                conn.execute("UPDATE position_lots SET reserved_exit_quantity=?,updated_at=? WHERE lot_id=?",(str(new_reserved),now,auth["lot_id"]))
                conn.execute("UPDATE exit_authorizations SET status=?,updated_at=? WHERE authorization_id=?",(ReservationStatus.RELEASED.value,now,authorization_id))
                self._event(conn,"EXIT_AUTHORIZATION_RELEASED",authorization_id,{"confirmed_no_fill":confirmed_no_fill})
                conn.commit()
            except Exception:
                conn.rollback()
                raise

    def release_exit_remainder(self, authorization_id: str, *, confirmed_no_fill: bool = True) -> Decimal:
        """Release only the still-unfilled portion of a submitted exit order.

        Connector-confirmed partial fills have already reduced the lot's
        reserved exit quantity and been credited by ``settle_exit_fill``. This
        method releases exactly the remainder so a replacement order can be
        authorized without double-counting exposure.
        """
        self._assert_paper()
        if not confirmed_no_fill:
            raise CapitalDenied("exit remainder requires confirmed no-fill/cancelled evidence")
        now = time.time()
        with self._connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            try:
                auth = conn.execute(
                    "SELECT * FROM exit_authorizations WHERE authorization_id=?", (authorization_id,)
                ).fetchone()
                if auth is None or auth["status"] != ReservationStatus.SUBMITTED.value or not auth["order_id"]:
                    raise CapitalDenied("submitted exit authorization with bound order ID is required")
                authorized = self._nonnegative_decimal(auth["quantity"], "authorized exit quantity")
                settled = self._nonnegative_decimal(auth["actual_quantity"] or 0, "settled exit quantity")
                remainder = max(ZERO, authorized - settled)
                lot = conn.execute(
                    "SELECT reserved_exit_quantity FROM position_lots WHERE lot_id=?", (auth["lot_id"],)
                ).fetchone()
                if lot is None:
                    raise CapitalDenied("exit lot is missing")
                reserved = self._nonnegative_decimal(lot["reserved_exit_quantity"], "reserved exit quantity")
                new_reserved = max(ZERO, reserved - remainder)
                conn.execute(
                    "UPDATE position_lots SET reserved_exit_quantity=?,updated_at=? WHERE lot_id=?",
                    (str(new_reserved), now, auth["lot_id"]),
                )
                conn.execute(
                    "UPDATE exit_authorizations SET status=?,updated_at=? WHERE authorization_id=?",
                    (ReservationStatus.RELEASED.value, now, authorization_id),
                )
                self._event(conn, "EXIT_REMAINDER_RELEASED", authorization_id, {
                    "lot_id": auth["lot_id"], "order_id": auth["order_id"],
                    "authorized_quantity": str(authorized), "settled_quantity": str(settled),
                    "released_remainder": str(remainder), "confirmed_no_fill": True,
                })
                conn.commit()
                return remainder
            except Exception:
                conn.rollback()
                raise

    def settle_fill(
        self,
        authorization_id: str,
        *,
        actual_gross_notional: Decimal,
        actual_fee: Decimal,
        actual_quantity: Decimal,
        average_price: Decimal,
        order_id: str | None = None,
        trade_id: str | None = None,
        fills: list[dict] | None = None,
        final: bool | None = None,
    ) -> None:
        """Apply cumulative connector-confirmed fill evidence idempotently."""
        self._assert_paper()
        actual=self._positive(actual_gross_notional,"actual_gross_notional")
        quantity=self._positive(actual_quantity,"actual_quantity")
        price=self._positive(average_price,"average_price")
        if not isinstance(actual_fee,Decimal) or not actual_fee.is_finite() or actual_fee < ZERO:
            raise ValueError("actual_fee must be a finite non-negative Decimal")
        if abs(quantity*price-actual) > max(Decimal("0.00000001"),actual*Decimal("0.00000001")):
            raise CapitalDenied("fill quantity and average price do not reconcile to gross notional")
        evidence = []
        if final is None:
            final = fills is None
        if fills is not None:
            for item in fills:
                if not isinstance(item, dict) or not str(item.get("trade_id") or ""):
                    raise CapitalDenied("confirmed fill requires a unique trade_id")
                amount=self._positive(Decimal(str(item.get("amount") or 0)),"fill amount")
                fill_price=self._positive(Decimal(str(item.get("price") or 0)),"fill price")
                fee=Decimal(str(item.get("fee_quote") or 0))
                if not fee.is_finite() or fee < ZERO:
                    raise CapitalDenied("fill fee must be finite and non-negative")
                gross=amount*fill_price
                if abs(gross-Decimal(str(item.get("gross_notional") or gross))) > max(Decimal("0.00000001"),gross*Decimal("0.00000001")):
                    raise CapitalDenied("fill gross does not match amount times price")
                evidence.append({"trade_id":str(item["trade_id"]),"amount":amount,
                                 "price":fill_price,"fee":fee,"gross":gross})
        else:
            tid = str(trade_id or f"aggregate:{order_id or ''}:{actual}:{actual_fee}:{quantity}")
            evidence=[{"trade_id":tid,"amount":quantity,"price":price,"fee":actual_fee,"gross":actual}]
        now=time.time()
        with self._connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            try:
                row=conn.execute("SELECT * FROM reservations WHERE reservation_id=?",(authorization_id,)).fetchone()
                if row is None:
                    raise CapitalDenied("unknown CapitalGovernor authorization")
                if order_id is not None and row["order_id"] != order_id:
                    raise CapitalDenied("Hummingbot order ID does not match the persisted authorization")
                if row["status"] not in {ReservationStatus.SUBMITTED.value, ReservationStatus.SETTLED.value}:
                    raise CapitalDenied("only a submitted or partially settled authorization can receive fill evidence")
                if not row["order_id"]:
                    raise CapitalDenied("Hummingbot order ID must be persisted before fill settlement")
                seen={str(r["trade_id"]) for r in conn.execute(
                    "SELECT trade_id FROM fill_evidence WHERE authorization_id=?",(authorization_id,))}
                new_evidence=[item for item in evidence if item["trade_id"] not in seen]
                if not new_evidence:
                    if final and row["status"] == ReservationStatus.SUBMITTED.value:
                        prior=conn.execute(
                            "SELECT COALESCE(SUM(gross_notional),0),COALESCE(SUM(fee_quote),0),COALESCE(SUM(quantity),0) "
                            "FROM fill_evidence WHERE authorization_id=?",(authorization_id,)).fetchone()
                        prior_gross=self._nonnegative_decimal(prior[0],"prior gross")
                        prior_fee=self._nonnegative_decimal(prior[1],"prior fee")
                        prior_qty=self._nonnegative_decimal(prior[2],"prior quantity")
                        reserved_gross=self._nonnegative_decimal(row["gross_notional"],"gross_notional")
                        fee_reserve=self._nonnegative_decimal(row["fee_reserve"],"fee_reserve")
                        unfilled_gross=reserved_gross-prior_gross
                        unfilled_fee=fee_reserve-prior_fee
                        if unfilled_gross < ZERO or unfilled_fee < ZERO:
                            raise CapitalDenied("cumulative fill exceeds authorized reserve")
                        pool=CapitalPool(row["pool_id"])
                        # The full reservation was already released from `reserved`
                        # when the first fill was recorded; do not subtract again.
                        lotrow=conn.execute("SELECT remaining_quantity FROM position_lots WHERE reservation_id=?",(authorization_id,)).fetchone()
                        rem=Decimal(lotrow["remaining_quantity"]) if lotrow and lotrow["remaining_quantity"] is not None else ZERO
                        lc=EntryLifecycleState.OPEN_POSITION.value if rem > ZERO else EntryLifecycleState.FILL_RECONCILED.value
                        lc=_guard_entry_lifecycle_transition(row["lifecycle_state"] if "lifecycle_state" in row.keys() else None, lc)
                        conn.execute(
                            """UPDATE reservations SET status=?,updated_at=?,lifecycle_state=?,last_transition_at=?,
                               last_transition_reason=?,last_reconciliation_at=?,last_exchange_status=?,next_action=?,failure_reason=''
                               WHERE reservation_id=?""",
                            (ReservationStatus.SETTLED.value,now,lc,now,"fill_reconciled",now,"FILLED","NONE",authorization_id))
                        self._event(conn,"FILL_SETTLED",authorization_id,{
                            "actual_gross_notional":str(prior_gross),"actual_fee":str(prior_fee),
                            "actual_quantity":str(prior_qty),"pool":pool.value,"cumulative":True,
                            "final_without_new_evidence":True})
                        conn.commit()
                    return
                new_gross=sum((item["gross"] for item in new_evidence),ZERO)
                new_fee=sum((item["fee"] for item in new_evidence),ZERO)
                new_qty=sum((item["amount"] for item in new_evidence),ZERO)
                prior=conn.execute(
                    "SELECT COALESCE(SUM(gross_notional),0),COALESCE(SUM(fee_quote),0),COALESCE(SUM(quantity),0) "
                    "FROM fill_evidence WHERE authorization_id=?",(authorization_id,)).fetchone()
                prior_gross=self._nonnegative_decimal(prior[0],"prior gross")
                prior_fee=self._nonnegative_decimal(prior[1],"prior fee")
                prior_qty=self._nonnegative_decimal(prior[2],"prior quantity")
                cumulative_gross=prior_gross+new_gross
                cumulative_fee=prior_fee+new_fee
                cumulative_qty=prior_qty+new_qty
                reserved_gross=self._nonnegative_decimal(row["gross_notional"],"gross_notional")
                fee_reserve=self._nonnegative_decimal(row["fee_reserve"],"fee_reserve")
                if cumulative_gross>reserved_gross or cumulative_fee>fee_reserve:
                    raise CapitalDenied("cumulative fill exceeds authorized gross or fee reserve")
                first = prior_gross == ZERO and prior_fee == ZERO and prior_qty == ZERO
                pool=CapitalPool(row["pool_id"])
                before = self._pool_snapshot(conn, pool.value)
                new_reserved=Decimal(before["reserved"])
                if first:
                    new_reserved-=reserved_gross+fee_reserve
                if final:
                    unfilled_gross = reserved_gross - cumulative_gross
                    unfilled_fee = fee_reserve - cumulative_fee
                    if unfilled_gross < ZERO or unfilled_fee < ZERO:
                        raise CapitalDenied("cumulative fill exceeds authorized reserve")
                    # The unused reservation is released by the first-settlement
                    # decrement above; it is never re-added to `reserved`.
                new_spent=Decimal(before["spent"])+new_gross+new_fee
                if new_reserved < ZERO:
                    raise CapitalDenied("pool reservation accounting inconsistency")
                conn.execute("UPDATE pools SET reserved=?,spent=? WHERE pool_id=?",
                             (str(new_reserved),str(new_spent),pool.value))
                after = self._pool_snapshot(conn, pool.value)
                self._pool_ledger(conn, pool_id=pool.value, owner_type="reservation",
                                  owner_id=authorization_id, transition_type="SETTLE_FILL",
                                  amount=new_gross, fee=new_fee, before=before, after=after,
                                  idempotency_key=f"pool-ledger:settle_fill:{authorization_id}:{cumulative_gross}:{cumulative_fee}:{cumulative_qty}:{int(bool(final))}",
                                  reservation_id=authorization_id, position_id=row["position_id"],
                                  order_id=row["order_id"], metadata={"first": first, "final": bool(final)})
                position=conn.execute("SELECT gross_committed,status FROM positions WHERE position_id=?",
                                      (row["position_id"],)).fetchone()
                committed=Decimal(position["gross_committed"])
                committed = committed - reserved_gross + cumulative_gross if first else committed + new_gross
                late_closed_fill = str(position["status"]) in {"CLOSED", "CANCELLED"}
                if late_closed_fill:
                    new_position_status = str(position["status"])
                elif str(row["action_id"]) == "INITIAL":
                    new_position_status = "OPEN"
                else:
                    new_position_status = str(position["status"])
                conn.execute("UPDATE positions SET gross_committed=?,status=?,updated_at=? WHERE position_id=?",
                             (str(committed),new_position_status,now,row["position_id"]))
                if late_closed_fill:
                    conn.execute(
                        """UPDATE positions SET manual_review_required=1,
                           manual_review_reason=?, manual_review_at=?, updated_at=? WHERE position_id=?""",
                        (f"late_confirmed_fill_on_{str(position['status']).lower()}_position:{row['action_id']}", now, now, row["position_id"]))
                lot=conn.execute("SELECT * FROM position_lots WHERE reservation_id=?",(authorization_id,)).fetchone()
                if lot is None:
                    raise CapitalDenied("independent position lot is missing for this reservation")
                lot_gross=Decimal(lot["gross_buy_notional"])+new_gross
                lot_fee=Decimal(lot["buy_fee_quote"])+new_fee
                lot_qty=Decimal(lot["filled_quantity"])+new_qty
                basis=lot_gross+lot_fee
                late_closed_fill = str(new_position_status) in {"CLOSED", "CANCELLED"}
                lot_status = "FILLED" if (str(row["action_id"]).startswith("VCAP_") or late_closed_fill) else "ACTIVE"
                conn.execute(
                    """UPDATE position_lots SET status=?,gross_buy_notional=?,buy_fee_quote=?,
                    filled_quantity=?,remaining_quantity=?,remaining_cost_basis_quote=?,updated_at=?
                    WHERE reservation_id=?""",
                    (lot_status,str(lot_gross),str(lot_fee),str(lot_qty),str(lot_qty),str(basis),now,authorization_id))
                complete = bool(final) or cumulative_gross >= reserved_gross - max(Decimal("0.00000001"),reserved_gross*Decimal("0.00000001"))
                status = ReservationStatus.SETTLED.value if complete else ReservationStatus.SUBMITTED.value
                if late_closed_fill:
                    lc = EntryLifecycleState.BLOCKED.value
                    next_action = "MANUAL_REVIEW_LATE_FILL_ON_CLOSED_POSITION"
                    transition_reason = "late_fill_on_closed_position"
                    exchange_status = "FILLED_LATE_ON_CLOSED_POSITION" if complete else "PARTIALLY_FILLED_LATE_ON_CLOSED_POSITION"
                elif complete:
                    lc = EntryLifecycleState.OPEN_POSITION.value if lot_qty > ZERO else EntryLifecycleState.FILL_RECONCILED.value
                    next_action = "NONE"
                    transition_reason = "fill_reconciled"
                    exchange_status = "FILLED"
                else:
                    lc = EntryLifecycleState.PARTIALLY_FILLED.value
                    next_action = "RECONCILE_REMAINING_FILL"
                    transition_reason = "partial_fill_reconciled"
                    exchange_status = "PARTIALLY_FILLED"
                lc = _guard_entry_lifecycle_transition(row["lifecycle_state"] if "lifecycle_state" in row.keys() else None, lc)
                conn.execute(
                    """UPDATE reservations SET status=?,actual_gross=?,actual_fee=?,updated_at=?,lifecycle_state=?,
                       last_transition_at=?,last_transition_reason=?,last_reconciliation_at=?,last_exchange_status=?,
                       next_action=?,failure_reason=?
                       WHERE reservation_id=?""",
                    (status,str(cumulative_gross),str(cumulative_fee),now,lc,now,
                     transition_reason,now,
                     exchange_status,next_action,
                     "late confirmed fill on closed position requires manual review" if late_closed_fill else "",
                     authorization_id))
                for item in new_evidence:
                    conn.execute(
                        """INSERT INTO fill_evidence(evidence_id,authorization_id,trade_id,quantity,price,
                        fee_quote,gross_notional,recorded_at) VALUES(?,?,?,?,?,?,?,?)""",
                        (str(uuid.uuid4()),authorization_id,item["trade_id"],str(item["amount"]),
                         str(item["price"]),str(item["fee"]),str(item["gross"]),now))
                    self._event(conn,"FILL_EVIDENCE_RECORDED",authorization_id,{
                        "trade_id":item["trade_id"],"gross_notional":str(item["gross"]),
                        "fee_quote":str(item["fee"]),"quantity":str(item["amount"])})
                dispatch_state = "FILLED" if complete else "PARTIALLY_FILLED"
                if late_closed_fill and not complete:
                    self._event(conn,"LATE_FILL_ON_CLOSED_POSITION",authorization_id,{
                        "position_id": row["position_id"],
                        "asset_id": row["asset_id"],
                        "action_id": row["action_id"],
                        "actual_gross_notional":str(cumulative_gross),"actual_fee":str(cumulative_fee),
                        "actual_quantity":str(cumulative_qty),
                        "position_status": str(new_position_status),
                        "manual_review": True,
                        "partial": True})
                self._sync_recovery_dispatch_for_reservation(
                    conn, authorization_id, status=dispatch_state,
                    reason=("late_fill_on_closed_position" if late_closed_fill else ("fill_settled" if complete else "partial_fill_settled")),
                    metadata={"cumulative_filled_qty": str(cumulative_qty),
                              "cumulative_filled_gross": str(cumulative_gross),
                              "cumulative_filled_fee": str(cumulative_fee),
                              "complete": bool(complete),
                              "late_closed_fill": bool(late_closed_fill)})
                if complete:
                    conn.execute("UPDATE vcap_shards SET status='FILLED',updated_at=? WHERE reservation_id=?",
                                 (now,authorization_id))
                    conn.execute("UPDATE position_steps SET status='FILLED',updated_at=? WHERE reservation_id=?",
                                 (now,authorization_id))
                    if late_closed_fill:
                        self._event(conn,"LATE_FILL_ON_CLOSED_POSITION",authorization_id,{
                            "position_id": row["position_id"],
                            "asset_id": row["asset_id"],
                            "action_id": row["action_id"],
                            "actual_gross_notional":str(cumulative_gross),"actual_fee":str(cumulative_fee),
                            "actual_quantity":str(cumulative_qty),
                            "position_status": str(new_position_status),
                            "manual_review": True})
                    self._event(conn,"FILL_SETTLED",authorization_id,{
                        "actual_gross_notional":str(cumulative_gross),"actual_fee":str(cumulative_fee),
                        "actual_quantity":str(cumulative_qty),"average_price":str(cumulative_gross/cumulative_qty),
                        "pool":pool.value,"cumulative":True})
                conn.commit()
            except Exception:
                conn.rollback()
                raise

    def activate_vcap_shard(self, shard_id: str) -> None:
        self._assert_paper()
        """Move a reconciled filled shard into the active position lifecycle."""
        now=time.time()
        with self._connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            try:
                row=conn.execute("SELECT status, shard_id FROM vcap_shards WHERE shard_id=?",(shard_id,)).fetchone()
                if row is None:
                    # Accept step_id form (e.g. VCAP_S1_L1) by resolving unique FILLED/ACTIVE shard.
                    row=conn.execute("SELECT status, shard_id FROM vcap_shards WHERE step_id=? ORDER BY updated_at DESC LIMIT 1",(shard_id,)).fetchone()
                if row is None:
                    raise CapitalDenied("unknown VCAP shard")
                shard_id = str(row["shard_id"])
                if row["status"] == "ACTIVE":
                    conn.commit()
                    return
                if row["status"] != "FILLED":
                    raise CapitalDenied("only a filled shard can become active")
                conn.execute("UPDATE vcap_shards SET status='ACTIVE',updated_at=? WHERE shard_id=?",(now,shard_id))
                conn.execute("UPDATE position_steps SET status='ACTIVE',updated_at=? WHERE reservation_id=(SELECT reservation_id FROM vcap_shards WHERE shard_id=?)",(now,shard_id))
                conn.execute("UPDATE position_lots SET status='ACTIVE',updated_at=? WHERE lot_id=?",(now,shard_id))
                self._event(conn,"VCAP_SHARD_ACTIVATED",shard_id,{"status":"ACTIVE"})
                conn.commit()
            except Exception:
                conn.rollback()
                raise


    def resolve_vcap_shard(self, shard_id: str) -> None:
        """Verify a VCAP slot was released by a fully reconciled sell fill."""
        self._assert_paper()
        with self._connect() as conn:
            row=conn.execute(
                """SELECT s.status,l.remaining_quantity
                FROM vcap_shards s JOIN position_lots l ON l.lot_id=s.shard_id
                WHERE s.shard_id=?""",
                (shard_id,),
            ).fetchone()
        if row is None or row["status"] != "RECYCLED" or Decimal(row["remaining_quantity"]) != ZERO:
            raise CapitalDenied("VCAP shard can only be recycled after its fully reconciled exit")

    def release_unfilled_reservation(self, authorization_id: str, *, confirmed_no_fill: bool = False,
                                     confirmed_unfilled_quantity: Decimal | None = None,
                                     cancellation_id: str | None = None) -> None:
        self._assert_paper()
        now=time.time()
        with self._connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            try:
                row=conn.execute("SELECT * FROM reservations WHERE reservation_id=?",(authorization_id,)).fetchone()
                if row is None:
                    raise CapitalDenied("reservation is not releasable")
                if row["status"] == ReservationStatus.RELEASED.value:
                    return
                if row["status"] not in {ReservationStatus.RESERVED.value,ReservationStatus.SUBMITTED.value}:
                    raise CapitalDenied("reservation is not releasable")
                if row["status"] == ReservationStatus.SUBMITTED.value and not confirmed_no_fill:
                    raise CapitalDenied("submitted order must be confirmed unfilled/cancelled before release")
                evidence_rows = conn.execute(
                    "SELECT quantity,gross_notional,fee_quote FROM fill_evidence WHERE authorization_id=?",
                    (authorization_id,)).fetchall()
                if evidence_rows:
                    if confirmed_unfilled_quantity is None:
                        raise CapitalDenied("partial release requires confirmed unfilled quantity")
                    try:
                        released_ids=json.loads(row["release_evidence_ids"] or "[]")
                    except (TypeError,ValueError):
                        released_ids=[]
                    cancel_id=str(cancellation_id or "")
                    if row["unfilled_released"] and not cancel_id:
                        return
                    if cancel_id and cancel_id in released_ids:
                        return
                    prior_qty=sum((self._nonnegative_decimal(r["quantity"],"confirmed qty") for r in evidence_rows),ZERO)
                    prior_gross=sum((self._nonnegative_decimal(r["gross_notional"],"confirmed gross") for r in evidence_rows),ZERO)
                    prior_fee=sum((self._nonnegative_decimal(r["fee_quote"],"confirmed fee") for r in evidence_rows),ZERO)
                    reserved_gross=self._nonnegative_decimal(row["gross_notional"],"gross_notional")
                    fee_reserve=self._nonnegative_decimal(row["fee_reserve"],"fee_reserve")
                    expected_unfilled=reserved_gross-prior_gross
                    if abs(Decimal(confirmed_unfilled_quantity)-expected_unfilled)>max(Decimal("0.00000001"),reserved_gross*Decimal("0.00000001")):
                        raise CapitalDenied("confirmed unfilled quantity does not match authorization remainder")
                    unfilled_fee=fee_reserve-prior_fee
                    if unfilled_fee < ZERO:
                        raise CapitalDenied("confirmed fees exceed fee reserve")
                    # The first confirmed partial fill already released the full
                    # reservation from pools.reserved; only narrow the durable
                    # authorization amounts here, never subtract pool funds twice.
                    prior_cancelled=self._nonnegative_decimal(row["confirmed_cancelled_quantity"],"confirmed cancelled")
                    if cancel_id:
                        released_ids.append(cancel_id)
                    conn.execute(
                        "UPDATE reservations SET gross_notional=?,fee_reserve=?,unfilled_released=1,"
                        "release_evidence_ids=?,confirmed_cancelled_quantity=?,updated_at=? WHERE reservation_id=?",
                        (str(prior_gross),str(prior_fee),json.dumps(released_ids),
                         str(prior_cancelled+expected_unfilled),now,authorization_id))
                    self._event(conn,"UNFILLED_PORTION_RELEASED",authorization_id,{
                        "cancellation_id":cancel_id,"confirmed_quantity":str(prior_qty),
                        "released_gross":str(expected_unfilled),"released_fee":str(unfilled_fee),
                        "cumulative_cancelled_quantity":str(prior_cancelled+expected_unfilled)})
                    conn.commit()
                    return
                pool=CapitalPool(row["pool_id"])
                before = self._pool_snapshot(conn, pool.value)
                reserved=Decimal(row["gross_notional"])+Decimal(row["fee_reserve"])
                new_reserved = Decimal(before["reserved"]) - reserved
                if new_reserved < ZERO:
                    raise CapitalDenied("pool reservation accounting inconsistency")
                conn.execute("UPDATE pools SET reserved=? WHERE pool_id=?",(str(new_reserved),pool.value))
                after = self._pool_snapshot(conn, pool.value)
                self._pool_ledger(conn, pool_id=pool.value, owner_type="reservation",
                                  owner_id=authorization_id, transition_type="RELEASE_UNFILLED",
                                  amount=Decimal(row["gross_notional"]), fee=Decimal(row["fee_reserve"]),
                                  before=before, after=after,
                                  idempotency_key=f"pool-ledger:release_unfilled:{authorization_id}",
                                  reservation_id=authorization_id, position_id=row["position_id"],
                                  order_id=row["order_id"], metadata={"confirmed_no_fill": bool(confirmed_no_fill)})
                pos=conn.execute("SELECT gross_committed,status FROM positions WHERE position_id=?",(row["position_id"],)).fetchone()
                adjusted=Decimal(pos["gross_committed"])-Decimal(row["gross_notional"])
                new_status="CANCELLED" if row["action_id"]=="INITIAL" else pos["status"]
                conn.execute("UPDATE positions SET gross_committed=?,status=?,updated_at=? WHERE position_id=?",(str(adjusted),new_status,now,row["position_id"]))
                lc = _guard_entry_lifecycle_transition(row["lifecycle_state"] if "lifecycle_state" in row.keys() else None, EntryLifecycleState.TERMINAL_NO_FILL.value)
                conn.execute(
                    """UPDATE reservations SET status=?,updated_at=?,lifecycle_state=?,last_transition_at=?,
                       last_transition_reason=?,next_action=?,failure_reason=?
                       WHERE reservation_id=?""",
                    (ReservationStatus.RELEASED.value, now, lc, now,
                     "released_confirmed_no_fill" if confirmed_no_fill else "released",
                     "NONE", "terminal_no_fill" if confirmed_no_fill else "released", authorization_id),
                )
                conn.execute("UPDATE vcap_shards SET status='AVAILABLE',reservation_id=NULL,updated_at=? WHERE reservation_id=?",(now,authorization_id))
                # If VCAP slot has no other in-flight allocations, return it to WAITING.
                step_id = str(row["action_id"] or "")
                if "_L" in step_id and step_id.startswith("VCAP_S"):
                    slot_id = step_id.rsplit("_L", 1)[0]
                    in_flight = conn.execute(
                        "SELECT 1 FROM vcap_shards WHERE position_id=? AND step_id LIKE ? AND status IN ('RESERVED','SUBMITTED','FILLED','ACTIVE') LIMIT 1",
                        (row["position_id"], f"{slot_id}_L%"),
                    ).fetchone()
                    if in_flight is None:
                        conn.execute(
                            "UPDATE vcap_shard_slots SET status='WAITING', active_step_id=NULL, updated_at=? WHERE position_id=? AND slot_id=?",
                            (now, row["position_id"], slot_id),
                        )
                conn.execute("UPDATE position_steps SET status='AVAILABLE',updated_at=? WHERE reservation_id=?",(now,authorization_id))
                conn.execute("UPDATE position_lots SET status='AVAILABLE',updated_at=? WHERE reservation_id=?",(now,authorization_id))
                self._sync_recovery_dispatch_for_reservation(conn, authorization_id, status="RELEASED",
                                                            reason="released_confirmed_no_fill" if confirmed_no_fill else "released",
                                                            metadata={"confirmed_no_fill": bool(confirmed_no_fill)})
                self._event(conn,"RESERVATION_RELEASED",authorization_id,{"confirmed_no_fill":confirmed_no_fill})
                conn.commit()
            except Exception:
                conn.rollback()
                raise


    def close_position(
        self,
        position_id: str,
        *,
        confirmed_all_exits_reconciled: bool = False,
    ) -> Decimal:
        """Close a position only after every lot exit has been reconciled."""

        self._assert_paper()
        if not confirmed_all_exits_reconciled:
            raise CapitalDenied("position closure requires confirmed exit reconciliation")
        now=time.time()
        with self._connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            try:
                position=conn.execute("SELECT status FROM positions WHERE position_id=?",(position_id,)).fetchone()
                if position is None or position["status"] != "OPEN":
                    raise CapitalDenied("only an OPEN position can be closed")
                active=conn.execute(
                    "SELECT COUNT(*) AS n FROM vcap_shards WHERE position_id=? AND status IN ('RESERVED','SUBMITTED','FILLED','ACTIVE')",
                    (position_id,),
                ).fetchone()["n"]
                if active:
                    raise CapitalDenied("all VCAP shards must be resolved before position closure")
                lots=conn.execute("SELECT remaining_quantity FROM position_lots WHERE position_id=?",(position_id,)).fetchall()
                if any(Decimal(lot["remaining_quantity"]) > ZERO for lot in lots):
                    raise CapitalDenied("all position lots must be fully exited before position closure")
                lot_rows=conn.execute("SELECT realized_pnl_quote FROM position_lots WHERE position_id=?",(position_id,)).fetchall()
                realized_pnl=sum((Decimal(lot["realized_pnl_quote"]) for lot in lot_rows),ZERO)
                conn.execute("UPDATE positions SET status='CLOSED',updated_at=? WHERE position_id=?",(now,position_id))
                self._event(conn,"POSITION_CLOSED",position_id,{"realized_pnl_quote":str(realized_pnl),"exit_reconciled":True})
                conn.commit()
                return realized_pnl
            except Exception:
                conn.rollback()
                raise



    def list_pending_authorizations(self) -> list[dict]:
        """Return submitted buy and exit orders requiring restart reconciliation."""
        self._assert_paper()
        with self._connect() as conn:
            buys=conn.execute(
                """SELECT r.*,l.lot_id,s.shard_id
                FROM reservations r
                LEFT JOIN position_lots l ON l.reservation_id=r.reservation_id
                LEFT JOIN vcap_shards s ON s.reservation_id=r.reservation_id
                WHERE r.status=? ORDER BY r.created_at""",
                (ReservationStatus.SUBMITTED.value,),
            ).fetchall()
            exits=conn.execute(
                """SELECT x.*,s.shard_id
                FROM exit_authorizations x
                LEFT JOIN vcap_shards s ON s.shard_id=x.lot_id
                WHERE x.status=? ORDER BY x.created_at""",
                (ReservationStatus.SUBMITTED.value,),
            ).fetchall()
        result=[
            {
                "kind":"BUY","authorization_id":row["reservation_id"],
                "idempotency_key":row["idempotency_key"],"position_id":row["position_id"],
                "asset_id":row["asset_id"],"action_id":row["action_id"],
                "pool":CapitalPool(row["pool_id"]),"gross_notional":Decimal(row["gross_notional"]),
                "fee_reserve":Decimal(row["fee_reserve"]),"order_id":row["order_id"],
                "lot_id":row["lot_id"],"shard_id":row["shard_id"],"expires_at":row["expires_at"],
                "created_at":row["created_at"],
            } for row in buys
        ]
        result.extend(
            {
                "kind":"EXIT","authorization_id":row["authorization_id"],
                "idempotency_key":row["idempotency_key"],"position_id":row["position_id"],
                "asset_id":row["asset_id"],"action_id":"EXIT","pool":None,
                "gross_notional":Decimal(row["expected_gross_proceeds"]),
                "fee_reserve":Decimal(row["fee_reserve"]),"order_id":row["order_id"],
                "lot_id":row["lot_id"],"shard_id":row["shard_id"],"expires_at":row["expires_at"],
                "quantity":Decimal(row["quantity"]),"minimum_price":Decimal(row["minimum_price"]),
                "created_at":row["created_at"],
            } for row in exits
        )
        return result

    def list_unsubmitted_reserved_buys(self) -> list[dict]:
        """Return RESERVED buy reservations with no order id.

        These are not pending execution reconciliations, but they can block slots
        and capital if they were never submitted. Callers must only release them
        when there is confirmed no-fill/no-order evidence.
        """
        self._assert_paper()
        with self._connect() as conn:
            rows = conn.execute(
                """SELECT reservation_id, idempotency_key, position_id, asset_id, action_id, pool_id,
                          gross_notional, fee_reserve, order_id, expires_at, created_at
                   FROM reservations WHERE status=? AND (order_id IS NULL OR order_id='')
                   ORDER BY created_at""",
                (ReservationStatus.RESERVED.value,),
            ).fetchall()
        return [
            {
                "kind": "BUY", "authorization_id": row["reservation_id"],
                "idempotency_key": row["idempotency_key"], "position_id": row["position_id"],
                "asset_id": row["asset_id"], "action_id": row["action_id"],
                "pool": CapitalPool(row["pool_id"]), "gross_notional": Decimal(row["gross_notional"]),
                "fee_reserve": Decimal(row["fee_reserve"]), "order_id": row["order_id"],
                "expires_at": row["expires_at"], "created_at": row["created_at"],
            } for row in rows
        ]


    def list_positions(self) -> list[dict]:
        """List reserved/open positions so pending entries occupy the 74-position ceiling."""
        self._assert_paper()
        with self._connect() as conn:
            rows=conn.execute(
                "SELECT position_id,asset_id,strategy_origin,reference_price,status,gross_committed,manual_review_required,manual_review_reason,manual_review_at,created_at,updated_at FROM positions WHERE status IN ('RESERVED','OPEN') ORDER BY created_at"
            ).fetchall()
        return [
            {
                "position_id":row["position_id"],"asset_id":row["asset_id"],
                "strategy_origin":row["strategy_origin"],
                "reference_price":Decimal(row["reference_price"]),
                "status":row["status"],"gross_committed":Decimal(row["gross_committed"]),
                "manual_review_required":bool(row["manual_review_required"]),
                "manual_review_reason":row["manual_review_reason"],"manual_review_at":row["manual_review_at"],
                "created_at":row["created_at"],"updated_at":row["updated_at"],
            } for row in rows
        ]

    def vacancy_state(self, target_positions: int) -> dict:
        """Conservative slot occupancy for 30s replacement recycling (read-only).

        A slot is genuinely vacant only when no confirmed remaining holding, no
        partially filled/uncertain/unresolved entry, and no protected reservation
        occupies it. Missing evidence is treated as occupying.
        """
        self._assert_paper()
        with self._connect() as conn:
            lot_rows = conn.execute(
                """SELECT p.position_id, p.status AS position_status,
                          l.status AS lot_status, l.filled_quantity, l.remaining_quantity,
                          l.reserved_exit_quantity, l.reservation_id
                   FROM positions p JOIN position_lots l ON l.position_id=p.position_id
                   WHERE p.status IN ('RESERVED','OPEN')"""
            ).fetchall()
            res_rows = conn.execute(
                """SELECT reservation_id, position_id, status, order_id, lifecycle_state
                   FROM reservations WHERE status IN ('RESERVED','SUBMITTED')"""
            ).fetchall()
        confirmed_position_ids: set[str] = set()
        unresolved_lot_position_ids: set[str] = set()
        for row in lot_rows:
            pid = str(row["position_id"])
            try:
                filled = Decimal(str(row["filled_quantity"] or "0"))
                remaining = Decimal(str(row["remaining_quantity"] or "0"))
            except Exception:
                unresolved_lot_position_ids.add(pid)
                continue
            lot_status = str(row["lot_status"] or "")
            if filled > 0 and remaining > 0 and lot_status in {"FILLED", "ACTIVE"}:
                confirmed_position_ids.add(pid)
            elif lot_status in {"RESERVED", "SUBMITTED"}:
                unresolved_lot_position_ids.add(pid)
            elif remaining > 0 and filled <= 0:
                unresolved_lot_position_ids.add(pid)
        # Any reservation still RESERVED/SUBMITTED is unresolved capacity unless
        # it belongs to an already-confirmed holding (e.g. DCA on existing hold).
        unresolved_entry_positions: set[str] = set()
        for row in res_rows:
            pid = str(row["position_id"])
            if pid in confirmed_position_ids:
                continue
            unresolved_entry_positions.add(pid)
        occupied = len(confirmed_position_ids | unresolved_lot_position_ids | unresolved_entry_positions)
        target = max(0, int(target_positions))
        vacant = max(0, target - occupied)
        return {
            "target_positions": target,
            "confirmed_holdings": len(confirmed_position_ids),
            "occupied_slots": occupied,
            "vacant_slots": vacant,
            "unresolved_entry_positions": len(unresolved_entry_positions),
            "unresolved_lot_positions": len(unresolved_lot_position_ids),
        }


    def get_position_state(self,position_id:str) -> dict | None:
        """Return immutable reference, completed ladder steps, and independent active lots."""
        self._assert_paper()
        with self._connect() as conn:
            position=conn.execute("SELECT * FROM positions WHERE position_id=?",(position_id,)).fetchone()
            if position is None:
                return None
            steps=conn.execute("SELECT step_id,action_type,status FROM position_steps WHERE position_id=?",(position_id,)).fetchall()
            lots=conn.execute(
                """SELECT lot_id,action_id,pool_id,status,remaining_quantity,
                remaining_cost_basis_quote,reserved_exit_quantity,realized_pnl_quote
                FROM position_lots WHERE position_id=? AND status IN ('ACTIVE','FILLED')
                ORDER BY created_at""",
                (position_id,),
            ).fetchall()
        completed_dca={
            row["step_id"] for row in steps
            if row["action_type"]=="DCA" and row["status"] in {"SUBMITTED","FILLED","ACTIVE","RESOLVED","RECYCLED"}
        }
        completed_vcap={
            row["step_id"] for row in steps
            if row["action_type"]=="VCAP" and row["status"] in {"SUBMITTED","FILLED","ACTIVE","RESOLVED","RECYCLED"}
        }
        active_lots=[
            {
                "lot_id":row["lot_id"],"action_id":row["action_id"],"pool_id":CapitalPool(row["pool_id"]),
                "status":row["status"],"remaining_quantity":Decimal(row["remaining_quantity"]),
                "remaining_cost_basis_quote":Decimal(row["remaining_cost_basis_quote"]),
                "reserved_exit_quantity":Decimal(row["reserved_exit_quantity"]),
                "realized_pnl_quote":Decimal(row["realized_pnl_quote"]),
            } for row in lots if Decimal(row["remaining_quantity"])>ZERO
        ]
        return {
            "position_id":position["position_id"],"asset_id":position["asset_id"],
            "strategy_origin":position["strategy_origin"],
            "reference_price":Decimal(position["reference_price"]),
            "status":position["status"],"gross_committed":Decimal(position["gross_committed"]),
            "manual_review_required":bool(position["manual_review_required"]),
            "manual_review_reason":position["manual_review_reason"],
            "completed_dca_steps":completed_dca,"completed_vcap_steps":completed_vcap,
            "active_lots":active_lots,
            "total_quantity":sum((lot["remaining_quantity"] for lot in active_lots),ZERO),
            "total_cost_basis_quote":sum((lot["remaining_cost_basis_quote"] for lot in active_lots),ZERO),
        }

    def flag_manual_review(self,position_id:str,*,drawdown:Decimal,reason:str) -> None:
        """Stop all automatic additions without closing or repricing the position."""
        self._assert_paper()
        if not isinstance(drawdown,Decimal) or not drawdown.is_finite():
            raise ValueError("drawdown must be a finite Decimal")
        if not reason:
            raise ValueError("manual-review reason is required")
        now=time.time()
        with self._connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            try:
                row=conn.execute("SELECT status,manual_review_required FROM positions WHERE position_id=?",(position_id,)).fetchone()
                if row is None or row["status"]!="OPEN":
                    raise CapitalDenied("only an open position can be flagged for manual review")
                conn.execute(
                    "UPDATE positions SET manual_review_required=1,manual_review_reason=?,manual_review_at=?,updated_at=? WHERE position_id=?",
                    (reason,now,now,position_id),
                )
                if not row["manual_review_required"]:
                    self._event(conn,"POSITION_FLAGGED_MANUAL_REVIEW",position_id,{
                        "drawdown":str(drawdown),"reason":reason,"reference_price_reset":False,
                        "automatic_patching_disabled":True,
                    })
                conn.commit()
            except Exception:
                conn.rollback()
                raise

    def recovery_state(self, position_id: str) -> dict:
        """Read-only fragment/step state used by the recovery planner."""
        self._assert_paper()
        with self._connect() as conn:
            lots=[dict(row) for row in conn.execute(
                "SELECT * FROM position_lots WHERE position_id=? ORDER BY lot_id", (position_id,))]
            shards=[dict(row) for row in conn.execute(
                "SELECT * FROM vcap_shards WHERE position_id=? ORDER BY shard_id", (position_id,))]
            steps=[dict(row) for row in conn.execute(
                "SELECT * FROM position_steps WHERE position_id=? ORDER BY step_id", (position_id,))]
            dispatches=[dict(row) for row in conn.execute(
                "SELECT * FROM recovery_dispatches WHERE position_id=? ORDER BY updated_at DESC, dispatch_id DESC",
                (position_id,))]
        return {"lots":lots,"shards":shards,"steps":steps,"dispatches":dispatches}

    # ---- Recovery dispatch lifecycle (durable, idempotent) ----

    def _dispatch_event(self, conn, dispatch_id: str, from_state: str | None, to_state: str, reason: str = "", metadata: dict | None = None) -> None:
        conn.execute(
            """INSERT INTO recovery_dispatch_events(event_id,dispatch_id,from_state,to_state,reason,metadata_json,created_at)
            VALUES(?,?,?,?,?,?,?)""",
            (str(uuid.uuid4()), dispatch_id, from_state, to_state, reason, json.dumps(metadata or {}, sort_keys=True), time.time()),
        )

    def upsert_recovery_dispatch(self, *, idempotency_key: str, position_id: str, asset_id: str,
                                 strategy: str, stage_id: str, gross_notional: Decimal,
                                 fee_reserve: Decimal = ZERO, pool_id: str | None = None,
                                 reservation_id: str | None = None, shard_id: str | None = None,
                                 level_id: str | None = None, threshold: str | None = None,
                                 reference_price: str | None = None, drawdown: str | None = None,
                                 state: str = "ELIGIBLE", reason: str = "", evidence: dict | None = None) -> dict:
        self._assert_paper()
        now = time.time()
        with self._connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            try:
                row = conn.execute("SELECT * FROM recovery_dispatches WHERE idempotency_key=?", (idempotency_key,)).fetchone()
                if row is not None:
                    conn.commit()
                    return dict(row)
                dispatch_id = str(uuid.uuid4())
                conn.execute(
                    """INSERT INTO recovery_dispatches
                    (dispatch_id,idempotency_key,position_id,asset_id,strategy,stage_id,shard_id,level_id,state,
                     threshold,reference_price,drawdown,gross_notional,fee_reserve,pool_id,reservation_id,order_id,
                     exchange_order_ref,cumulative_filled_qty,cumulative_filled_gross,cumulative_filled_fee,reason,evidence_json,
                     created_at,updated_at,last_transition_at)
                    VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                    (dispatch_id, idempotency_key, position_id, asset_id, strategy, stage_id, shard_id, level_id, state,
                     threshold, reference_price, drawdown, str(gross_notional), str(fee_reserve), pool_id, reservation_id, None,
                     None, "0", "0", "0", reason, json.dumps(evidence or {}, sort_keys=True), now, now, now),
                )
                self._dispatch_event(conn, dispatch_id, None, state, reason, evidence)
                conn.commit()
                row = conn.execute("SELECT * FROM recovery_dispatches WHERE dispatch_id=?", (dispatch_id,)).fetchone()
                return dict(row)
            except Exception:
                conn.rollback()
                raise

    def transition_recovery_dispatch(self, dispatch_id: str, *, to_state: str, reason: str = "",
                                     metadata: dict | None = None, order_id: str | None = None,
                                     exchange_order_ref: str | None = None,
                                     reservation_id: str | None = None) -> dict:
        self._assert_paper()
        now = time.time()
        with self._connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            try:
                row = conn.execute("SELECT * FROM recovery_dispatches WHERE dispatch_id=?", (dispatch_id,)).fetchone()
                if row is None:
                    raise CapitalDenied("unknown recovery dispatch")
                from_state = str(row["state"])
                if from_state == to_state:
                    conn.commit()
                    return dict(row)
                conn.execute(
                    """UPDATE recovery_dispatches SET state=?, reason=?, updated_at=?, last_transition_at=?,
                       order_id=COALESCE(?, order_id), exchange_order_ref=COALESCE(?, exchange_order_ref),
                       reservation_id=COALESCE(?, reservation_id),
                       evidence_json=?
                       WHERE dispatch_id=?""",
                    (to_state, reason, now, now, order_id, exchange_order_ref, reservation_id,
                     json.dumps({**json.loads(row["evidence_json"] or "{}"), **(metadata or {})}, sort_keys=True),
                     dispatch_id),
                )
                self._dispatch_event(conn, dispatch_id, from_state, to_state, reason, metadata)
                conn.commit()
                row = conn.execute("SELECT * FROM recovery_dispatches WHERE dispatch_id=?", (dispatch_id,)).fetchone()
                return dict(row)
            except Exception:
                conn.rollback()
                raise

    def record_recovery_submission_intent(self, *, idempotency_key: str, position_id: str, asset_id: str,
                                          strategy: str, stage_id: str, gross_notional: Decimal,
                                          fee_reserve: Decimal, pool_id: str, reservation_id: str,
                                          shard_id: str | None = None, level_id: str | None = None,
                                          threshold: str | None = None, reference_price: str | None = None,
                                          drawdown: str | None = None, reason: str = "submission_intent") -> dict:
        """Persist durable submission intent before external connector call."""
        self._assert_paper()
        now = time.time()
        with self._connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            try:
                row = conn.execute("SELECT * FROM recovery_dispatches WHERE idempotency_key=?", (idempotency_key,)).fetchone()
                if row is not None:
                    # Existing intent: do not create duplicate. Return it for caller to reconcile.
                    conn.commit()
                    d = dict(row)
                    d["_newly_created"] = False
                    return d
                dispatch_id = str(uuid.uuid4())
                conn.execute(
                    """INSERT INTO recovery_dispatches
                    (dispatch_id,idempotency_key,position_id,asset_id,strategy,stage_id,shard_id,level_id,state,
                     threshold,reference_price,drawdown,gross_notional,fee_reserve,pool_id,reservation_id,order_id,
                     exchange_order_ref,cumulative_filled_qty,cumulative_filled_gross,cumulative_filled_fee,reason,evidence_json,
                     created_at,updated_at,last_transition_at)
                    VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                    (dispatch_id, idempotency_key, position_id, asset_id, strategy, stage_id, shard_id, level_id, "SUBMITTING",
                     threshold, reference_price, drawdown, str(gross_notional), str(fee_reserve), pool_id, reservation_id, None,
                     None, "0", "0", "0", reason, json.dumps({"submission_intent": True}, sort_keys=True), now, now, now),
                )
                self._dispatch_event(conn, dispatch_id, None, "SUBMITTING", reason, {"reservation_id": reservation_id})
                conn.commit()
                row = conn.execute("SELECT * FROM recovery_dispatches WHERE dispatch_id=?", (dispatch_id,)).fetchone()
                d = dict(row)
                d["_newly_created"] = True
                return d
            except Exception:
                conn.rollback()
                raise

    def list_recovery_dispatches(self, position_id: str | None = None) -> list[dict]:
        self._assert_paper()
        with self._connect() as conn:
            if position_id:
                rows = conn.execute("SELECT * FROM recovery_dispatches WHERE position_id=? ORDER BY updated_at DESC", (position_id,)).fetchall()
            else:
                rows = conn.execute("SELECT * FROM recovery_dispatches ORDER BY updated_at DESC LIMIT 500").fetchall()
        return [dict(r) for r in rows]

    def _sync_recovery_dispatch_for_reservation(self, conn, reservation_id: str, *, status: str | None = None,
                                                reason: str = "", metadata: dict | None = None) -> None:
        row = conn.execute("SELECT * FROM recovery_dispatches WHERE reservation_id=? ORDER BY updated_at DESC LIMIT 1",
                           (reservation_id,)).fetchone()
        if row is None:
            return
        now = time.time()
        from_state = str(row["state"])
        to_state = status or from_state
        if to_state == from_state and not metadata:
            return
        evidence = json.loads(row["evidence_json"] or "{}")
        if metadata:
            evidence.update(metadata)
        conn.execute(
            """UPDATE recovery_dispatches SET state=?, reason=?, evidence_json=?, updated_at=?, last_transition_at=?,
               cumulative_filled_qty=COALESCE(?, cumulative_filled_qty),
               cumulative_filled_gross=COALESCE(?, cumulative_filled_gross),
               cumulative_filled_fee=COALESCE(?, cumulative_filled_fee)
               WHERE dispatch_id=?""",
            (to_state, reason or str(row["reason"] or ""), json.dumps(evidence, sort_keys=True), now, now,
             metadata.get("cumulative_filled_qty") if metadata else None,
             metadata.get("cumulative_filled_gross") if metadata else None,
             metadata.get("cumulative_filled_fee") if metadata else None,
             row["dispatch_id"]),
        )
        if to_state != from_state:
            self._dispatch_event(conn, str(row["dispatch_id"]), from_state, to_state, reason, metadata)

    # ---- Exit dispatch lifecycle ----

    def record_exit_submission_intent(self, *, idempotency_key: str, position_id: str, asset_id: str,
                                      lot_id: str, authorization_id: str, quantity: Decimal,
                                      reason: str = "submission_intent") -> dict:
        self._assert_paper()
        now = time.time()
        with self._connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            try:
                row = conn.execute("SELECT * FROM exit_dispatches WHERE idempotency_key=?", (idempotency_key,)).fetchone()
                if row is not None:
                    d = dict(row); d["_newly_created"] = False; conn.commit(); return d
                dispatch_id = str(uuid.uuid4())
                conn.execute(
                    """INSERT INTO exit_dispatches(dispatch_id,idempotency_key,position_id,asset_id,lot_id,authorization_id,order_id,state,quantity,gross_notional,fee_quote,net_pnl_quote,reason,evidence_json,created_at,updated_at,last_transition_at)
                    VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                    (dispatch_id, idempotency_key, position_id, asset_id, lot_id, authorization_id, None, "SUBMITTING",
                     str(quantity), "0", "0", "0", reason, json.dumps({"submission_intent": True}, sort_keys=True), now, now, now),
                )
                conn.commit()
                row = conn.execute("SELECT * FROM exit_dispatches WHERE dispatch_id=?", (dispatch_id,)).fetchone()
                d = dict(row); d["_newly_created"] = True; return d
            except Exception:
                conn.rollback(); raise

    def transition_exit_dispatch(self, dispatch_id: str, *, to_state: str, reason: str = "",
                                 order_id: str | None = None, metadata: dict | None = None) -> dict:
        self._assert_paper()
        now = time.time()
        with self._connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            try:
                row = conn.execute("SELECT * FROM exit_dispatches WHERE dispatch_id=?", (dispatch_id,)).fetchone()
                if row is None:
                    raise CapitalDenied("unknown exit dispatch")
                from_state = str(row["state"])
                if from_state == to_state and not metadata:
                    conn.commit(); return dict(row)
                evidence = json.loads(row["evidence_json"] or "{}")
                if metadata: evidence.update(metadata)
                conn.execute(
                    """UPDATE exit_dispatches SET state=?, reason=?, order_id=COALESCE(?,order_id), evidence_json=?, updated_at=?, last_transition_at=?,
                       gross_notional=COALESCE(?,gross_notional), fee_quote=COALESCE(?,fee_quote), net_pnl_quote=COALESCE(?,net_pnl_quote)
                       WHERE dispatch_id=?""",
                    (to_state, reason, order_id, json.dumps(evidence, sort_keys=True), now, now,
                     metadata.get("gross_notional") if metadata else None,
                     metadata.get("fee_quote") if metadata else None,
                     metadata.get("net_pnl_quote") if metadata else None,
                     dispatch_id),
                )
                conn.commit()
                row = conn.execute("SELECT * FROM exit_dispatches WHERE dispatch_id=?", (dispatch_id,)).fetchone()
                return dict(row)
            except Exception:
                conn.rollback(); raise

    def list_exit_dispatches(self, position_id: str | None = None) -> list[dict]:
        self._assert_paper()
        with self._connect() as conn:
            if position_id:
                rows = conn.execute("SELECT * FROM exit_dispatches WHERE position_id=? ORDER BY updated_at DESC", (position_id,)).fetchall()
            else:
                rows = conn.execute("SELECT * FROM exit_dispatches ORDER BY updated_at DESC LIMIT 500").fetchall()
        return [dict(r) for r in rows]

    def _sync_exit_dispatch_for_auth(self, conn, authorization_id: str, *, to_state: str, reason: str = "", metadata: dict | None = None) -> None:
        row = conn.execute("SELECT * FROM exit_dispatches WHERE authorization_id=? ORDER BY updated_at DESC LIMIT 1", (authorization_id,)).fetchone()
        if row is None:
            return
        now = time.time()
        from_state = str(row["state"])
        evidence = json.loads(row["evidence_json"] or "{}")
        if metadata: evidence.update(metadata)
        conn.execute(
            """UPDATE exit_dispatches SET state=?, reason=?, evidence_json=?, updated_at=?, last_transition_at=?,
               gross_notional=COALESCE(?,gross_notional), fee_quote=COALESCE(?,fee_quote), net_pnl_quote=COALESCE(?,net_pnl_quote)
               WHERE dispatch_id=?""",
            (to_state, reason or from_state, json.dumps(evidence, sort_keys=True), now, now,
             metadata.get("gross_notional") if metadata else None,
             metadata.get("fee_quote") if metadata else None,
             metadata.get("net_pnl_quote") if metadata else None,
             row["dispatch_id"]),
        )

    # ---- Vacancy slots (durable) ----

    def sync_vacancy_slots(self, *, target_positions: int, vacancy_seconds: int = 30) -> dict:
        self._assert_paper()
        now = time.time()
        target = max(0, int(target_positions))
        with self._connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            try:
                occupied = self.vacancy_state(target)["occupied_slots"]
                # ensure slot rows exist
                for i in range(target):
                    slot_id = f"slot-{i+1:02d}"
                    conn.execute("""INSERT OR IGNORE INTO vacancy_slots(slot_id,target_scope,status,position_id,asset_id,vacant_since,eligible_at,replacement_idempotency_key,candidate_asset_id,reason,metadata_json,updated_at)
                                    VALUES(?,?,?,?,?,?,?,?,?,?,?,?)""",
                                 (slot_id, "default", "AVAILABLE", None, None, None, None, None, None, "", "{}", now))
                rows = conn.execute("SELECT * FROM vacancy_slots WHERE target_scope='default' ORDER BY slot_id").fetchall()
                for idx, row in enumerate(rows):
                    slot_id = row["slot_id"]
                    is_occupied = idx < occupied
                    if is_occupied:
                        conn.execute("""UPDATE vacancy_slots SET status='CONFIRMED', vacant_since=NULL, eligible_at=NULL, replacement_idempotency_key=NULL, reason='occupied', updated_at=? WHERE slot_id=?""", (now, slot_id))
                    else:
                        vacant_since = row["vacant_since"]
                        try:
                            vacant_since = float(vacant_since) if vacant_since is not None else None
                        except Exception:
                            vacant_since = None
                        if vacant_since is None:
                            # Initial empty system: slots immediately eligible (legacy behavior).
                            vacant_since = (now - max(0, int(vacancy_seconds))) if occupied == 0 else now
                        eligible_at = float(vacant_since) + max(0, int(vacancy_seconds))
                        status = "VACANT_ELIGIBLE" if now >= eligible_at else "VACANT"
                        repl = row["replacement_idempotency_key"] or f"slot-replace-{slot_id}-{int(vacant_since)}"
                        conn.execute("""UPDATE vacancy_slots SET status=?, vacant_since=?, eligible_at=?, replacement_idempotency_key=?, reason=?, updated_at=? WHERE slot_id=?""",
                                     (status, vacant_since, eligible_at, repl, "vacancy_timer" if status=="VACANT" else "replacement_eligible", now, slot_id))
                conn.commit()
            except Exception:
                conn.rollback(); raise
        return self.vacancy_slots(target_positions=target)

    def vacancy_slots(self, *, target_positions: int) -> dict:
        self._assert_paper()
        target = max(0, int(target_positions))
        now = time.time()
        with self._connect() as conn:
            rows = [dict(r) for r in conn.execute("SELECT * FROM vacancy_slots WHERE target_scope='default' ORDER BY slot_id LIMIT ?", (target,)).fetchall()]
        for r in rows:
            st = str(r.get("status") or "")
            r["occupied"] = st == "CONFIRMED"
            ea = r.get("eligible_at")
            try:
                ea = float(ea) if ea is not None else None
            except Exception:
                ea = None
            r["seconds_until_eligible"] = 0 if (ea is not None and now >= ea) else (max(0, int(ea - now)) if ea is not None else None)
            r["eligible"] = st == "VACANT_ELIGIBLE"
        occupied = sum(1 for r in rows if r.get("status") == "CONFIRMED")
        eligible = sum(1 for r in rows if r.get("status") == "VACANT_ELIGIBLE")
        vacant = sum(1 for r in rows if r.get("status") in {"VACANT","VACANT_ELIGIBLE","AVAILABLE"})
        return {"target_positions": target, "occupied_slots": occupied, "vacant_slots": vacant, "replacement_eligible_slots": eligible, "slots": rows}

    def snapshot(self) -> dict:
        self._assert_paper()
        with self._connect() as conn:
            pools={}
            for row in conn.execute("SELECT * FROM pools").fetchall():
                pools[row["pool_id"]] = {
                    "budget":Decimal(row["budget"]),
                    "reserved":Decimal(row["reserved"]),
                    "spent":Decimal(row["spent"]),
                    "recovered":Decimal(row["recovered"]),
                    "available":Decimal(row["budget"])-Decimal(row["reserved"])-Decimal(row["spent"])+Decimal(row["recovered"]),
                }
            open_count=conn.execute("SELECT COUNT(*) AS n FROM positions WHERE status IN ('RESERVED','OPEN')").fetchone()["n"]
            positions=conn.execute("SELECT COUNT(*) AS n FROM positions").fetchone()["n"]
            open_lots=conn.execute("SELECT COUNT(*) AS n FROM position_lots WHERE status IN ('ACTIVE','FILLED')").fetchone()["n"]
            active_shards=conn.execute("SELECT COUNT(*) AS n FROM vcap_shards WHERE status IN ('RESERVED','SUBMITTED','FILLED','ACTIVE')").fetchone()["n"]
            manual_review_count=conn.execute("SELECT COUNT(*) AS n FROM positions WHERE manual_review_required=1 AND status='OPEN'").fetchone()["n"]
            realized_rows=conn.execute("SELECT realized_pnl_quote FROM position_lots").fetchall()
            realized_pnl=sum((Decimal(row["realized_pnl_quote"]) for row in realized_rows),ZERO)
            shortfall_count=conn.execute("SELECT COUNT(*) AS n FROM exit_authorizations WHERE shortfall_reported=1").fetchone()["n"]
            return {"pools":pools,"open_positions":open_count,"total_positions":positions,"open_lots":open_lots,"active_vcap_shards":active_shards,"manual_review_positions":manual_review_count,"realized_pnl_quote":realized_pnl,"execution_shortfalls":shortfall_count}

    def check_pool_ledger_consistency(self) -> dict:
        """Deterministic pool-ledger consistency report for test environments.

        Fails closed on detected mismatch. Legacy DBs without ledger coverage
        for all historical transitions are reported as partial coverage.
        """
        self._assert_paper()
        report = {"ok": True, "pools": {}, "errors": []}
        with self._connect() as conn:
            for pool_row in conn.execute("SELECT * FROM pools ORDER BY pool_id").fetchall():
                pool_id = pool_row["pool_id"]
                current = {k: str(Decimal(pool_row[k])) for k in ("budget","reserved","spent","recovered")}
                rows = conn.execute(
                    "SELECT ledger_id,transition_type,before_json,after_json,idempotency_key,occurred_at FROM pool_ledger WHERE pool_id=? ORDER BY occurred_at ASC, ledger_id ASC",
                    (pool_id,),
                ).fetchall()
                pool_report = {"current": current, "entries": len(rows), "chain_ok": True, "tail_matches_current": None}
                prev_after = None
                for r in rows:
                    before = json.loads(r["before_json"])
                    after = json.loads(r["after_json"])
                    if prev_after is not None and before != prev_after:
                        pool_report["chain_ok"] = False
                        report["ok"] = False
                        report["errors"].append(f"{pool_id}:{r['ledger_id']}:before_mismatch")
                    prev_after = after
                if rows:
                    tail_after = json.loads(rows[-1]["after_json"])
                    pool_report["tail_matches_current"] = (tail_after == current)
                    if tail_after != current:
                        # Tail mismatch may indicate unwired transitions; report, do not hard-fail.
                        report["errors"].append(f"{pool_id}:tail_mismatch_or_incomplete_coverage")
                report["pools"][pool_id] = pool_report
            # Coverage: settled/released recovery reservations should have ledger entries.
            missing = []
            rows = conn.execute(
                """SELECT reservation_id, action_id, pool_id, status
                   FROM reservations WHERE status IN ('SETTLED','RELEASED') AND action_id != 'INITIAL'"""
            ).fetchall()
            for r in rows:
                has = conn.execute("SELECT 1 FROM pool_ledger WHERE reservation_id=? LIMIT 1", (r["reservation_id"],)).fetchone()
                if has is None:
                    missing.append({"reservation_id": r["reservation_id"], "action_id": r["action_id"], "pool_id": r["pool_id"], "status": r["status"]})
            report["missing_recovery_ledger_coverage"] = missing
            if missing:
                report["ok"] = False
                report["errors"].append(f"missing_ledger_coverage:{len(missing)}")
        return report

