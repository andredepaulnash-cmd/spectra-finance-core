"""Day One reset for Spectra Finance Alpha 2.0 paper trading.

Creates a fresh paper-trading session with exactly $25,000 USD simulated capital.
Preserves strategy/config/safeguards. Does NOT touch exchange-side state.
"""
from __future__ import annotations

import json
import os
import shutil
import sqlite3
import time
import uuid
from dataclasses import dataclass
from decimal import Decimal
from pathlib import Path

from .policy import INITIAL_ENTRY_BUDGET, VCAP_RECOVERY_POOL, PORTFOLIO_EQUITY

CONFIRMATION_PHRASE = "RESET TO DAY ONE"


@dataclass(frozen=True)
class DayOneResetResult:
    ok: bool
    session_id: str
    backup_path: str | None
    cleared_tables: list[str]
    preserved: list[str]
    warnings: list[str]
    error: str | None = None


TRADING_TABLES = [
    "exit_fill_evidence",
    "fill_evidence",
    "events",
    "exit_authorizations",
    "vcap_shards",
    "position_steps",
    "position_lots",
    "reservations",
    "positions",
]


def preview(db_path: str) -> dict:
    conn = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)
    conn.row_factory = sqlite3.Row
    try:
        counts = {}
        for t in TRADING_TABLES + ["pools"]:
            try:
                counts[t] = conn.execute(f"SELECT COUNT(*) AS n FROM {t}").fetchone()["n"]
            except Exception:
                counts[t] = None
        pools = [dict(r) for r in conn.execute("SELECT * FROM pools").fetchall()]
    finally:
        conn.close()
    return {
        "feature": "RESET TO DAY ONE — $25,000 PAPER ACCOUNT",
        "starting_capital_usd": "25000.00",
        "new_session": {"positions": 0, "open_orders": 0, "pending_entries": 0, "pending_exits": 0,
                        "reservations": 0, "committed_capital": "0", "dca_completed": 0,
                        "vcap_fragments": 0, "realized_pnl": "0", "unrealized_pnl": "0"},
        "will_clear": TRADING_TABLES,
        "will_preserve": ["pools schema reset to 25000/6250/18750", "strategy/config/safeguards/credentials/dashboard prefs"],
        "current_counts": counts,
        "current_pools": pools,
        "exchange_side": "NOT_RESET_BY_THIS_OPERATION — connector-dependent; must be verified separately",
    }


def execute_day_one_reset(db_path: str, *, authorized: bool, confirmation: str, backup_dir: str | None = None) -> DayOneResetResult:
    if confirmation != CONFIRMATION_PHRASE:
        return DayOneResetResult(False, "", None, [], [], [], error="Confirmation phrase required: RESET TO DAY ONE")
    if not authorized:
        return DayOneResetResult(False, "", None, [], [], [], error="Architect authorization required")
    db = Path(db_path)
    if not db.exists():
        return DayOneResetResult(False, "", None, [], [], [], error="DB not found")
    ts = time.strftime("%Y%m%dT%H%M%SZ", time.gmtime())
    bdir = Path(backup_dir) if backup_dir else db.parent / "backups"
    bdir.mkdir(parents=True, exist_ok=True)
    backup_path = bdir / f"pre_day_one_reset_{ts}.sqlite3"
    # Consistent backup
    src = sqlite3.connect(f"file:{db}?mode=ro", uri=True)
    dst = sqlite3.connect(str(backup_path))
    try:
        src.backup(dst)
    finally:
        dst.close()
        src.close()

    session_id = str(uuid.uuid4())
    cleared = []
    warnings = []
    conn = sqlite3.connect(str(db))
    conn.execute("PRAGMA busy_timeout=30000")
    try:
        conn.execute("BEGIN IMMEDIATE")
        for t in TRADING_TABLES:
            try:
                conn.execute(f"DELETE FROM {t}")
                cleared.append(t)
            except Exception as e:
                warnings.append(f"{t}:{type(e).__name__}")
        # Reset pools to Day One
        conn.execute("DELETE FROM pools")
        conn.execute("INSERT INTO pools(pool_id,budget,reserved,spent,recovered) VALUES(?,?,?,?,?)",
                     ("INITIAL", str(INITIAL_ENTRY_BUDGET), "0", "0", "0"))
        conn.execute("INSERT INTO pools(pool_id,budget,reserved,spent,recovered) VALUES(?,?,?,?,?)",
                     ("RECOVERY", str(VCAP_RECOVERY_POOL), "0", "0", "0"))
        # Session meta
        conn.execute("""CREATE TABLE IF NOT EXISTS app_meta (
            key TEXT PRIMARY KEY, value TEXT NOT NULL, updated_at REAL NOT NULL)""")
        now = time.time()
        conn.execute("INSERT OR REPLACE INTO app_meta(key,value,updated_at) VALUES(?,?,?)",
                     ("paper_session_id", session_id, now))
        conn.execute("INSERT OR REPLACE INTO app_meta(key,value,updated_at) VALUES(?,?,?)",
                     ("paper_session_started_at", str(now), now))
        conn.execute("INSERT OR REPLACE INTO app_meta(key,value,updated_at) VALUES(?,?,?)",
                     ("paper_session_starting_capital_usd", str(PORTFOLIO_EQUITY), now))
        conn.execute("INSERT OR REPLACE INTO app_meta(key,value,updated_at) VALUES(?,?,?)",
                     ("last_day_one_reset_at", str(now), now))
        conn.commit()
    except Exception as e:
        conn.rollback()
        return DayOneResetResult(False, session_id, str(backup_path), cleared, [], warnings, error=str(e)[:300])
    finally:
        conn.close()

    # Clear vacancy state file next to DB
    vac = db.parent / "spectra_alpha2_vacancy_state.json"
    try:
        if vac.exists():
            vac.unlink()
    except Exception as e:
        warnings.append(f"vacancy_state:{type(e).__name__}")

    return DayOneResetResult(True, session_id, str(backup_path), cleared,
                             ["strategy/config/credentials/safeguards preserved"], warnings)
