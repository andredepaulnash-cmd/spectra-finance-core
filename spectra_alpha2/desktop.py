"""Local desktop dashboard for Spectra Finance Alpha 2.0.

The UI server binds to loopback only. It exposes operational status and a small,
allowlisted set of paper-stack controls; it has no order or live-execution API.
"""
from __future__ import annotations

import argparse
import asyncio
import base64
import json
import os
from decimal import Decimal
import queue
import re
import shutil
import socket
import sqlite3
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
import subprocess
import urllib.error
import urllib.parse
import urllib.request

from spectra_alpha2 import chart_data, intelligence, model_catalog, model_tester, portfolio
from spectra_alpha2.free_model_registry import FreeModelRegistry
from spectra_alpha2.kraken_ws import KrakenPublicWS


INSTALL_DIR = Path(os.environ.get("SPECTRA_ALPHA2_HOME", Path.home() / "SpectraFinance-Alpha2"))
CORE_DIR = INSTALL_DIR / "spectra-finance-core"
API_DIR = INSTALL_DIR / "spectra-hummingbot-api"
API_ENV = API_DIR / ".env"
CORE_ENV = CORE_DIR / ".env.core"
# Status display only; paper-only flags are still validated from the env files.
API_HEALTH_URL = os.environ.get(
    "SPECTRA_DESKTOP_API_HEALTH_URL", "http://127.0.0.1:8002/spectra/health"
)
WRAPPER = Path.home() / ".local" / "bin" / "spectra-alpha2"
HTML_FILE = Path(__file__).with_name("desktop.html")
ALLOWED_ACTIONS = {"start", "stop", "restart", "once", "doctor", "backup", "update"}



def _container_command(*args: str) -> list[str]:
    configured = os.environ.get("SPECTRA_ALPHA2_CONTAINER_RUNTIME", "").strip()
    if configured:
        if configured not in {"podman", "docker"}:
            raise RuntimeError("SPECTRA_ALPHA2_CONTAINER_RUNTIME must be podman or docker")
        binary = shutil.which(configured)
    else:
        binary = shutil.which("podman") or shutil.which("docker")
    if not binary:
        raise RuntimeError("Neither Podman nor Docker is available")
    return [binary, *args]

_SAFE_CLIENT_ERRORS = (
    "Unsupported desktop action",
    "Confirmation phrase must be exactly:",
    "PAPER_ONLY_REQUIRED:",
    "LIVE_EXECUTION_REJECTED:",
    "UNSAFE_EXECUTION_MODE:",
    "RESET_ALREADY_IN_PROGRESS",
    "Only the loopback host is accepted",
    "Cross-origin requests are not accepted",
    "application/json is required",
    "Invalid request size",
    "Invalid JSON",
    "Invalid JSON body",
    "Invalid lot ID",
    "Not found",
    "message is required",
    "JSON object required",
    "Model name is empty.",
    "Model '",
)


def _safe_client_error(exc: Exception, *, fallback: str) -> str:
    """Return an authored/safe client message or a stable fallback.
    Never leak raw exception text, secrets, paths, stack traces, or subprocess output."""
    if isinstance(exc, (ValueError, RuntimeError)):
        msg = str(exc)
        for prefix in _SAFE_CLIENT_ERRORS:
            if msg == prefix or msg.startswith(prefix):
                return msg[:300]
    return fallback


def _read_env(path: Path) -> dict[str, str]:
    values: dict[str, str] = {}
    if not path.is_file():
        return values
    for raw in path.read_text(encoding="utf-8").splitlines():
        line = raw.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        values[key.strip()] = value.strip().strip('"').strip("'")
    return values


CONVERSATION_DB = Path.home() / ".spectra-alpha2-conversations.sqlite3"


def _conversation_db() -> sqlite3.Connection:
    conn = sqlite3.connect(str(CONVERSATION_DB), timeout=10)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("""
        CREATE TABLE IF NOT EXISTS conversations (
            id TEXT PRIMARY KEY,
            title TEXT NOT NULL,
            created_at REAL NOT NULL,
            updated_at REAL NOT NULL
        )
    """)
    conn.execute("""
        CREATE TABLE IF NOT EXISTS messages (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            conversation_id TEXT NOT NULL REFERENCES conversations(id),
            role TEXT NOT NULL,
            content TEXT NOT NULL,
            timestamp REAL NOT NULL
        )
    """)
    # Chat responses can be a first-class chart type. Migration is additive;
    # existing conversations and their financial text are never rewritten.
    columns = {row[1] for row in conn.execute("PRAGMA table_info(messages)").fetchall()}
    if "kind" not in columns:
        conn.execute("ALTER TABLE messages ADD COLUMN kind TEXT NOT NULL DEFAULT 'text'")
    if "metadata" not in columns:
        conn.execute("ALTER TABLE messages ADD COLUMN metadata TEXT")
    conn.commit()
    return conn


def _list_conversations() -> list[dict]:
    conn = _conversation_db()
    try:
        rows = conn.execute(
            "SELECT id, title, created_at, updated_at FROM conversations ORDER BY updated_at DESC"
        ).fetchall()
        return [dict(r) for r in rows]
    finally:
        conn.close()


def _create_conversation(title: str = "New conversation") -> str:
    import uuid
    conv_id = str(uuid.uuid4())
    now = time.time()
    conn = _conversation_db()
    try:
        conn.execute(
            "INSERT INTO conversations (id, title, created_at, updated_at) VALUES (?, ?, ?, ?)",
            (conv_id, title, now, now),
        )
        conn.commit()
        return conv_id
    finally:
        conn.close()


def _get_messages(conversation_id: str) -> list[dict]:
    conn = _conversation_db()
    try:
        rows = conn.execute(
            "SELECT role, content, timestamp, kind, metadata FROM messages "
            "WHERE conversation_id = ? ORDER BY id",
            (conversation_id,),
        ).fetchall()
        return [dict(r) for r in rows]
    finally:
        conn.close()


def _add_message(conversation_id: str, role: str, content: str, *,
                 kind: str = "text", metadata: dict | None = None) -> None:
    now = time.time()
    conn = _conversation_db()
    try:
        conn.execute(
            "INSERT INTO messages (conversation_id, role, content, timestamp, kind, metadata) "
            "VALUES (?, ?, ?, ?, ?, ?)",
            (conversation_id, role, content, now, kind,
             json.dumps(metadata, sort_keys=True) if metadata is not None else None),
        )
        conn.execute(
            "UPDATE conversations SET updated_at = ? WHERE id = ?",
            (now, conversation_id),
        )
        conn.commit()
    finally:
        conn.close()


def _delete_conversation(conversation_id: str) -> None:
    conn = _conversation_db()
    try:
        conn.execute("DELETE FROM messages WHERE conversation_id = ?", (conversation_id,))
        conn.execute("DELETE FROM conversations WHERE id = ?", (conversation_id,))
        conn.commit()
    finally:
        conn.close()


def _api_health() -> dict:
    api_env = _read_env(API_ENV)
    core_env = _read_env(CORE_ENV)
    paper_flags = (
        api_env.get("SPECTRA_PAPER_ONLY") == "true"
        and api_env.get("SPECTRA_ALLOW_LIVE_EXECUTION") == "false"
        and api_env.get("SPECTRA_PAPER_CONNECTORS") == "kraken_paper_trade"
        and core_env.get("SPECTRA_PAPER_ONLY") == "true"
        and core_env.get("SPECTRA_ALLOW_LIVE_EXECUTION") == "false"
    )
    username, password = api_env.get("USERNAME", ""), api_env.get("PASSWORD", "")
    if not username or not password:
        return {"online": False, "paper_flags_valid": paper_flags, "detail": "Local API credentials unavailable"}
    request = urllib.request.Request(API_HEALTH_URL)
    token = base64.b64encode(f"{username}:{password}".encode()).decode("ascii")
    request.add_header("Authorization", f"Basic {token}")
    try:
        with urllib.request.urlopen(request, timeout=3) as response:
            body = response.read(65536).decode("utf-8", errors="replace")
            try:
                detail = json.loads(body)
            except json.JSONDecodeError:
                detail = body[:500]
            return {
                "online": response.status == 200,
                "http_status": response.status,
                "paper_flags_valid": paper_flags,
                "detail": detail,
            }
    except (OSError, urllib.error.URLError, TimeoutError):
        return {"online": False, "paper_flags_valid": paper_flags,
                "detail": "API health unavailable", "health_url": API_HEALTH_URL}


# A busy paper Core can take >12s to build its read-only status snapshot.
# Dashboard uses a shorter timeout plus cache to avoid watchdog disconnects.
CORE_STATUS_TIMEOUT_SECONDS = int(os.environ.get("SPECTRA_DESKTOP_CORE_STATUS_TIMEOUT_SECONDS", "12"))
_CORE_STATUS_CACHE: dict = {"at": 0.0, "ok": False, "payload": {}, "error": ""}
_CORE_STATUS_CACHE_TTL_SECONDS = float(os.environ.get("SPECTRA_DESKTOP_CORE_STATUS_CACHE_TTL_SECONDS", "15"))


def _core_status() -> dict:
    now = time.time()
    if now - float(_CORE_STATUS_CACHE.get("at") or 0) < _CORE_STATUS_CACHE_TTL_SECONDS:
        if _CORE_STATUS_CACHE.get("ok"):
            return dict(_CORE_STATUS_CACHE.get("payload") or {})
        raise RuntimeError(str(_CORE_STATUS_CACHE.get("error") or "Core status unavailable"))
    result = subprocess.run(
        _container_command("exec", "spectra-alpha2-core", "python", "-m", "spectra_alpha2", "status"),
        capture_output=True,
        text=True,
        timeout=CORE_STATUS_TIMEOUT_SECONDS,
        check=False,
    )
    if result.returncode:
        detail = (result.stderr or result.stdout or "Core status command failed").strip()[-1200:]
        # Add container state for actionable diagnosis.
        try:
            state = subprocess.run(
                _container_command("inspect", "--format", "{{.State.Status}}", "spectra-alpha2-core"),
                capture_output=True, text=True, timeout=5, check=False,
            )
            st = (state.stdout or state.stderr or "").strip()
            if st:
                detail = f"{detail} (container state: {st})"
        except Exception:
            pass
        _CORE_STATUS_CACHE.update({"at": now, "ok": False, "error": detail})
        raise RuntimeError(detail)
    payload = json.loads(result.stdout)
    if not isinstance(payload, dict):
        err = "Core status response was not a JSON object"
        _CORE_STATUS_CACHE.update({"at": now, "ok": False, "error": err})
        raise RuntimeError(err)
    _CORE_STATUS_CACHE.update({"at": now, "ok": True, "payload": payload, "error": ""})
    return dict(payload)


_CYCLE_CACHE: dict = {"at": 0.0, "value": {}}


def _last_cycle() -> dict:
    """Last completed portfolio cycle. Prefer authoritative cycle status file; fall back to logs."""
    now = time.time()
    if now - _CYCLE_CACHE["at"] < 15 and isinstance(_CYCLE_CACHE.get("value"), dict) and _CYCLE_CACHE["value"]:
        return dict(_CYCLE_CACHE["value"])
    value = _cycle_status()
    if isinstance(value, dict) and value:
        _CYCLE_CACHE.update({"at": now, "value": value})
        return dict(value)
    _CYCLE_CACHE["at"] = now
    try:
        result = subprocess.run(
            _container_command("logs", "--tail", "2000", "spectra-alpha2-core"),
            capture_output=True, text=True, timeout=8, check=False,
        )
        log_text = (result.stdout or "") + "\n" + (result.stderr or "")
        matches = re.findall(r"portfolio cycle:\s*(\{[^}]*\})", log_text)
        for raw in reversed(matches):
            try:
                parsed = json.loads(raw)
                if isinstance(parsed, dict):
                    _CYCLE_CACHE["value"] = parsed
                    break
            except json.JSONDecodeError:
                continue
    except (OSError, subprocess.SubprocessError, ValueError):
        pass
    cached = _CYCLE_CACHE.get("value")
    return dict(cached) if isinstance(cached, dict) else {}


def _policy_from_env() -> dict:
    env = _read_env(CORE_ENV)
    return {
        "min_quote_volume_24h": env.get("SPECTRA_MIN_QUOTE_VOLUME_24H", "100000"),
        "max_spread_fraction": env.get("SPECTRA_MAX_SPREAD_FRACTION", "0.01"),
        "max_slippage_fraction": env.get("SPECTRA_MAX_SLIPPAGE_FRACTION", "0.005"),
        "max_positions": env.get("SPECTRA_MAX_POSITIONS", "74"),
    }


PORTFOLIO_CACHE: dict = {"at": 0.0, "value": None}
LEDGER_CACHE: dict = {"at": 0.0, "value": None}
MARKET_CACHE: dict = {"at": 0.0, "value": None}

# Live Kraken public WS cache for dashboard valuation. Public data only.
_WS = KrakenPublicWS()
_WS_LOOP: asyncio.AbstractEventLoop | None = None
_WS_THREAD: threading.Thread | None = None
_WS_LOCK = threading.Lock()
_WS_LISTENERS: set = set()
_SSE_CLIENTS: set[queue.Queue] = set()
_SSE_LOCK = threading.Lock()
_RESET_LOCK = threading.Lock()
_RESET_IN_PROGRESS = False


def _sse_publish(event: str, data: dict) -> None:
    msg = f"event: {event}\ndata: {json.dumps(data, default=str)}\n\n"
    with _SSE_LOCK:
        dead = []
        for q in list(_SSE_CLIENTS):
            try:
                q.put_nowait(msg)
            except Exception:
                dead.append(q)
        for q in dead:
            _SSE_CLIENTS.discard(q)


def _on_ws_tick(snap) -> None:
    _sse_publish("ticker", {
        "pair": snap.pair, "price": snap.price, "bid": snap.bid, "ask": snap.ask,
        "timestamp": snap.timestamp, "source": snap.source,
    })


def _ws_status() -> dict:
    try:
        return _WS.status()
    except Exception:
        return {"state": "STALE", "connected": False, "last_error": "WebSocket status unavailable", "subscriptions": [], "updates": 0}


_CYCLE_STATUS_CACHE: dict = {"at": 0.0, "value": {}}


def _is_cycle_report(payload: object) -> bool:
    return isinstance(payload, dict) and any(
        k in payload for k in ("discovered_markets", "eligible_markets", "stages", "cycle_id", "market_data_freshness")
    )


def _cycle_status() -> dict:
    now = time.time()
    if now - float(_CYCLE_STATUS_CACHE.get("at") or 0) < 10:
        cached = _CYCLE_STATUS_CACHE.get("value")
        if _is_cycle_report(cached):
            return dict(cached)
    for path in ("/tmp/spectra_alpha2_cycle_status.json", os.path.join(os.getcwd(), ".spectra_alpha2_cycle_status.json")):
        try:
            with open(path, encoding="utf-8") as handle:
                payload = json.load(handle)
            if _is_cycle_report(payload):
                _CYCLE_STATUS_CACHE.update({"at": now, "value": payload})
                return dict(payload)
        except Exception:
            continue
    # Host desktop cannot read container /tmp; fetch from core container.
    try:
        result = subprocess.run(
            _container_command("exec", "spectra-alpha2-core", "cat", "/tmp/spectra_alpha2_cycle_status.json"),
            capture_output=True, text=True, timeout=5, check=False,
        )
        if result.returncode == 0 and result.stdout.strip():
            payload = json.loads(result.stdout)
            if _is_cycle_report(payload):
                _CYCLE_STATUS_CACHE.update({"at": now, "value": payload})
                return dict(payload)
    except Exception:
        pass
    cached = _CYCLE_STATUS_CACHE.get("value")
    return dict(cached) if _is_cycle_report(cached) else {}


def _ensure_ws_started() -> None:
    global _WS_LOOP, _WS_THREAD
    if os.environ.get("SPECTRA_DISABLE_KRAKEN_WS") == "true" or os.environ.get("PYTEST_CURRENT_TEST"):
        return
    with _WS_LOCK:
        if _WS_THREAD and _WS_THREAD.is_alive():
            return
        loop = asyncio.new_event_loop()
        _WS_LOOP = loop
        try:
            _WS.add_listener(_on_ws_tick)
        except Exception:
            pass

        def runner() -> None:
            asyncio.set_event_loop(loop)
            loop.run_until_complete(_WS.ensure_started())
            loop.run_forever()

        t = threading.Thread(target=runner, name="spectra-kraken-ws", daemon=True)
        _WS_THREAD = t
        t.start()


def _ws_subscribe(pairs: list[str]) -> None:
    if not pairs:
        return
    _ensure_ws_started()
    loop = _WS_LOOP
    if loop is None:
        return
    fut = asyncio.run_coroutine_threadsafe(_WS.set_subscriptions(pairs), loop)
    try:
        fut.result(timeout=2)
    except Exception:
        pass


def _merged_tickers(rest_tickers: dict[str, dict]) -> dict[str, dict]:
    """Overlay fresh WS prices onto REST tickers without fabricating data."""
    merged = {k: dict(v) for k, v in (rest_tickers or {}).items() if isinstance(v, dict)}
    try:
        ws = _WS.snapshot_tickers()
    except Exception:
        ws = {}
    now = time.time()
    for pair, snap in ws.items():
        ts = float(snap.get("timestamp") or 0)
        age = now - ts if ts else None
        if age is not None and age > 30:
            continue  # stale WS price not used as live
        existing = merged.get(pair, {})
        existing_ts = float(existing.get("timestamp") or 0)
        if ts >= existing_ts:
            merged[pair] = {**existing, **snap, "timestamp": ts, "source": "ws"}
    return merged


def _core_db_path() -> Path:
    result = subprocess.run(
        _container_command("volume", "inspect", "spectra-alpha2_spectra-alpha2-core-data",
                           "--format", "{{.Mountpoint}}"),
        capture_output=True, text=True, timeout=8, check=False,
    )
    mountpoint = (result.stdout or "").strip()
    if result.returncode or not mountpoint:
        raise RuntimeError("Core ledger volume is unavailable")
    return Path(mountpoint) / "spectra_alpha2.sqlite3"


def _ledger_snapshot() -> dict:
    """Read-only ledger view. Never mutates or repairs state."""
    now = time.time()
    if now - LEDGER_CACHE["at"] < 3 and LEDGER_CACHE["value"] is not None:
        return LEDGER_CACHE["value"]
    path = _core_db_path()
    connection = sqlite3.connect(path.as_uri() + "?mode=ro", uri=True, timeout=5)
    connection.row_factory = sqlite3.Row
    try:
        has_pools = connection.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='pools'").fetchone()
        pools = [dict(row) for row in connection.execute("SELECT * FROM pools ORDER BY pool_id")] if has_pools else []
        lots = [dict(row) for row in connection.execute("SELECT * FROM position_lots")]
        positions = {row["position_id"]: dict(row) for row in connection.execute("SELECT * FROM positions")}
        reservations = {row["reservation_id"]: dict(row)
                        for row in connection.execute("SELECT * FROM reservations")}
        has_exit_auths = connection.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='exit_authorizations'").fetchone()
        exit_auths = [dict(row) for row in connection.execute(
            "SELECT * FROM exit_authorizations ORDER BY created_at DESC")] if has_exit_auths else []
        exceptions = [dict(row) for row in connection.execute(
            "SELECT event_type,entity_id,payload,occurred_at FROM events "
            "WHERE event_type IN ('RESERVATION_RELEASED','FILL_SETTLED','ORDER_ID_BOUND',"
            "'AUTHORIZATION_CONSUMED','RECOVERY_RESERVED','VCAP_SHARD_ACTIVATED',"
            "'VCAP_SHARD_RECYCLED','POSITION_FLAGGED_MANUAL_REVIEW',"
            "'RESERVATION_EXPIRED','EXIT_SUBMISSION_FAILED','EXIT_ORDER_REPLACED',"
            "'EXIT_RECOVERY_BLOCKED','EXIT_RECOVERY_QUARANTINED') "
            "ORDER BY occurred_at DESC LIMIT 500")]
        has_steps = connection.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='position_steps'").fetchone()
        has_shards = connection.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='vcap_shards'").fetchone()
        has_dispatches = connection.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='recovery_dispatches'").fetchone()
        has_exit_dispatches = connection.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='exit_dispatches'").fetchone()
        has_vacancy_slots = connection.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='vacancy_slots'").fetchone()
        steps = [dict(row) for row in connection.execute("SELECT * FROM position_steps")] if has_steps else []
        shards = [dict(row) for row in connection.execute("SELECT * FROM vcap_shards")] if has_shards else []
        recovery_dispatches = [dict(row) for row in connection.execute(
            "SELECT * FROM recovery_dispatches ORDER BY updated_at DESC LIMIT 500")] if has_dispatches else []
        exit_dispatches = [dict(row) for row in connection.execute(
            "SELECT * FROM exit_dispatches ORDER BY updated_at DESC LIMIT 500")] if has_exit_dispatches else []
        vacancy_slots = [dict(row) for row in connection.execute(
            "SELECT * FROM vacancy_slots ORDER BY slot_id LIMIT 200")] if has_vacancy_slots else []
    finally:
        connection.close()
    value = {"lots": lots, "positions": positions, "reservations": reservations,
             "exit_authorizations": exit_auths,
             "events": exceptions, "steps": steps, "shards": shards, "pools": pools,
             "recovery_dispatches": recovery_dispatches,
             "exit_dispatches": exit_dispatches, "vacancy_slots": vacancy_slots}
    LEDGER_CACHE["value"] = value
    LEDGER_CACHE["at"] = now
    return value


def _api_base_url() -> str:
    return API_HEALTH_URL.split("/spectra/health")[0]


def _api_credentials() -> tuple[str, str]:
    env = _read_env(API_ENV)
    return env.get("USERNAME", ""), env.get("PASSWORD", "")


def _api_get(path: str, *, timeout: int = 10) -> dict:
    username, password = _api_credentials()
    request = urllib.request.Request(_api_base_url() + path)
    token = base64.b64encode(f"{username}:{password}".encode()).decode("ascii")
    request.add_header("Authorization", "Basic " + token)
    with urllib.request.urlopen(request, timeout=timeout) as response:
        return json.loads(response.read().decode("utf-8"))


def _api_post_json(path: str, payload: dict, *, timeout: int = 10) -> dict:
    username, password = _api_credentials()
    request = urllib.request.Request(
        _api_base_url() + path, data=json.dumps(payload).encode("utf-8"),
        headers={"Authorization": "Basic " + base64.b64encode(f"{username}:{password}".encode()).decode("ascii"),
                 "Content-Type": "application/json"}, method="POST")
    with urllib.request.urlopen(request, timeout=timeout) as response:
        return json.loads(response.read().decode("utf-8"))


def _market_tickers() -> dict[str, dict]:
    now = time.time()
    if now - MARKET_CACHE["at"] < 15 and MARKET_CACHE["value"] is not None:
        return _merged_tickers(MARKET_CACHE["value"])
    try:
        payload = _api_get("/market-data/tickers", timeout=10)
        tickers = (payload.get("tickers") or {}).get("kraken_paper_trade") or {}
        if isinstance(tickers, dict):
            MARKET_CACHE["value"] = tickers
            MARKET_CACHE["at"] = now
    except Exception:
        base = MARKET_CACHE["value"] if isinstance(MARKET_CACHE.get("value"), dict) else {}
        merged = _merged_tickers(base)
        has_ws = any(isinstance(v, dict) and v.get("source") == "ws" for v in merged.values())
        if base or has_ws:
            return merged
        raise
    base = MARKET_CACHE["value"] if isinstance(MARKET_CACHE.get("value"), dict) else {}
    return _merged_tickers(base)


def _connector_orders() -> list[dict]:
    try:
        payload = _api_post_json("/trading/orders/search", {
            "account_names": ["master_account"], "connector_names": ["kraken_paper_trade"],
            "limit": 500,
        }, timeout=10)
        return list(payload.get("data") or [])
    except (OSError, ValueError, urllib.error.URLError):
        return []


def _portfolio_concentration(summary: dict) -> str:
    """Exact Decimal ratio from authoritative totals, never display strings."""
    invested = portfolio.strict_dec(summary.get("_invested"), "invested cost basis")
    value = portfolio.strict_dec(summary.get("_value"), "market value")
    if value <= 0:
        return "0"
    return str(invested / value)


def reset_preview_payload() -> dict:
    """Read-only preview. Destructive reset is NOT executed."""
    ledger = _ledger_snapshot()
    positions = ledger.get("positions", {})
    reservations = ledger.get("reservations", {})
    lots = ledger.get("lots", [])
    steps = ledger.get("steps", [])
    events = ledger.get("events", [])
    open_positions = [p for p in positions.values() if str(p.get("status")) in {"OPEN","RESERVED"}]
    pending_res = [r for r in reservations.values() if str(r.get("status")) in {"RESERVED","SUBMITTED"}]
    exits = ledger.get("exit_authorizations", [])
    pending_exits = [e for e in exits if str(e.get("status")) in {"AUTHORIZED","SUBMITTED","PENDING","PARTIALLY_FILLED"}]
    pools = ledger.get("pools", [])
    return {
        "feature": "RESET PAPER TRADING STATE — $25,000 PAPER ACCOUNT",
        "destructive_execution_allowed": True,
        "paper_only_required": True,
        "live_execution_must_be_disabled": True,
        "confirmation_phrase_required": PAPER_RESET_CONFIRMATION,
        "endpoint": "/api/paper/reset",
        "starting_capital_usd": "25000.00",
        "new_session_state": {
            "positions": 0, "occupied_slots": 0, "open_orders": 0, "pending_entries": 0,
            "pending_exits": 0, "reservations": 0, "committed_capital": "0.00",
            "dca_completed": 0, "vcap_fragments": 0, "realized_pnl": "0.00",
            "unrealized_pnl": "0.00", "vacancy_timers": 0,
        },
        "target": {
            "paper_account": "master_account",
            "connector": "kraken_paper_trade",
            "paper_only": os.environ.get("SPECTRA_PAPER_ONLY","true").lower()=="true",
            "live_execution": os.environ.get("SPECTRA_ALLOW_LIVE_EXECUTION","false").lower()=="true",
        },
        "will_clear_paper_session_state": [
            "positions","position_lots","reservations","position_steps","vcap_shards",
            "events","pending_exit_authorizations","recovery/scheduler state","vacancy timers",
            "portfolio/accounting derived state for reset paper session",
        ],
        "will_preserve": [
            "source code","application configuration","API credentials/connectivity config",
            "discovery/risk settings","CapitalGovernor policy/config","paper-only protections",
            "DCA/VCAP strategy configuration","take-profit configuration","dashboard preferences",
        ],
        "current_state_preview": {
            "positions_total": len(positions),
            "open_or_reserved_positions": len(open_positions),
            "lots": len(lots),
            "reservations_total": len(reservations),
            "pending_reservations": len(pending_res),
            "exit_authorizations_total": len(exits),
            "pending_exit_authorizations": len(pending_exits),
            "steps": len(steps),
            "events": len(events),
            "pools": pools,
        },
        "exchange_side_reset": {
            "supported": "BEST_EFFORT",
            "note": "Reset attempts best-effort cancellation of open kraken_paper_trade orders via Hummingbot API. Connector-side state may require verification; local Core ledger reset is reported separately from connector results.",
        },
    }


PAPER_RESET_CONFIRMATION = "RESET PAPER TRADING STATE"
PAPER_RESET_DISPOSABLE_TABLES = [
    "shared_fills", "shared_dispatches",
    "exit_fill_evidence", "exit_dispatches", "exit_authorizations",
    "fill_evidence",
    "recovery_dispatch_events", "recovery_dispatches",
    "position_steps", "vcap_shards", "vcap_shard_slots",
    "pool_ledger", "position_lots", "reservations", "positions",
    "vacancy_slots", "events",
]
PAPER_RESET_PRESERVE_TABLES = ["pools", "app_meta", "sqlite_sequence"]


def _paper_reset_audit_path() -> Path:
    return Path.home() / ".spectra-alpha2-paper-reset-audit.jsonl"


def _record_paper_reset_audit(entry: dict) -> None:
    path = _paper_reset_audit_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a", encoding="utf-8") as fh:
        fh.write(json.dumps(entry, default=str) + "\n")


def execute_paper_reset(*, confirmation: str, requested_by: str = "desktop_ui") -> dict:
    """Explicit, paper-only, Core-ledger reset. Preserves schema/config/credentials/source."""
    if confirmation != PAPER_RESET_CONFIRMATION:
        raise ValueError(f"Confirmation phrase must be exactly: {PAPER_RESET_CONFIRMATION}")
    env_file = _read_env(CORE_ENV) if 'CORE_ENV' in globals() else {}
    paper_only = os.environ.get("SPECTRA_PAPER_ONLY", env_file.get("SPECTRA_PAPER_ONLY", "true")).lower() == "true"
    live_allowed = os.environ.get("SPECTRA_ALLOW_LIVE_EXECUTION", env_file.get("SPECTRA_ALLOW_LIVE_EXECUTION", "false")).lower() == "true"
    execution_mode = str(os.environ.get("SPECTRA_EXECUTION_MODE", env_file.get("SPECTRA_EXECUTION_MODE", ""))).strip().upper()
    connector = "kraken_paper_trade"
    if not paper_only:
        raise RuntimeError("PAPER_ONLY_REQUIRED: reset refused because SPECTRA_PAPER_ONLY is not true")
    if live_allowed:
        raise RuntimeError("LIVE_EXECUTION_REJECTED: reset refused because SPECTRA_ALLOW_LIVE_EXECUTION is true")
    if execution_mode not in {"CONNECTED_PAPER_EXECUTION", "CONNECTED_READ_ONLY", "ISOLATED_PAPER_TEST"}:
        # last resort: inspect running core container env
        try:
            insp = subprocess.run(_container_command("exec", "spectra-alpha2-core", "env"), capture_output=True, text=True, timeout=10, check=False)
            for line in (insp.stdout or "").splitlines():
                if line.startswith("SPECTRA_EXECUTION_MODE="):
                    execution_mode = line.split("=",1)[1].strip().upper()
                    break
        except Exception:
            pass
    if execution_mode not in {"CONNECTED_PAPER_EXECUTION", "CONNECTED_READ_ONLY", "ISOLATED_PAPER_TEST"}:
        raise RuntimeError(f"UNSAFE_EXECUTION_MODE: reset refused for execution mode {execution_mode or 'UNKNOWN'}")
    if not _RESET_LOCK.acquire(blocking=False):
        raise RuntimeError("RESET_ALREADY_IN_PROGRESS")
    global _RESET_IN_PROGRESS
    try:
        if _RESET_IN_PROGRESS:
            raise RuntimeError("RESET_ALREADY_IN_PROGRESS")
        _RESET_IN_PROGRESS = True
        started = time.time()
        audit = {
            "event": "PAPER_RESET_STARTED",
            "at": started,
            "requested_by": requested_by,
            "execution_mode": execution_mode,
            "connector": connector,
        }
        _record_paper_reset_audit(audit)

        # Pause/stop Core to prevent races.
        stop = subprocess.run(
            _container_command("stop", "spectra-alpha2-core"),
            capture_output=True, text=True, timeout=60, check=False,
        )
        stop_out = ((stop.stdout or "") + "\n" + (stop.stderr or "")).strip()[-2000:]

        try:
            db_path = _core_db_path()
            if not db_path.exists():
                raise RuntimeError(f"Core DB missing: {db_path}")
            backup_dir = Path.home() / ".spectra-alpha2-backups" / "paper-resets"
            backup_dir.mkdir(parents=True, exist_ok=True)
            backup_path = backup_dir / f"spectra_alpha2.pre_paper_reset.{int(started)}.sqlite3"
            shutil.copy2(db_path, backup_path)
            for suffix in ("-wal", "-shm"):
                p = Path(str(db_path) + suffix)
                if p.exists():
                    shutil.copy2(p, Path(str(backup_path) + suffix))

            conn = sqlite3.connect(str(db_path), timeout=30)
            conn.row_factory = sqlite3.Row
            try:
                conn.execute("PRAGMA foreign_keys=OFF")
                conn.execute("BEGIN IMMEDIATE")
                existing = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()}
                cleared = {}
                for table in PAPER_RESET_DISPOSABLE_TABLES:
                    if table in existing:
                        count = conn.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0]
                        conn.execute(f"DELETE FROM {table}")
                        cleared[table] = int(count)
                pool_reset = []
                if "pools" in existing:
                    conn.execute("UPDATE pools SET reserved='0', spent='0', recovered='0' WHERE pool_id='INITIAL'")
                    conn.execute("UPDATE pools SET reserved='0', spent='0', recovered='0' WHERE pool_id='RECOVERY'")
                    conn.execute("UPDATE pools SET budget='6250' WHERE pool_id='INITIAL'")
                    conn.execute("UPDATE pools SET budget='18750' WHERE pool_id='RECOVERY'")
                    pool_reset = [dict(r) for r in conn.execute("SELECT pool_id,budget,reserved,spent,recovered FROM pools ORDER BY pool_id").fetchall()]
                if "sqlite_sequence" in existing:
                    for table in PAPER_RESET_DISPOSABLE_TABLES:
                        if table in existing:
                            conn.execute("DELETE FROM sqlite_sequence WHERE name=?", (table,))
                if "app_meta" in existing:
                    now = time.time()
                    conn.execute("INSERT OR REPLACE INTO app_meta(key,value,updated_at) VALUES(?,?,?)", ("last_paper_reset_at", str(now), now))
                    conn.execute("INSERT OR REPLACE INTO app_meta(key,value,updated_at) VALUES(?,?,?)", ("paper_session_started_at", str(now), now))
                    conn.execute("INSERT OR REPLACE INTO app_meta(key,value,updated_at) VALUES(?,?,?)", ("paper_session_starting_capital_usd", "25000", now))
                    conn.execute("INSERT OR REPLACE INTO app_meta(key,value,updated_at) VALUES(?,?,?)", ("paper_session_id", str(__import__("uuid").uuid4()), now))
                if "events" in existing:
                    conn.execute(
                        "INSERT INTO events(event_type,entity_id,payload,occurred_at) VALUES(?,?,?,?)",
                        ("PAPER_TRADING_RESET", "paper_reset", json.dumps({
                            "at": time.time(), "requested_by": requested_by, "confirmation": PAPER_RESET_CONFIRMATION,
                            "cleared": cleared, "backup_path": str(backup_path), "execution_mode": execution_mode,
                        }, default=str), time.time()),
                    )
                conn.commit()
            except Exception:
                conn.rollback()
                raise
            finally:
                conn.close()
        except Exception:
            # Best-effort restart to avoid leaving Core stopped on reset failure.
            try:
                subprocess.run(_container_command("start", "spectra-alpha2-core"), capture_output=True, text=True, timeout=60, check=False)
            except Exception:
                pass
            raise

        # Best-effort connector-side reset: cancel open paper orders if API available.
        connector_reset = {"attempted": False, "cancelled": 0, "errors": [], "supported": "BEST_EFFORT"}
        try:
            orders = _connector_orders()
            connector_reset["attempted"] = True
            open_orders = [o for o in orders if str(o.get("status","")).upper() in {"OPEN","PENDING","SUBMITTED","PARTIALLY_FILLED","WORKING"}]
            for o in open_orders:
                oid = o.get("client_order_id") or o.get("order_id") or o.get("id")
                if not oid:
                    continue
                try:
                    _api_post_json("/trading/orders/cancel", {
                        "account_name": "master_account",
                        "connector_name": "kraken_paper_trade",
                        "client_order_id": str(oid),
                    }, timeout=15)
                    connector_reset["cancelled"] += 1
                except Exception:
                    connector_reset["errors"].append("connector cancel failed")
        except Exception:
            connector_reset["errors"].append("connector reset unavailable")

        # Restart Core
        start = subprocess.run(
            _container_command("start", "spectra-alpha2-core"),
            capture_output=True, text=True, timeout=60, check=False,
        )
        start_out = ((start.stdout or "") + "\n" + (start.stderr or "")).strip()[-2000:]
        time.sleep(5)
        core_ok = _core_status_online()

        result = {
            "ok": bool(start.returncode == 0),
            "paper_only": True,
            "live_execution": False,
            "connector": connector,
            "execution_mode": execution_mode,
            "reset_confirmation": PAPER_RESET_CONFIRMATION,
            "backup_path": str(backup_path),
            "cleared": cleared,
            "preserved": ["schema", "app_meta_keys_updated", "pools_reinitialized", "source_code", "config", "credentials", "model_registry", "reset_audit_log"],
            "pools": pool_reset,
            "connector_reset": connector_reset,
            "core_stop": {"returncode": stop.returncode, "output": stop_out},
            "core_start": {"returncode": start.returncode, "output": start_out, "core_online": core_ok},
            "completed_at": time.time(),
        }
        _record_paper_reset_audit({"event": "PAPER_RESET_COMPLETED", **result})
        return result
    finally:
        _RESET_IN_PROGRESS = False
        _RESET_LOCK.release()


def portfolio_payload() -> dict:
    """Read-only portfolio valuation with explicit data-quality states."""
    errors = []
    try:
        ledger = _ledger_snapshot()
    except (OSError, sqlite3.Error, RuntimeError, subprocess.SubprocessError):
        errors.append("Core ledger unavailable")
        ledger = {"lots": [], "positions": {}, "reservations": {}, "exit_authorizations": [],
                  "events": [], "steps": [], "shards": [], "pools": []}
    # Subscribe WS to all assets with active/held lots or pending exits/reservations.
    active_pairs = sorted({
        str(lot.get("asset_id")) for lot in ledger.get("lots", [])
        if portfolio.dec(lot.get("remaining_quantity")) > 0 or portfolio.dec(lot.get("filled_quantity")) > 0
    } | {
        str(r.get("asset_id")) for r in ledger.get("reservations", {}).values()
        if str(r.get("status")) in {"RESERVED", "SUBMITTED"}
    } | {
        str(e.get("asset_id")) for e in ledger.get("exit_authorizations", [])
        if str(e.get("status")) in {"AUTHORIZED", "SUBMITTED", "PENDING", "PARTIALLY_FILLED"}
    })
    try:
        _ws_subscribe(active_pairs)
    except Exception:
        pass
    try:
        tickers = _market_tickers()
    except Exception:
        errors.append("Market prices unavailable")
        tickers = {}
    orders = {str(order.get("order_id")): order for order in _connector_orders()}
    for reservation in ledger.get("reservations", {}).values():
        order = orders.get(str(reservation.get("order_id") or ""))
        if not order:
            continue
        status = str(order.get("status") or "")
        if reservation.get("status") == "RELEASED" and status in {"FILLED", "PARTIALLY_FILLED"}:
            reservation["reconciliation_exception"] = True
        if reservation.get("status") == "SUBMITTED" and status in {"PARTIALLY_FILLED", "OPEN"}:
            reservation["uncertain"] = True
    rows = portfolio.build_rows(
        ledger["lots"], ledger.get("positions", {}), ledger.get("reservations", {}), tickers)
    steps_by_position: dict[str, list[dict]] = {}
    for step in ledger.get("steps", []):
        item = dict(step)
        item["stage"] = str(step.get("stage") or step.get("action_type") or "")
        steps_by_position.setdefault(str(step.get("position_id")), []).append(item)
    shards_by_position: dict[str, list[dict]] = {}
    for shard in ledger.get("shards", []):
        shards_by_position.setdefault(str(shard.get("position_id")), []).append(shard)
    for row in rows:
        step_rows = steps_by_position.get(row["position_id"], [])
        shard_rows = shards_by_position.get(row["position_id"], [])
        completed_dca = sorted(step["step_id"] for step in step_rows
                               if step["stage"] == "DCA" and str(step["status"]).upper()
                               in {"FILLED", "ACTIVE", "RESOLVED", "RECYCLED"})
        completed_vcap = sorted(step["step_id"] for step in step_rows
                                if step["stage"] != "DCA" and str(step["status"]).upper()
                                in {"FILLED", "ACTIVE", "RESOLVED", "RECYCLED"})
        active_stage = next((str(step["stage"]) for step in reversed(step_rows)
                             if str(step["status"]).upper() in {"RESERVED", "SUBMITTED", "FILLED", "ACTIVE"}), None)
        row["dca_steps_completed"] = completed_dca
        row["vcap_steps_completed"] = completed_vcap
        row["vcap_stage"] = active_stage or "none"
        row["active_shards"] = len([s for s in shard_rows
                                    if str(s["status"]).upper() in {"RESERVED", "SUBMITTED", "FILLED", "ACTIVE"}])
        row["governor_reason"] = ("authorized" if any(step["step_id"] in completed_dca + completed_vcap
                                  for step in step_rows) else "no active recovery proposal")
        # Estimated exit fee and net after fees (presentation-only estimate).
        mv = row.get("_value")
        basis = row.get("_basis")
        held = portfolio.dec(row.get("numeric", {}).get("quantity"))
        fresh = str(row.get("price_availability")) == "fresh"
        has_pending_exit = portfolio.dec(row.get("reserved_exit_quantity")) > 0
        if mv is not None and basis is not None and basis > 0:
            est_exit_fee = Decimal(str(mv)) * Decimal("0.004")
            net_after = Decimal(str(mv)) - Decimal(str(basis)) - est_exit_fee
            net_ret_pct = (net_after / Decimal(str(basis))) * Decimal("100")
            row["estimated_exit_fee"] = portfolio.fmt(est_exit_fee, 8)
            row["net_after_fees_est"] = portfolio.fmt(net_after, 8)
            row["net_return_pct"] = f"{net_ret_pct:+.4f}%"
            row["exit_threshold_pct"] = "+1.7400%"
            if held <= 0:
                eligibility = "NOT_APPLICABLE"
            elif not fresh:
                eligibility = "EXIT_BLOCKED_STALE_PRICE"
            elif has_pending_exit:
                eligibility = "EXIT_SUBMITTED_OR_PENDING"
            elif net_ret_pct >= Decimal("1.74"):
                eligibility = "EXIT_ELIGIBLE"
            else:
                eligibility = "BELOW_THRESHOLD"
            row["exit_eligibility"] = eligibility
            row["numeric"]["estimated_exit_fee"] = float(est_exit_fee)
            row["numeric"]["net_after_fees_est"] = float(net_after)
            row["numeric"]["net_return_pct"] = float(net_ret_pct)
        else:
            row["estimated_exit_fee"] = "—"
            row["net_after_fees_est"] = "—"
            row["net_return_pct"] = "—"
            row["exit_threshold_pct"] = "+1.7400%"
            if held <= 0:
                row["exit_eligibility"] = "NOT_APPLICABLE"
            elif not fresh:
                row["exit_eligibility"] = "EXIT_BLOCKED_STALE_PRICE"
            else:
                row["exit_eligibility"] = "UNAVAILABLE"
            row["numeric"]["estimated_exit_fee"] = None
            row["numeric"]["net_after_fees_est"] = None
            row["numeric"]["net_return_pct"] = None
        row["last_price_update"] = row.get("price_timestamp")
    summary = portfolio.summarize(rows)
    stage_counts: dict[str, int] = {}
    for row in rows:
        stage = row.get("vcap_stage") or "none"
        stage_counts[stage] = stage_counts.get(stage, 0) + 1
    all_steps = [step for group in steps_by_position.values() for step in group]
    recovered_steps = len([step for step in all_steps
                           if step["stage"] != "DCA" and str(step["status"]).upper()
                           in {"RESOLVED", "RECYCLED"}])
    attempted_steps = len([step for step in all_steps if step["stage"] != "DCA"])
    strategy = {
        "stage_counts": stage_counts,
        "dca_steps_completed": len([step for step in all_steps
                                    if step["stage"] == "DCA" and str(step["status"]).upper()
                                    in {"FILLED", "ACTIVE", "RESOLVED", "RECYCLED"}]),
        "vcap_steps_completed": recovered_steps,
        "vcap_success_rate": str(Decimal(recovered_steps) / Decimal(attempted_steps)
                                 if attempted_steps else Decimal("0")),
        "fees": summary["total_fees"],
        "realized": summary["realized"],
        "capital_recycled": str(next((pool["recovered"] for pool in ledger.get("pools", [])
                                      if pool.get("pool_id") == "INITIAL"), "0")),
        "concentration": _portfolio_concentration(summary),
        "positions_at_recovery_stage": stage_counts,
    }

    now = time.time()
    pending_exits = []
    for e in ledger.get("exit_authorizations", []):
        if str(e.get("status")) not in {"AUTHORIZED", "SUBMITTED", "PENDING", "PARTIALLY_FILLED"}:
            continue
        created = float(e.get("created_at") or 0)
        updated = float(e.get("updated_at") or 0)
        pending_exits.append({
            "lot_id": e.get("lot_id"), "exit_authorization_id": e.get("authorization_id"),
            "order_id": e.get("order_id"), "asset_id": e.get("asset_id"),
            "submission_timestamp": created, "last_reconciliation_timestamp": updated,
            "submitted_quantity": e.get("quantity"), "confirmed_filled_quantity": e.get("actual_quantity"),
            "remaining_quantity": str(max(Decimal(str(e.get("quantity") or 0)) - Decimal(str(e.get("actual_quantity") or 0)), Decimal("0"))),
            "average_execution_price": None, "fees": e.get("actual_fee"),
            "executor_status": e.get("status"), "last_error_or_rejection_reason": None,
            "current_reconciliation_state": e.get("status"),
            "age_seconds": max(0, now - created) if created else None,
        })

    reservation_rows = []
    events = ledger.get("events", []) or []
    events_by_entity: dict[str, list[dict]] = {}
    for ev in events:
        ent = str(ev.get("entity_id") or "")
        if ent:
            events_by_entity.setdefault(ent, []).append(ev)
    for r in ledger.get("reservations", {}).values():
        st = str(r.get("status"))
        if st not in {"RESERVED", "SUBMITTED"}:
            continue
        rid = str(r.get("reservation_id") or "")
        created = float(r.get("created_at") or 0)
        age = max(0, now - created) if created else None
        expires = float(r.get("expires_at") or 0)
        timeout_s = 120
        remaining_to_timeout = max(0, timeout_s - age) if age is not None else None
        order_id = r.get("order_id")
        ent_events = sorted(events_by_entity.get(rid, []), key=lambda e: float(e.get("occurred_at") or 0))
        last_transition = None
        last_dispatch_attempt = None
        last_recon = None
        last_failure = None
        for ev in ent_events:
            et = str(ev.get("event_type") or "")
            ts = ev.get("occurred_at")
            last_transition = {"event_type": et, "occurred_at": ts}
            if et in {"AUTHORIZATION_CONSUMED", "ORDER_ID_BOUND", "DISPATCH_RECEIPT_ISSUED", "BUY_SUBMITTED"}:
                last_dispatch_attempt = {"event_type": et, "occurred_at": ts}
            if "RECONCIL" in et.upper() or et in {"FILL_SETTLED", "EXIT_SETTLED"}:
                last_recon = {"event_type": et, "occurred_at": ts}
            if "FAIL" in et.upper() or "REJECT" in et.upper() or "UNCERTAIN" in et.upper():
                last_failure = {"event_type": et, "occurred_at": ts}
        reason = "awaiting submission"
        lifecycle_state = str(r.get("lifecycle_state") or "RESERVED_NO_DISPATCH")
        next_action = str(r.get("next_action") or "REVIEW_DISPATCH_EVIDENCE")
        if st == "SUBMITTED" and order_id:
            reason = "submitted; awaiting confirmed fill/reconciliation"
            if lifecycle_state in {"CAPITAL_RESERVED", "RESERVED_NO_DISPATCH", "DISPATCH_ATTEMPTED"}:
                lifecycle_state = "SUBMITTED_AWAITING_FILL_RECONCILIATION"
            if not r.get("next_action"):
                next_action = "RECONCILE_EXISTING_ORDER"
        elif st == "SUBMITTED":
            reason = "submitted status without order id; reconciliation required"
            if lifecycle_state in {"CAPITAL_RESERVED", "RESERVED_NO_DISPATCH"}:
                lifecycle_state = "SUBMITTED_MISSING_ORDER_BINDING"
            if not r.get("next_action"):
                next_action = "WAIT_FOR_AUTHORITATIVE_EVIDENCE"
        elif st == "RESERVED" and not order_id:
            reason = "reserved but no order submitted yet"
            if not r.get("lifecycle_state"):
                lifecycle_state = "RESERVED_NO_DISPATCH"
            if not r.get("next_action"):
                next_action = "REVIEW_NO_DISPATCH_EVIDENCE_BEFORE_ANY_MARKET_BUY"
        persisted_last_transition = {
            "state": r.get("lifecycle_state"),
            "occurred_at": r.get("last_transition_at"),
            "reason": r.get("last_transition_reason"),
        } if r.get("last_transition_at") or r.get("lifecycle_state") else last_transition
        persisted_dispatch_attempt = {
            "occurred_at": r.get("last_dispatch_at"),
            "attempt_count": int(r.get("dispatch_attempt_count") or 0),
            "dispatch_receipt_id": r.get("dispatch_receipt_id") or "",
        } if r.get("last_dispatch_at") or int(r.get("dispatch_attempt_count") or 0) > 0 else last_dispatch_attempt
        reservation_rows.append({
            "reservation_id": rid, "asset_id": r.get("asset_id"),
            "position_id": r.get("position_id"), "action_id": r.get("action_id"),
            "status": st, "lifecycle_state": lifecycle_state,
            "order_id": order_id, "created_at": created,
            "age_seconds": age, "expires_at": expires,
            "expiration_countdown_seconds": remaining_to_timeout,
            "reason_no_fill": reason,
            "last_successful_transition": persisted_last_transition,
            "last_dispatch_attempt": persisted_dispatch_attempt,
            "dispatch_receipt": r.get("dispatch_receipt_id") or "",
            "last_exchange_status": r.get("last_exchange_status") or ("UNKNOWN" if not order_id else "UNKNOWN"),
            "last_reconciliation_timestamp": r.get("last_reconciliation_at") or (last_recon or {}).get("occurred_at"),
            "confirmed_fill_quantity": r.get("actual_gross") if r.get("actual_gross") is not None else "0",
            "remaining_order_quantity": "UNKNOWN",
            "failure_or_blocking_reason": r.get("failure_reason") or (last_failure or {}).get("event_type") or reason,
            "next_required_action": next_action,
        })

    ws = _ws_status()
    # Canonical counts (single source of truth for API/dashboard).
    def _is_confirmed_holding(r: dict) -> bool:
        cls = str(r.get("classification") or "")
        qty = portfolio.dec(r.get("numeric", {}).get("quantity"))
        return qty > 0 and cls in {"CONFIRMED_OPEN_HOLDING", "PENDING_EXIT"}
    def _is_filled_lot(r: dict) -> bool:
        filled = portfolio.dec(r.get("filled_quantity"))
        return filled > 0 and str(r.get("classification") or "") != "RESERVED"
    confirmed_position_ids = {str(r.get("position_id")) for r in rows if _is_confirmed_holding(r)}
    confirmed_filled_positions = len(confirmed_position_ids)
    filled_lots = len([r for r in rows if _is_filled_lot(r)])
    partially_filled_entries = len([r for r in rows if str(r.get("classification") or "") == "CONFIRMED_OPEN_HOLDING" and str(r.get("state") or "") == "partially_filled"])
    closed_positions = len([r for r in rows if str(r.get("classification") or "") == "CLOSED"])
    protected_unknown = len([r for r in rows if str(r.get("classification") or "") == "UNKNOWN_PROTECTED"])
    pending_exit_count = len(pending_exits)
    entry_awaiting = len([r for r in reservation_rows if r["status"] == "SUBMITTED"])
    unfilled_reserved = len([r for r in reservation_rows if r["status"] == "RESERVED"])
    target = 50
    hard_max = 74
    active_slots = len([p for p in ledger.get("positions", {}).values() if str(p.get("status")) in {"RESERVED", "OPEN"}])
    cycle = _cycle_status()
    controller = {
        "target_positions": target,
        "hard_max_positions": hard_max,
        "confirmed_filled_positions": confirmed_filled_positions,
        "confirmed_filled_lots": filled_lots,
        "active_position_slots": active_slots,
        "positions_pending_exit": pending_exit_count,
        "entry_orders_awaiting_confirmation": entry_awaiting,
        "submitted_entry_orders_awaiting_confirmation": entry_awaiting,
        "reserved_but_unfilled_entries": unfilled_reserved,
        "reserved_no_dispatch_entries": unfilled_reserved,
        "available_vacancies": max(0, target - confirmed_filled_positions),
        "remaining_hard_capacity": max(0, hard_max - active_slots),
        "eligible_candidates": cycle.get("eligible_markets"),
        "blocked_admissions_and_exact_reasons": [],
        "capital_available_for_new_entries": None,
        "capital_accounting_status": "UNVERIFIED",
        "vacant_slots": cycle.get("vacant_slots"),
        "replacement_eligible_slots": cycle.get("replacement_eligible_slots"),
        "vacancy_timer_slots": cycle.get("vacancy_timer_slots"),
        "replacement_blocked_reasons": cycle.get("replacement_blocked_reasons", []),
        "slot_recycling_status": cycle.get("stages", {}).get("slot_recycling"),
        "slot_states": cycle.get("slot_states", {}),
    }
    # Data quality / exceptions (read-only; no financial mutation).
    exceptions = []
    try:
        from spectra_alpha2.historical_quarantine import HistoricalReconciliationQuarantine
        hq = HistoricalReconciliationQuarantine.from_environment()
        if hq.records:
            controller["blocked_admissions_and_exact_reasons"].append(
                f"HistoricalReconciliationQuarantine active: {len(hq.records)} protected record(s); protected records/orders excluded from automatic reconciliation/mutation; verify whether this causes global admission block in runtime")
            exceptions.append({
                "id": "quarantine.active",
                "severity": "critical",
                "title": "Historical reconciliation quarantine active",
                "detail": f"{len(hq.records)} protected record(s) require Architect decision before mutation.",
                "record_ids": [r.reservation_id for r in hq.records],
            })
    except Exception:
        pass

    # Capital drift detection: active reservations vs pool reserved projection.
    active_res = [r for r in ledger.get("reservations", {}).values() if str(r.get("status")) in {"RESERVED", "SUBMITTED"}]
    active_res_total = sum((portfolio.dec(r.get("gross_notional")) + portfolio.dec(r.get("fee_reserve")) for r in active_res), Decimal("0"))
    initial_pool = next((p for p in ledger.get("pools", []) if str(p.get("pool_id")) == "INITIAL"), None)
    pool_reserved = portfolio.dec(initial_pool.get("reserved")) if initial_pool else Decimal("0")
    if active_res and pool_reserved == Decimal("0") and active_res_total > Decimal("0"):
        controller["capital_accounting_status"] = "DRIFT_DETECTED"
        controller["capital_available_for_new_entries"] = None
        controller["blocked_admissions_and_exact_reasons"].append(
            f"Capital accounting drift: INITIAL.reserved={pool_reserved} but {len(active_res)} active reservation(s) total {active_res_total} gross+fee; spendable capital UNVERIFIED"
        )
        exceptions.append({
            "id": "capital.pool_reserved_drift",
            "severity": "critical",
            "title": "Capital pool reservation drift detected",
            "detail": f"INITIAL.reserved is {pool_reserved} but {len(active_res)} active reservation records total {active_res_total} gross+fee. Spendable capital is unverified.",
            "record_ids": [str(r.get("reservation_id")) for r in active_res],
        })
    elif active_res_total > 0:
        controller["capital_accounting_status"] = "RECONCILIATION_REQUIRED"

    if any(str(e.get("status")) in {"AUTHORIZED", "SUBMITTED", "PENDING", "PARTIALLY_FILLED"} for e in ledger.get("exit_authorizations", [])):
        exceptions.append({
            "id": "exits.pending_or_unresolved",
            "severity": "warning",
            "title": "Pending/unresolved exit authorizations exist",
            "detail": f"{len(pending_exits)} pending exit authorization(s) require reconciliation/monitoring.",
            "record_ids": [str(e.get("exit_authorization_id")) for e in pending_exits],
        })
    if active_res:
        exceptions.append({
            "id": "reservations.active_unresolved",
            "severity": "warning",
            "title": "Active reservations require reconciliation visibility",
            "detail": f"{len(active_res)} active reservation(s): {entry_awaiting} submitted, {unfilled_reserved} reserved no-order.",
            "record_ids": [str(r.get("reservation_id")) for r in active_res],
        })

    # Market freshness: based on last WS message age, not just socket connected.
    last_age = ws.get("last_message_age_seconds")
    stale_after = float(ws.get("stale_after_seconds") or portfolio.STALE_SECONDS)
    if last_age is None:
        market_state = "UNAVAILABLE" if not tickers else "STALE"
    else:
        try:
            age_f = float(last_age)
        except Exception:
            age_f = stale_after + 1
        if age_f <= stale_after and ws.get("connected"):
            market_state = "FRESH"
        elif age_f <= portfolio.STALE_SECONDS:
            market_state = "DELAYED"
        elif tickers:
            market_state = "STALE"
        else:
            market_state = "UNAVAILABLE"
    if ws.get("last_error") and market_state not in {"FRESH", "DELAYED"}:
        market_state = "ERROR" if not tickers else market_state

    # DCA/VCAP stage visibility (read-only, no mutation)
    recovery_stage_report = []
    res_by_id = {str(r.get("reservation_id")): r for r in ledger.get("reservations", {}).values()}
    for step in ledger.get("steps", []):
        sid = str(step.get("step_id") or "")
        st = str(step.get("status") or "").upper()
        rid = str(step.get("reservation_id") or "")
        res = res_by_id.get(rid, {})
        order_id = str(res.get("order_id") or "")
        if st in {"FILLED", "ACTIVE", "RESOLVED", "RECYCLED"}:
            stage_state = "CONFIRMED_FILLED"
        elif st == "SUBMITTED":
            stage_state = "SUBMITTED_AWAITING_CONFIRMATION"
        elif st == "RESERVED" and not order_id:
            stage_state = "RESERVED_NO_DISPATCH"
        elif st == "RESERVED":
            stage_state = "RESERVED_WITH_ORDER"
        else:
            stage_state = st or "UNKNOWN"
        recovery_stage_report.append({
            "position_id": str(step.get("position_id") or ""),
            "step_id": sid,
            "stage": str(step.get("stage") or step.get("action_type") or ""),
            "status": st,
            "lifecycle_state": stage_state,
            "reservation_id": rid,
            "reservation_status": str(res.get("status") or ""),
            "order_id": order_id,
            "updated_at": step.get("updated_at"),
        })

    summary_out = {k: v for k, v in summary.items() if not k.startswith("_")}
    summary_out["holding_count"] = confirmed_filled_positions
    summary_out["confirmed_filled_positions"] = confirmed_filled_positions
    summary_out["filled_lot_count"] = filled_lots
    summary_out["pending_count"] = len(active_res)
    summary_out["pending_entry_orders"] = len(active_res)
    summary_out["submitted_entry_orders_awaiting_confirmation"] = entry_awaiting
    summary_out["reserved_no_dispatch_entries"] = unfilled_reserved
    summary_out["exception_count"] = len(exceptions)
    summary_out["pending_exit_count"] = len(pending_exits)
    summary_out["active_position_slots"] = active_slots

    return {
        "contract": {
            "name": "spectra_alpha2_portfolio_v1",
            "as_of": now,
            "definitions": {
                "confirmed_filled_positions": "Distinct positions with CONFIRMED_OPEN_HOLDING or PENDING_EXIT lot classification and held quantity > 0.",
                "filled_lots": "Lot rows with filled_quantity > 0 and not RESERVED.",
                "active_position_slots": "Positions with status RESERVED or OPEN (slot occupancy, includes unfilled reservations).",
                "pending_entry_orders": "Reservations with status RESERVED or SUBMITTED.",
                "submitted_entry_orders_awaiting_confirmation": "Reservations with status SUBMITTED.",
                "reserved_no_dispatch_entries": "Reservations with status RESERVED and no dispatch/order fill confirmation.",
                "pending_exits": "Exit authorizations with status AUTHORIZED/SUBMITTED/PENDING/PARTIALLY_FILLED.",
            },
        },
        "strategy": strategy,
        "rows": [{k: v for k, v in row.items() if not k.startswith("_")} for row in rows],
        "positions": {k: v for k, v in ledger.get("positions", {}).items()},
        "summary": summary_out,
        "recovery_stage_report": recovery_stage_report,
        "events": ledger.get("events", []),
        "market_feed": {
            "connector": "kraken_paper_trade", "ticker_count": len(tickers),
            "freshness_seconds": portfolio.STALE_SECONDS,
            "ws": ws, "last_update_at": ws.get("last_message_at"),
            "state": market_state,
        },
        "target_controller": controller,
        "pending_exits": pending_exits,
        "reservation_diagnostics": reservation_rows,
        "data_quality": {
            "status": "CRITICAL" if any(e["severity"] == "critical" for e in exceptions) else ("WARNING" if exceptions else "OK"),
            "exception_count": len(exceptions),
            "exceptions": exceptions,
        },
        "errors": errors,
        "account_equity": None,
        "account_equity_note": "Account equity is not asserted; only ledger-confirmed positions are valued.",
    }


def _capabilities_payload(api: dict, core_online: bool) -> dict:
    """Independent capability statuses. One unavailable service must not
    incorrectly mark unrelated capabilities offline."""
    try:
        has_key = bool(_read_api_key())
    except Exception:
        has_key = False
    approved = sorted(_approved_free_models())
    market = chart_data.market_data_availability()
    return {
        "intelligence_chat": {
            "available": has_key and bool(approved),
            "detail": ("credential and approved free models present" if has_key and approved
                       else "requires an OpenRouter credential and at least one approved free model"),
        },
        "selected_model": {
            "available": bool(approved),
            "count": len(approved),
            "model": _load_intelligence_config().get("manual_model_override") or None,
            "detail": "approved free models only · no paid fallback",
        },
        "market_data": {
            "available": market["available"],
            "detail": market["last_error"] or market["source"],
            "last_checked_at": market["last_checked_at"],
        },
        "visualization": {
            "available": True,
            "detail": "native SVG chart renderer in the desktop dashboard · no external CDN",
        },
        "trading_core": {
            "available": bool(core_online),
            "detail": "Spectra Core orchestration and ledger" if core_online else "Core is not available",
        },
        "paper_api": {
            "available": bool(api.get("online")),
            "detail": "Hummingbot paper API" if api.get("online") else "Hummingbot paper API unavailable",
        },
        "paper_execution": {
            "available": bool(core_online and api.get("online") and api.get("paper_flags_valid")),
            "detail": "paper-only execution path" if core_online and api.get("online") else "not available",
        },
    }


def recovery_payload() -> dict:
    """Read-only persisted DCA/VCAP recovery state."""
    ledger = _ledger_snapshot()
    dispatches = ledger.get("recovery_dispatches", [])
    steps = ledger.get("steps", [])
    shards = ledger.get("shards", [])
    positions = ledger.get("positions", {})
    # Build DCA/VCAP view
    dca = []
    vcap = []
    for s in steps:
        item = {
            "position_id": s.get("position_id"), "asset_id": (positions.get(s.get("position_id")) or {}).get("asset_id"),
            "stage_id": s.get("step_id"), "stage": s.get("action_type") or s.get("stage"),
            "status": s.get("status"), "reservation_id": s.get("reservation_id"),
            "drawdown": s.get("drawdown"), "updated_at": s.get("updated_at"),
        }
        if str(item["stage"]) == "DCA":
            dca.append(item)
        else:
            vcap.append(item)
    shard_view = []
    for sh in shards:
        shard_view.append({
            "shard_id": sh.get("shard_id"), "position_id": sh.get("position_id"), "asset_id": sh.get("asset_id"),
            "step_id": sh.get("step_id"), "status": sh.get("status"), "reservation_id": sh.get("reservation_id"),
            "updated_at": sh.get("updated_at"),
        })
    return {
        "ok": True,
        "paper_only": True,
        "dca_stages": dca,
        "vcap_steps": vcap,
        "vcap_shards": shard_view,
        "dispatches": dispatches[:200],
        "exit_dispatches": ledger.get("exit_dispatches", [])[:200],
        "vacancy_slots": ledger.get("vacancy_slots", [])[:200],
        "counts": {
            "dca": len(dca), "vcap_steps": len(vcap), "vcap_shards": len(shard_view),
            "dispatches": len(dispatches),
            "exit_dispatches": len(ledger.get("exit_dispatches", [])),
            "vacancy_slots": len(ledger.get("vacancy_slots", [])),
        },
    }


def market_universe_payload() -> dict:
    """Read-only market-universe/candidate-pipeline snapshot. No trading actions."""
    now = time.time()
    snapshot = {
        "generated_at": now,
        "paper_only": True,
        "live_execution": False,
        "source": "core_status",
        "stages": {},
        "coverage": {},
        "scanner": {},
        "notes": [],
    }
    core = {}
    try:
        core = _core_status()
    except Exception:
        snapshot["error"] = "Core unavailable"
        snapshot["notes"].append("core_unavailable")
        return snapshot
    cycle = core.get("last_cycle") or {}
    scan = cycle.get("scan_diagnostics") or cycle.get("market_data_diagnostics") or {}
    # Some deployments may nest scanner diagnostics differently; keep best-effort.
    if not scan and isinstance(core.get("scanner"), dict):
        scan = core.get("scanner")
    if not scan and isinstance(cycle.get("scanner"), dict):
        scan = cycle.get("scanner")
    # Fall back to market_data_diagnostics on supervisor/core if present.
    if not scan and isinstance(core.get("market_data_diagnostics"), dict):
        scan = core.get("market_data_diagnostics")
    discovered = scan.get("discovered_markets") or scan.get("ticker_count")
    baseline_measured = scan.get("baseline_measured_markets")
    eligible_pre = scan.get("eligible_pre_shortlist_count")
    shortlisted = scan.get("shortlisted_for_deep_enrichment") or scan.get("preliminary_count")
    ranked = scan.get("candidate_count")
    snapshot["scanner"] = {
        "last_scan_result": scan.get("result"),
        "last_scan_at": scan.get("generated_at") or cycle.get("completed_at") or cycle.get("started_at"),
        "max_candidates": scan.get("max_candidates"),
        "shortlist_cap_applied_after": scan.get("shortlist_cap_applied_after"),
        "deep_enrichment": scan.get("deep_enrichment"),
        "coverage_note": scan.get("coverage_note"),
    }
    snapshot["coverage"] = {
        "discovered_markets": discovered,
        "quote_filtered_markets": scan.get("quote_filtered_markets"),
        "rule_missing_markets": scan.get("rule_missing_markets"),
        "baseline_measured_markets": baseline_measured,
        "eligible_pre_shortlist_count": eligible_pre,
        "shortlisted_for_deep_enrichment": shortlisted,
        "shortlist_cap_excluded_count": scan.get("shortlist_cap_excluded_count"),
        "deep_enriched_count": shortlisted,
        "ranked_candidates": ranked,
        "rejected_count": scan.get("rejected_count"),
        "rejection_counts": scan.get("rejection_counts") or {},
        "stale_or_missing_markets": (scan.get("rejection_counts") or {}).get("missing_or_stale_ticker", 0)
            + (scan.get("rejection_counts") or {}).get("missing_or_stale_candles", 0),
    }
    # Pipeline stages (current-cycle / current-state best effort; counts are labeled).
    candidate_counts = cycle.get("candidate_counts") or {}
    snapshot["stages"] = {
        "discovered": {"count": discovered, "basis": "current_scan_ticker_universe"},
        "classified": {"count": baseline_measured, "basis": "quote+rule eligible markets receiving baseline ticker/rule measurement"},
        "eligible": {"count": eligible_pre, "basis": "passed baseline quote/volume/rule filters pre-shortlist"},
        "measured": {"count": shortlisted, "basis": "deep_enriched_order_book_plus_24h_change (shortlisted)"},
        "ranked": {"count": ranked, "basis": "candidates returned by scan after deep enrichment"},
        "watchlist": {"count": None, "basis": "not_explicitly_materialized_in_current_snapshot"},
        "entry_candidates": {"count": candidate_counts.get("eligible") if candidate_counts else ranked, "basis": "cycle candidate_counts.eligible or ranked fallback"},
        "governor_submitted": {"count": candidate_counts.get("submitted"), "basis": "cycle candidate_counts.submitted if present"},
        "governor_authorized": {"count": candidate_counts.get("admitted"), "basis": "cycle candidate_counts.admitted if present"},
        "governor_rejected_or_deferred": {"count": candidate_counts.get("rejected"), "basis": "cycle candidate_counts.rejected if present"},
    }
    snapshot["notes"].append("Read-only snapshot; no orders/reservations/mutations.")
    snapshot["notes"].append("Shortlist cap applies to deep enrichment only; baseline measurement is computed for all quote+rule eligible markets.")
    return snapshot


def _dispatch_gate_status() -> dict:
    try:
        from .dispatch_gate import load_dispatch_authorization
        return load_dispatch_authorization().as_dict()
    except Exception as exc:
        return {"dispatch_authorized": False, "held": True, "reason": f"dispatch gate unavailable: {exc}", "operator": None, "issued_at": None, "path": None, "paper_only_ack": False}

def status_payload() -> dict:
    try:
        _ensure_ws_started()
    except Exception:
        pass
    api = _api_health()
    try:
        core = _core_status()
        core_online = True
        core_error = ""
    except (OSError, subprocess.SubprocessError, RuntimeError, ValueError, json.JSONDecodeError) as exc:
        core = {}
        core_online = False
        core_error = "Core status unavailable" 
    # Fallback portfolio summary from local DB when core container is unavailable.
    # This keeps dashboard counters consistent and read-only; it does not imply core is online.
    if not core_online:
        try:
            ledger = _ledger_snapshot()
            positions = ledger.get("positions", {})
            lots = ledger.get("lots", [])
            reservations = ledger.get("reservations", {})
            open_positions = sum(1 for p in positions.values() if str(p.get("status")) in {"OPEN", "RESERVED"})
            open_lots = sum(1 for l in lots if str(l.get("status")) in {"ACTIVE", "FILLED", "RESERVED", "PARTIALLY_FILLED"})
            active_shards = sum(1 for l in lots if str(l.get("action_id","")).startswith("VCAP_") and str(l.get("status")) in {"ACTIVE","FILLED","RESERVED","SUBMITTED"})
            manual_review = sum(1 for p in positions.values() if p.get("manual_review_required"))
            realized = "0"
            pools = {}
            for pool in ledger.get("pools", []):
                pid = str(pool.get("pool_id") or pool.get("id") or "")
                if pid:
                    pools[pid] = {"budget": pool.get("budget"), "reserved": pool.get("reserved"),
                                  "spent": pool.get("spent"), "available": pool.get("available")}
            core = {
                "portfolio": {
                    "open_positions": open_positions,
                    "open_lots": open_lots,
                    "active_vcap_shards": active_shards,
                    "manual_review_positions": manual_review,
                    "realized_pnl_quote": realized,
                },
                "pools": pools,
                "portfolio_source": "local_db_fallback",
                "portfolio_fallback": True,
            }
        except Exception as _exc:
            core_error = (core_error + " | db_fallback:" + type(_exc).__name__)[:500]
    ws = _ws_status()
    execution_mode = str(
        (core or {}).get("execution_mode")
        or os.environ.get("SPECTRA_EXECUTION_MODE", "")
        or "UNKNOWN"
    ).strip().upper()
    cycle = _last_cycle()
    if not cycle and isinstance(core, dict):
        lc = core.get("last_cycle")
        if isinstance(lc, dict) and lc:
            cycle = lc
    gate = _dispatch_gate_status()
    return {
        "paper_only": api.get("paper_flags_valid", False),
        "live_execution": False,
        "connector": "kraken_paper_trade",
        "execution_mode": execution_mode,
        "execution_mode_label": execution_mode,
        "paper_execution_authorized": execution_mode == "CONNECTED_PAPER_EXECUTION",
        "dispatch_gate": gate,
        "dispatch_held": bool(gate.get("held", True)),
        "dispatch_authorized": bool(gate.get("dispatch_authorized", False)),
        "api": api,
        "core_online": core_online,
        "core_error": core_error,
        "core": core,
        "cycle": cycle,
        "policy": _policy_from_env(),
        "market_stream": ws,
        "capabilities": _capabilities_payload(api, core_online),
    }


def readiness_payload() -> dict:
    """Read-only system readiness summary. No trading action is performed."""
    from .operational_diagnostics import build_readiness, build_watchdog
    api = _api_health()
    core_online = False
    core_error = ""
    core_status = "unavailable"
    try:
        _core_status()
        core_online = True
        core_status = "online"
    except Exception as exc:
        core_error = "Core status unavailable" 
        if "state improper" in str(exc).lower() or "not running" in str(exc).lower():
            core_status = "stopped"
    override = _load_intelligence_config()["manual_model_override"]
    model = override or INTELLIGENCE_DEFAULT_MODEL
    model_error = _validate_model(model)
    key, _source = _read_api_key()
    has_key = bool(key)
    try:
        ledger = _ledger_snapshot()
    except Exception:
        ledger = {"lots": [], "positions": {}, "reservations": {}, "exit_authorizations": [], "events": [], "steps": [], "shards": [], "pools": []}
    ws = _ws_status()
    try:
        from .historical_quarantine import HistoricalReconciliationQuarantine
        quarantine = HistoricalReconciliationQuarantine.from_environment().records
    except Exception:
        quarantine = []
    paper_flags = {
        "paper_only": bool(api.get("paper_flags_valid")),
        "live_execution": False,
        "connector": "kraken_paper_trade",
    }
    readiness = build_readiness(ledger, api=api, core_online=core_online, ws=ws, quarantine_records=quarantine, paper_flags=paper_flags)
    watchdog = build_watchdog(ledger, quarantine_records=quarantine)
    return {
        "core_status": core_status,
        "core_error": core_error,
        "api_online": bool(api.get("online")),
        "paper_only": bool(api.get("paper_flags_valid")),
        "paper_connector": "kraken_paper_trade",
        "market_data_source": "kraken public data",
        "intelligence_configured": has_key and not model_error,
        "intelligence_model": model,
        "intelligence_model_error": model_error,
        "data_available": Path(CONVERSATION_DB).parent.is_dir(),
        "overall": readiness["overall"],
        "subsystems": readiness["subsystems"],
        "watchdog": {"incident_count": watchdog["incident_count"], "critical_count": watchdog["critical_count"], "warning_count": watchdog["warning_count"]},
        "policy": {
            "paper_account": 25000,
            "initial_pool": 6250,
            "recovery_pool": 18750,
            "target_positions": 74,
            "hard_maximum": 74,
            "max_new_per_cycle": 10,
            "initial_entry": 30,
            "per_asset_cap": 1000,
            "net_profit_target": 0.0174,
            "vcap_dca": "disabled",
        },
    }


def run_action(action: str) -> dict:
    if not isinstance(action, str) or action not in ALLOWED_ACTIONS:
        raise ValueError("Unsupported desktop action")
    if not WRAPPER.is_file():
        raise RuntimeError(f"Alpha 2.0 operator command is missing: {WRAPPER}")
    result = subprocess.run(
        [str(WRAPPER), action],
        capture_output=True,
        text=True,
        timeout=3600 if action == "update" else (360 if action in {"once", "doctor", "backup", "start", "restart"} else 60),
        check=False,
    )
    output = (result.stdout + "\n" + result.stderr).strip()
    return {"ok": result.returncode == 0, "action": action, "returncode": result.returncode, "output": output[-12000:]}


# Approved free models only. No paid fallback. No surprise charges.
_approved_records = FreeModelRegistry().approved_models()
APPROVED_FREE_MODELS = frozenset(
    str(r.get("id") or r.get("model") or "").strip() if isinstance(r, dict) else str(r).strip()
    for r in _approved_records
    if (str(r.get("id") or r.get("model") or "").strip() if isinstance(r, dict) else str(r).strip())
)
INTELLIGENCE_DEFAULT_MODEL = (sorted(APPROVED_FREE_MODELS)[0] if APPROVED_FREE_MODELS
                              else "google/gemma-4-31b-it:free")


def _validate_model(model: str) -> str | None:
    """Validate model against approved free-model allowlist. Returns error message or None."""
    if not model:
        return "Model name is empty."
    approved = _approved_free_models()
    if model not in approved:
        return (
            "Model '" + model + "' is not in the approved free-model allowlist. "
            "Approved models: " + ", ".join(sorted(approved))
        )
    if not model.endswith(":free"):
        return "Model '" + model + "' does not have a :free suffix. Only free models are permitted."
    return None


# --- Spectra Intelligence credential + provider policy ---------------------
# Intelligence is independent of Core. It cannot place orders or authorize
# capital. The key never enters frontend assets, logs, API responses, or .env.
OPENROUTER_CHAT_URL = "https://openrouter.ai/api/v1/chat/completions"
OPENROUTER_MODELS_URL = "https://openrouter.ai/api/v1/models"
MODEL_CATALOG_CACHE: dict = {"at": 0.0, "payload": None}
ORCHESTRATOR: "intelligence.IntelligenceOrchestrator | None" = None
ORCHESTRATOR_LOCK = threading.Lock()
CREDENTIAL_SERVICE = "spectra-finance-alpha2"
CREDENTIAL_ACCOUNT = "openrouter-api-key"
INTELLIGENCE_DIR = Path.home() / ".config" / "spectra-alpha2"
INTELLIGENCE_CONFIG_FILE = INTELLIGENCE_DIR / "intelligence.json"
FALLBACK_KEY_FILE = INTELLIGENCE_DIR / "openrouter.key"
DEFAULT_MODEL = "meta-llama/llama-3.1-8b-instruct:free"

PROVIDER_REASONS = {
    "no_credential": "No OpenRouter credential is configured. Add one in Settings → Intelligence Configuration.",
    "invalid_credential": "OpenRouter rejected the credential (invalid or unauthorized key).",
    "network_failure": "Network failure while contacting OpenRouter.",
    "provider_outage": "OpenRouter returned a server error (provider outage).",
    "rate_limited": "OpenRouter rate-limited the request. Try again later.",
    "paid_requirement": "OpenRouter requested payment. No paid fallback is permitted; no charge was made.",
    "no_approved_model": "No approved free model is available. Intelligence is unavailable.",
    "all_models_failed": "All approved free models failed. Intelligence is unavailable; no paid fallback was used.",
    "provider_error": "OpenRouter returned an unexpected error.",
    "no_choices": "OpenRouter returned no completion choices.",
}


def _secret_tool() -> str | None:
    """Return the Secret Service CLI path when a session bus is available."""
    if not os.environ.get("DBUS_SESSION_BUS_ADDRESS"):
        return None
    return shutil.which("secret-tool")


def _secret_service_read() -> str | None:
    tool = _secret_tool()
    if not tool:
        return None
    try:
        result = subprocess.run(
            [tool, "lookup", "service", CREDENTIAL_SERVICE, "account", CREDENTIAL_ACCOUNT],
            capture_output=True, text=True, timeout=5, check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    return (result.stdout or "").strip() or None if result.returncode == 0 else None


def _secret_service_store(value: str) -> bool:
    tool = _secret_tool()
    if not tool:
        return False
    try:
        result = subprocess.run(
            [tool, "store", "--label", "Spectra Finance Alpha 2.0 OpenRouter",
             "service", CREDENTIAL_SERVICE, "account", CREDENTIAL_ACCOUNT],
            input=value, capture_output=True, text=True, timeout=8, check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return False
    return result.returncode == 0 and _secret_service_read() == value


def _secret_service_delete() -> bool:
    tool = _secret_tool()
    if not tool:
        return True
    try:
        subprocess.run(
            [tool, "clear", "service", CREDENTIAL_SERVICE, "account", CREDENTIAL_ACCOUNT],
            capture_output=True, text=True, timeout=5, check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return False
    return _secret_service_read() is None


def _ensure_private_dir() -> None:
    INTELLIGENCE_DIR.mkdir(parents=True, exist_ok=True, mode=0o700)
    os.chmod(INTELLIGENCE_DIR, 0o700)


def _file_read() -> str | None:
    try:
        return FALLBACK_KEY_FILE.read_text(encoding="utf-8").strip() or None
    except OSError:
        return None


def _file_store(value: str) -> bool:
    """Documented fallback when Secret Service is unavailable: 0700 dir, 0600 file."""
    try:
        _ensure_private_dir()
        fd = os.open(FALLBACK_KEY_FILE, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(value)
        os.chmod(FALLBACK_KEY_FILE, 0o600)
    except OSError:
        return False
    return _file_read() == value


def _file_delete() -> bool:
    try:
        FALLBACK_KEY_FILE.unlink()
    except FileNotFoundError:
        return True
    except OSError:
        return False
    return True


def _credential_backend() -> str:
    return "secret-service" if _secret_tool() else "private-file"


def _read_api_key() -> tuple[str | None, str]:
    """Return (key, source). Never log or serialize the returned value."""
    stored = _secret_service_read()
    if stored:
        return stored, "secret-service"
    stored = _file_read()
    if stored:
        return stored, "private-file"
    env_key = os.environ.get("OPENROUTER_API_KEY", "").strip()
    if env_key:
        return env_key, "environment"
    return None, "none"


def _save_api_key(value: str) -> dict:
    value = (value or "").strip()
    if not value:
        return {"ok": False, "reason": "empty_credential", "detail": "Enter an API key first."}
    if len(value) > 4096:
        return {"ok": False, "reason": "invalid_credential", "detail": "Credential is too long."}
    if _secret_service_store(value):
        _file_delete()
        return {"ok": True, "backend": "secret-service"}
    if _file_store(value):
        return {"ok": True, "backend": "private-file"}
    return {"ok": False, "reason": "storage_failed",
            "detail": "Could not store the credential securely. Nothing was saved."}


def _remove_api_key() -> dict:
    service_ok = _secret_service_delete()
    file_ok = _file_delete()
    if not (service_ok and file_ok):
        return {"ok": False, "reason": "storage_failed", "detail": "Credential could not be fully removed."}
    return {"ok": True, "removed": True}


def _load_intelligence_config() -> dict:
    config: dict = {}
    try:
        loaded = json.loads(INTELLIGENCE_CONFIG_FILE.read_text(encoding="utf-8"))
        if isinstance(loaded, dict):
            config = loaded
    except (OSError, json.JSONDecodeError):
        pass
    override = config.get("manual_model_override")
    if override and _validate_model(str(override)):
        override = None
    return {"manual_model_override": override}


def _save_intelligence_config(config: dict) -> None:
    _ensure_private_dir()
    fd = os.open(INTELLIGENCE_CONFIG_FILE, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as handle:
        json.dump({"manual_model_override": config.get("manual_model_override")}, handle)
    os.chmod(INTELLIGENCE_CONFIG_FILE, 0o600)


def _openrouter_models() -> dict:
    """Public model metadata. Used only to verify $0 pricing and capabilities."""
    now = time.time()
    cached = MODEL_CATALOG_CACHE.get("payload")
    if cached is not None and now - MODEL_CATALOG_CACHE["at"] < 1800:
        return cached
    request = urllib.request.Request(OPENROUTER_MODELS_URL)
    with urllib.request.urlopen(request, timeout=15) as response:
        payload = json.loads(response.read().decode("utf-8"))
    if not isinstance(payload, dict):
        raise ValueError("Model metadata was not an object")
    MODEL_CATALOG_CACHE["payload"] = payload
    MODEL_CATALOG_CACHE["at"] = now
    return payload


def _model_discovery() -> dict:
    """Read-only catalog classification; never sends inference requests."""
    try:
        payload = _openrouter_models()
        return model_catalog.discover(payload, approved_ids=_approved_free_models())
    except Exception as exc:
        return {"error": type(exc).__name__, "discovered": [], "verified_free": [],
                "compatible_available": [], "approved": [], "approved_executable": [],
                "rejected": [], "missing_approved_ids": sorted(_approved_free_models()),
                "unverified_approved_ids": [], "free_router": None,
                "approval_note": "Discovery unavailable; no model was approved or called.",
                "free_router_note": ""}


FREE_REGISTRY: FreeModelRegistry | None = None
FREE_REGISTRY_LOCK = threading.Lock()


def _approved_free_models() -> frozenset[str]:
    """Current Architect-approved, verified-free roster from the live registry.

    The import-time constant is only a display snapshot; a fresh install has no
    registry file yet, so authorization must consult the registry itself.
    """
    global APPROVED_FREE_MODELS
    records = _free_registry().approved_models()
    ids: list[str] = []
    for r in records:
        if isinstance(r, dict):
            mid = str(r.get("id") or r.get("model") or "").strip()
            if mid:
                ids.append(mid)
        elif isinstance(r, str) and r.strip():
            ids.append(r.strip())
    APPROVED_FREE_MODELS = frozenset(ids)
    return APPROVED_FREE_MODELS


def _free_registry() -> FreeModelRegistry:
    global FREE_REGISTRY
    with FREE_REGISTRY_LOCK:
        if FREE_REGISTRY is None:
            FREE_REGISTRY = FreeModelRegistry()
            FREE_REGISTRY.refresh()
        return FREE_REGISTRY


def _orchestrator() -> "intelligence.IntelligenceOrchestrator":
    global ORCHESTRATOR
    with ORCHESTRATOR_LOCK:
        if ORCHESTRATOR is None:
            ORCHESTRATOR = intelligence.IntelligenceOrchestrator(
                approved_models=frozenset(_free_registry().approved_models()),
                metadata_loader=_openrouter_models,
                request_fn=_provider_request_detailed,
                metrics_path=INTELLIGENCE_DIR / "intelligence_metrics.json",
            )
        return ORCHESTRATOR


def intelligence_config_payload() -> dict:
    """Status only. This response never contains a credential value."""
    key, source = _read_api_key()
    override = _load_intelligence_config()["manual_model_override"]
    backend = _credential_backend()
    try:
        trace = _orchestrator().trace()
    except Exception:
        trace = {}
    last = trace.get("last_decision") or {}
    pool = trace.get("approved_pool") or []
    return {
        "provider": "openrouter",
        "configured": bool(key),
        "credential_source": source if key else "none",
        "credential_backend": backend,
        "api_key_value": None,
        "automatic_selection": override is None,
        "manual_model_override": override,
        "current_model": last.get("selected") or override,
        "current_task": last.get("task"),
        "current_task_label": last.get("task_description"),
        "selection_explanation": last.get("why") or [],
        "approved_pool": pool,
        "available_approved_models": [m["id"] for m in pool],
        "discovery": _model_discovery(),
        "free_registry": _free_registry().audit(),
        "discovered_unapproved": trace.get("discovered_unapproved") or [],
        "unavailable_or_unverified": trace.get("unavailable_or_unverified_approved") or [],
        "context": last.get("context") or {},
        "last_usage": last.get("usage") or {},
        "recent_failures": trace.get("recent_failures") or [],
        "strict_zero_policy": True,
        "policy": {
            "free_only": True, "no_paid_fallback": True, "strict_budget_usd": 0,
            "pricing_verified_before_execution": True,
            "allowlist_approval_required": True,
        },
        "storage_note": (
            "Credential stored in the OS Secret Service (libsecret)."
            if backend == "secret-service"
            else "Secret Service unavailable; credential stored in a 0600 file in ~/.config/spectra-alpha2/ (never in browser storage)."
        ),
    }


def _reason_detail(reason: str | None) -> str:
    return intelligence.explain(reason)


def _provider_request_detailed(api_key: str, model: str, messages: list[dict], *,
                               max_tokens: int, timeout: int) -> dict:
    """One bounded OpenRouter request with strict per-request $0 verification."""
    if model not in _approved_free_models():
        return {"content": None, "error": "no_approved_model", "usage": {}, "rate_limits": {}}
    # Revalidate the exact model ID and its current pricing immediately before
    # every request. A catalog failure here is fail-closed: no request is sent.
    try:
        model_tester.verify_zero_cost(model)
    except Exception:
        return {"content": None, "error": "cost_verification_failed", "usage": {}, "rate_limits": {}}
    request = urllib.request.Request(
        OPENROUTER_CHAT_URL,
        data=json.dumps({
            "model": model, "messages": messages, "max_tokens": max_tokens,
        }).encode("utf-8"),
        headers={
            "Authorization": "Bearer " + api_key,
            "Content-Type": "application/json",
            "HTTP-Referer": "https://spectra-finance.local",
            "X-Title": "Spectra Finance Alpha 2.0",
        },
    )
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            body = json.loads(response.read().decode("utf-8"))
            headers = response.headers
    except urllib.error.HTTPError as exc:
        code = exc.code
        if code in (401, 403):
            error = "invalid_credential"
        elif code == 402:
            error = "paid_requirement"
        elif code == 429:
            error = "rate_limited"
        elif 500 <= code < 600:
            error = "provider_outage"
        else:
            error = "provider_error"
        try:
            text = (exc.read(2048) or b"").decode("utf-8", errors="replace").lower()
            if "context" in text or "token limit" in text:
                error = "context_overflow"
            elif "tool" in text or "structured" in text:
                error = "unsupported_capability"
            elif "malformed" in text or "invalid request" in text:
                error = "malformed_request"
        except Exception:
            pass
        return {"content": None, "error": error, "usage": {}, "rate_limits": {}}
    except socket.timeout:
        return {"content": None, "error": "timeout", "usage": {}, "rate_limits": {}}
    except (urllib.error.URLError, OSError):
        return {"content": None, "error": "network_failure", "usage": {}, "rate_limits": {}}
    except (json.JSONDecodeError, UnicodeDecodeError, ValueError):
        return {"content": None, "error": "provider_error", "usage": {}, "rate_limits": {}}
    usage_raw = body.get("usage") if isinstance(body, dict) and isinstance(body.get("usage"), dict) else {}
    usage = {
        "input_tokens": usage_raw.get("prompt_tokens"),
        "output_tokens": usage_raw.get("completion_tokens"),
        "total_tokens": usage_raw.get("total_tokens"),
    }
    # Post-response proof: returned identity and provider cost evidence.
    returned_model = str(body.get("model") or "") if isinstance(body, dict) else ""
    if returned_model and returned_model != model:
        return {"content": None, "error": "model_substitution", "usage": usage, "rate_limits": {}}
    reported_cost = usage_raw.get("cost")
    if reported_cost is not None:
        try:
            if Decimal(str(reported_cost)) > 0:
                return {"content": None, "error": "paid_requirement", "usage": usage, "rate_limits": {}}
        except (ValueError, ArithmeticError):
            return {"content": None, "error": "cost_verification_failed", "usage": usage, "rate_limits": {}}
    rate_limits: dict = {}
    for header, key in (("x-ratelimit-remaining-tokens", "remaining_tokens"),
                        ("x-ratelimit-remaining-requests", "remaining_requests"),
                        ("x-ratelimit-reset", "reset")):
        value = headers.get(header) if headers else None
        if value is not None:
            try:
                rate_limits[key] = int(float(value))
            except (TypeError, ValueError):
                pass
    choices = body.get("choices", []) if isinstance(body, dict) else []
    if not choices:
        return {"content": None, "error": "no_choices", "usage": usage, "rate_limits": rate_limits}
    message = choices[0].get("message") or {}
    content = message.get("content")
    if isinstance(content, list):
        content = "".join(str(part.get("text") or "")
                          for part in content if isinstance(part, dict))
    tool_calls = message.get("tool_calls") or []
    return {"content": content or "", "error": None, "usage": usage,
            "rate_limits": rate_limits,
            "tool_calls": tool_calls if isinstance(tool_calls, list) else []}


def _provider_request(api_key: str, model: str, message: str, *,
                      max_tokens: int, timeout: int) -> tuple[str | None, str | None]:
    """Compatibility wrapper: one message, no history."""
    if model not in _approved_free_models():
        return None, "no_approved_model"
    messages = [{"role": "system", "content": intelligence.SYSTEM_PROMPT},
                {"role": "user", "content": message}]
    result = _provider_request_detailed(api_key, model, messages,
                                        max_tokens=max_tokens, timeout=timeout)
    return result.get("content"), result.get("error")


def test_provider_connection() -> dict:
    """Non-trading provider test through the adaptive orchestrator."""
    key, source = _read_api_key()
    result = _orchestrator().test(key)
    return {"ok": result["ok"], "reason": result["reason"], "detail": result["detail"],
            "model": result.get("model"), "task": result.get("task"),
            "credential_source": source}


def _chat_result(message: str, history: list[dict] | None = None) -> dict:
    """Reply via adaptive routing. No Core dependency and no trading capability."""
    api_key, _source = _read_api_key()
    return _orchestrator().respond(
        api_key, message, history=history,
        manual_override=_load_intelligence_config()["manual_model_override"])


def _chat_reply(message: str, history: list[dict] | None = None) -> str:
    return _chat_result(message, history=history)["reply"]


def _chart_for_message(message: str) -> tuple[dict | None, str | None]:
    """Deterministically retrieve and validate public market data for a chart
    request. This never touches trading or Governor paths."""
    request = chart_data.parse_chart_request(message)
    if request is None:
        return None, None
    try:
        return chart_data.build_chart(request), None
    except chart_data.MarketDataError as exc:
        return chart_data.chart_error_payload(exc, request), request.requested_pair


def _market_chart_from_params(params: dict) -> dict:
    """Explicit chart controls from the UI: /api/market/chart?pair=..."""
    try:
        request = chart_data.parse_chart_request(
            f"show me a {params.get('type', 'candlestick')} chart for "
            f"{params.get('pair', 'BTC/USD')} {params.get('interval', '1h')} "
            f"over the last {params.get('period', '24h')}")
        if request is None:
            raise chart_data.MarketDataError("invalid_request", "Chart request could not be parsed.")
        return chart_data.build_chart(request)
    except chart_data.MarketDataError as exc:
        return chart_data.chart_error_payload(exc)


def _core_status_online() -> bool:
    try:
        _core_status()
        return True
    except Exception:
        return False


def recent_logs() -> str:
    result = subprocess.run(
        _container_command("logs", "--tail", "120", "spectra-alpha2-core"),
        capture_output=True,
        text=True,
        timeout=8,
        check=False,
    )
    return (result.stdout + "\n" + result.stderr).strip()[-16000:]


class DesktopHandler(BaseHTTPRequestHandler):
    server_version = "SpectraAlpha2Desktop/1.0"

    def _host_allowed(self) -> bool:
        return self.headers.get("Host") == f"127.0.0.1:{self.server.server_port}"

    def _send(self, status: int, body: bytes, content_type: str) -> None:
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("X-Frame-Options", "DENY")
        self.send_header("Referrer-Policy", "no-referrer")
        self.send_header("Content-Security-Policy", "default-src 'self'; img-src 'self' data:; style-src 'self' 'unsafe-inline'; script-src 'self' 'unsafe-inline'; connect-src 'self'")
        self.end_headers()
        self.wfile.write(body)

    def _json(self, status: int, payload: dict) -> None:
        self._send(status, json.dumps(payload, default=str).encode("utf-8"), "application/json; charset=utf-8")

    def do_GET(self) -> None:
        if not self._host_allowed():
            self._json(403, {"error": "Only the loopback host is accepted"})
            return
        if self.path in {"/", "/index.html"}:
            try:
                body = HTML_FILE.read_bytes()
            except OSError:
                self._json(500, {"error": "Desktop dashboard asset is missing"})
                return
            self._send(200, body, "text/html; charset=utf-8")
        elif self.path == "/assets/three.min.js":
            # Vendored locally; no CDN or network dependency at runtime.
            asset = HTML_FILE.parent / "assets" / "three.min.js"
            try:
                self._send(200, asset.read_bytes(), "application/javascript; charset=utf-8")
            except OSError:
                self._json(404, {"error": "graphics asset missing"})
        elif self.path == "/api/health":
            self._json(200, {"ok": True, "bind": "127.0.0.1", "paper_only": True})
        elif self.path == "/api/market-universe":
            try:
                self._json(200, market_universe_payload())
            except Exception:
                self._json(503, {"error": "Market universe unavailable", "paper_only": True, "live_execution": False, "stages": {}})
        elif self.path == "/api/status":
            try:
                self._json(200, status_payload())
            except Exception as exc:
                self._json(503, {"error": "Status unavailable", "paper_only": True, "live_execution": False})
        elif self.path == "/api/logs":
            self._json(200, {"logs": recent_logs()})
        elif self.path == "/api/chat":
            self._json(405, {"error": "Use POST /api/chat"})
        elif self.path == "/api/readiness":
            self._json(200, readiness_payload())
        elif self.path == "/api/diagnostics":
            try:
                from .operational_diagnostics import build_readiness, build_watchdog
                ledger = _ledger_snapshot()
                try:
                    from .historical_quarantine import HistoricalReconciliationQuarantine
                    quarantine = HistoricalReconciliationQuarantine.from_environment().records
                except Exception:
                    quarantine = []
                api = _api_health()
                try:
                    _core_status(); core_online = True
                except Exception:
                    core_online = False
                ws = _ws_status()
                readiness = build_readiness(ledger, api=api, core_online=core_online, ws=ws, quarantine_records=quarantine,
                                            paper_flags={"paper_only": bool(api.get("paper_flags_valid")), "live_execution": False, "connector": "kraken_paper_trade"})
                watchdog = build_watchdog(ledger, quarantine_records=quarantine)
                self._json(200, {"readiness": readiness, "watchdog": watchdog, "detection_only": True})
            except Exception as exc:
                self._json(503, {"error": "Diagnostics unavailable", "detection_only": True})
        elif self.path == "/api/reset-preview":
            try:
                self._json(200, reset_preview_payload())
            except Exception as exc:
                self._json(503, {"error": "Reset preview unavailable", "reset_preview": True})
        elif self.path == "/api/portfolio":
            try:
                self._json(200, portfolio_payload())
            except portfolio.PortfolioDataError as exc:
                self._json(503, {"error": "PORTFOLIO_DATA_INTEGRITY",
                                 "data_integrity": True, "rows": [], "summary": {}})
            except Exception as exc:
                self._json(503, {"error": "Portfolio unavailable", "rows": [], "summary": {}})
        elif self.path == "/api/recovery":
            try:
                self._json(200, recovery_payload())
            except Exception as exc:
                self._json(503, {"error": "Recovery data unavailable", "dca_stages": [], "vcap_shards": [], "dispatches": []})
        elif self.path == "/api/intelligence/config":
            self._json(200, intelligence_config_payload())
        elif self.path == "/api/intelligence/trace":
            self._json(200, _orchestrator().trace())
        elif self.path.startswith("/api/market/chart"):
            params = dict(urllib.parse.parse_qsl(
                urllib.parse.urlparse(self.path).query, keep_blank_values=False))
            try:
                payload = _market_chart_from_params(params)
            except Exception as exc:
                payload = {"ok": False, "error": "provider_error", "detail": "Chart request failed"}
            self._json(200 if payload.get("ok") else 502, payload)
        elif self.path == "/api/conversations":
            self._json(200, {"conversations": _list_conversations()})
        elif self.path.startswith("/api/conversations/") and self.path.endswith("/messages"):
            parts = self.path.split("/")
            if len(parts) == 5:
                conv_id = parts[3]
                self._json(200, {"messages": _get_messages(conv_id)})
            else:
                self._json(404, {"error": "Not found"})
        elif self.path == "/api/stream":
            self._handle_stream()
        elif self.path == "/api/market/status":
            self._json(200, {"ws": _ws_status(), "pairs": sorted(_WS.snapshot_tickers().keys())})
        else:
            self._json(404, {"error": "Not found"})

    def _handle_stream(self) -> None:
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream; charset=utf-8")
        self.send_header("Cache-Control", "no-store")
        self.send_header("Connection", "keep-alive")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.end_headers()
        q: queue.Queue = queue.Queue(maxsize=200)
        with _SSE_LOCK:
            _SSE_CLIENTS.add(q)
        try:
            # initial status
            init = {"ws": _ws_status(), "ts": time.time()}
            self.wfile.write(f"event: status\ndata: {json.dumps(init, default=str)}\n\n".encode())
            self.wfile.flush()
            last_ping = time.time()
            while True:
                try:
                    msg = q.get(timeout=5)
                    self.wfile.write(msg.encode() if isinstance(msg, str) else msg)
                    self.wfile.flush()
                except queue.Empty:
                    pass
                now = time.time()
                if now - last_ping >= 15:
                    ping = {"ts": now, "ws": _ws_status()}
                    self.wfile.write(f"event: ping\ndata: {json.dumps(ping, default=str)}\n\n".encode())
                    self.wfile.flush()
                    last_ping = now
        except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError, OSError):
            pass
        finally:
            with _SSE_LOCK:
                _SSE_CLIENTS.discard(q)

    def do_POST(self) -> None:
        if not self._host_allowed():
            self._json(403, {"error": "Only the loopback host is accepted"})
            return
        if self.path == "/api/chat":
            self._handle_chat()
            return
        if self.path == "/api/sell":
            self._handle_sell()
            return
        if self.path == "/api/conversations":
            self._handle_conversations()
            return
        if self.path in {"/api/paper/reset", "/api/reset-paper-trading"}:
            expected_origin = f"http://127.0.0.1:{self.server.server_port}"
            if self.headers.get("Origin") != expected_origin:
                self._json(403, {"error": "Cross-origin requests are not accepted"})
                return
            if self.headers.get_content_type() != "application/json":
                self._json(415, {"error": "application/json is required"})
                return
            try:
                length = int(self.headers.get("Content-Length", "0"))
            except ValueError:
                length = 0
            if length < 1 or length > 4096:
                self._json(413, {"error": "Invalid request size"})
                return
            try:
                body = json.loads(self.rfile.read(length)) if length > 0 else {}
            except Exception:
                self._json(400, {"error": "Invalid JSON"})
                return
            confirmation = str(body.get("confirmation") or "")
            # Accept both phrases for compatibility; canonical is PAPER_RESET_CONFIRMATION.
            if confirmation not in {PAPER_RESET_CONFIRMATION, "RESET TO DAY ONE"}:
                self._json(400, {"error": f"Confirmation phrase must be exactly: {PAPER_RESET_CONFIRMATION}"})
                return
            try:
                result = execute_paper_reset(confirmation=PAPER_RESET_CONFIRMATION, requested_by="desktop_ui")
                self._json(200 if result.get("ok") else 500, result)
            except ValueError as exc:
                self._json(400, {"error": _safe_client_error(exc, fallback="Invalid reset request")})
            except RuntimeError as exc:
                msg = str(exc)
                code = 409 if "IN_PROGRESS" in msg else 403 if any(k in msg for k in ["PAPER_ONLY", "LIVE_EXECUTION", "UNSAFE"]) else 500
                self._json(code, {"error": _safe_client_error(exc, fallback="Reset request rejected")})
            except Exception:
                self._json(500, {"error": "Reset failed"})
            return
        if self.path.startswith("/api/intelligence/"):
            self._handle_intelligence_post()
            return
        if self.path != "/api/action":
            self._json(404, {"error": "Not found"})
            return
        expected_origin = f"http://127.0.0.1:{self.server.server_port}"
        if self.headers.get("Origin") != expected_origin:
            self._json(403, {"error": "Cross-origin requests are not accepted"})
            return
        if self.headers.get_content_type() != "application/json":
            self._json(415, {"error": "application/json is required"})
            return
        try:
            length = int(self.headers.get("Content-Length", "0"))
        except ValueError:
            length = 0
        if length < 1 or length > 1024:
            self._json(413, {"error": "Invalid request size"})
            return
        try:
            payload = json.loads(self.rfile.read(length))
            action = payload.get("action") if isinstance(payload, dict) else None
            result = run_action(action)
            self._json(200 if result["ok"] else 502, result)
        except (ValueError, json.JSONDecodeError) as exc:
            self._json(400, {"error": _safe_client_error(exc, fallback="Invalid action request")})
        except Exception:
            self._json(500, {"error": "Action failed"})

    def _handle_intelligence_post(self) -> None:
        """Settings and connection-test routes. Never echo a credential value."""
        expected_origin = f"http://127.0.0.1:{self.server.server_port}"
        if self.headers.get("Origin") != expected_origin:
            self._json(403, {"error": "Cross-origin requests are not accepted"})
            return
        if self.headers.get_content_type() != "application/json":
            self._json(415, {"error": "application/json is required"})
            return
        try:
            length = int(self.headers.get("Content-Length", "0"))
        except ValueError:
            length = 0
        if length < 1 or length > 8192:
            self._json(413, {"error": "Invalid request size"})
            return
        try:
            payload = json.loads(self.rfile.read(length)) or {}
        except (ValueError, json.JSONDecodeError):
            self._json(400, {"error": "Invalid JSON body"})
            return
        if not isinstance(payload, dict):
            self._json(400, {"error": "JSON object required"})
            return
        route = self.path
        global APPROVED_FREE_MODELS
        if route == "/api/intelligence/models/refresh":
            outcome = _free_registry().refresh(force=True)
            result = {"ok": bool(outcome.get("refreshed")), "detail": outcome,
                      "audit": _free_registry().audit()}
            APPROVED_FREE_MODELS = frozenset(_free_registry().approved_models())
            self._json(200 if result["ok"] else 502, result)
            return
        if route in {"/api/intelligence/models/approve", "/api/intelligence/models/reject"}:
            model_id = str(payload.get("model_id") or "").strip()
            try:
                if route.endswith("approve"):
                    result = {"ok": True, "detail": _free_registry().approve(model_id)}
                else:
                    result = {"ok": True, "detail": _free_registry().reject(
                        model_id, str(payload.get("reason") or "Architect rejection"))}
                APPROVED_FREE_MODELS = frozenset(_free_registry().approved_models())
            except ValueError as exc:
                self._json(400, {"ok": False, "error": _safe_client_error(exc, fallback="Invalid model request")})
                return
            ORCHESTRATOR = None
            self._json(200, result)
            return
        if route == "/api/intelligence/models/test":
            model_id = str(payload.get("model_id") or "").strip()
            key, _source = _read_api_key()
            if not key:
                self._json(502, {"ok": False, "error": "No configured credential for testing"})
                return
            tasks = ["basic", "reasoning", "structured", "tools"]
            results = []
            score = 0
            for task in tasks:
                try:
                    outcome = model_tester.run_test(model_id, key, task=task)
                    results.append(outcome)
                    score += 25
                except Exception as exc:
                    results.append({"task": task, "ok": False, "error": "Test failed"})
            _free_registry().record_test(model_id, results, score)
            ORCHESTRATOR = None
            self._json(200 if score else 502, {"ok": score > 0, "results": results, "score": score})
            return
        if route == "/api/intelligence/api-key":
            result = _save_api_key(str(payload.get("api_key", "")))
        elif route == "/api/intelligence/api-key/remove":
            result = _remove_api_key()
        elif route == "/api/intelligence/model":
            model = str(payload.get("model", "")).strip()
            if model:
                error = _validate_model(model)
                if error:
                    self._json(400, {"ok": False, "reason": "unapproved_model", "detail": error})
                    return
            config = _load_intelligence_config()
            config["manual_model_override"] = model or None
            _save_intelligence_config(config)
            result = {"ok": True, "manual_model_override": model or None,
                      "automatic_selection": not bool(model)}
        elif route == "/api/intelligence/test":
            result = test_provider_connection()
        else:
            self._json(404, {"error": "Not found"})
            return
        status = 200 if result.get("ok") else 502
        self._json(status, result)

    def _handle_conversations(self) -> None:
        expected_origin = f"http://127.0.0.1:{self.server.server_port}"
        if self.headers.get("Origin") != expected_origin:
            self._json(403, {"error": "Cross-origin requests are not accepted"})
            return
        try:
            length = int(self.headers.get("Content-Length", "0"))
        except ValueError:
            length = 0
        if length > 1024:
            self._json(413, {"error": "Invalid request size"})
            return
        title = "New conversation"
        if 0 < length <= 1024:
            try:
                payload = json.loads(self.rfile.read(length))
                if isinstance(payload, dict) and isinstance(payload.get("title"), str):
                    title = payload["title"][:80]
            except (ValueError, json.JSONDecodeError):
                pass
        try:
            conv_id = _create_conversation(title)
        except Exception:
            self._json(500, {"error": "Conversation request failed"})
            return
        self._json(200, {"id": conv_id, "title": title})

    def _handle_sell(self) -> None:
        """Explicit click-to-sell request. CapitalGovernor still decides."""
        expected_origin = f"http://127.0.0.1:{self.server.server_port}"
        if self.headers.get("Origin") != expected_origin:
            self._json(403, {"error": "Cross-origin requests are not accepted"})
            return
        if self.headers.get_content_type() != "application/json":
            self._json(415, {"error": "application/json is required"})
            return
        try:
            length = int(self.headers.get("Content-Length", "0"))
        except ValueError:
            length = 0
        if length < 1 or length > 512:
            self._json(413, {"error": "Invalid request size"})
            return
        try:
            payload = json.loads(self.rfile.read(length))
            raw_lot_id = payload.get("lot_id") if isinstance(payload, dict) else None
            lot_id = raw_lot_id.strip() if isinstance(raw_lot_id, str) else ""
        except (ValueError, json.JSONDecodeError):
            self._json(400, {"error": "Invalid JSON body"})
            return
        if not re.fullmatch(r"[A-Za-z0-9_-]{1,80}", lot_id):
            self._json(400, {"error": "Invalid lot ID"})
            return
        try:
            result = subprocess.run(
                _container_command("exec", "spectra-alpha2-core", "python", "-m",
                                   "spectra_alpha2", "sell", "--lot", lot_id),
                capture_output=True, text=True, timeout=90, check=False)
            data = json.loads((result.stdout or "").strip().splitlines()[-1])
        except (OSError, subprocess.SubprocessError, ValueError, IndexError):
            self._json(502, {"ok": False, "error": "Sell request failed"})
            return
        self._json(200 if data.get("ok") else 502, data)

    def _handle_chat(self) -> None:
        expected_origin = f"http://127.0.0.1:{self.server.server_port}"
        if self.headers.get("Origin") != expected_origin:
            self._json(403, {"error": "Cross-origin requests are not accepted"})
            return
        if self.headers.get_content_type() != "application/json":
            self._json(415, {"error": "application/json is required"})
            return
        try:
            length = int(self.headers.get("Content-Length", "0"))
        except ValueError:
            length = 0
        if length < 1 or length > 4096:
            self._json(413, {"error": "Invalid request size"})
            return
        try:
            payload = json.loads(self.rfile.read(length))
            message = payload.get("message") if isinstance(payload, dict) else None
            if not isinstance(message, str) or not message.strip():
                self._json(400, {"error": "message is required"})
                return
            conv_id = payload.get("conversation_id") if isinstance(payload, dict) else None
            if not conv_id:
                conv_id = _create_conversation(message.strip()[:40])
            history = _get_messages(conv_id)
            _add_message(conv_id, "user", message.strip())
            chart, _requested_pair = _chart_for_message(message.strip())
            if chart is not None:
                # The chart is an application capability, not a model-generated
                # image. Data retrieval and rendering happen before inference.
                if chart.get("ok"):
                    observed = chart_data.market_summary(chart["dataset"])
                    try:
                        result = _chat_result(
                            chart_data.chart_context_message(message.strip(), chart),
                            history=history)
                        reply = result["reply"].strip() if result["ok"] and result["reply"].strip() else observed
                    except Exception:
                        reply = observed
                else:
                    reply = (f"Chart unavailable: {chart.get('detail') or chart.get('error')}. "
                             f"No price or candle data was invented, so no chart was rendered.")
                _add_message(conv_id, "assistant", reply, kind="chart", metadata=chart)
            else:
                reply = _chat_reply(message.strip(), history=history)
                _add_message(conv_id, "assistant", reply)
            self._json(200, {"reply": reply, "conversation_id": conv_id, "chart": chart})
        except (ValueError, json.JSONDecodeError) as exc:
            self._json(400, {"error": _safe_client_error(exc, fallback="Invalid chat request")})
        except Exception:
            self._json(500, {"error": "Chat request failed"})

    def log_message(self, fmt: str, *args) -> None:
        print(f"[SPECTRA DESKTOP] {fmt % args}")


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(prog="spectra-alpha2-desktop")
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=8765)
    args = parser.parse_args(argv)
    if args.host not in {"127.0.0.1", "localhost"}:
        parser.error("The desktop dashboard may only bind to loopback")
    if not 1 <= args.port <= 65535:
        parser.error("port must be between 1 and 65535")
    server = ThreadingHTTPServer(("127.0.0.1", args.port), DesktopHandler)
    try:
        _ensure_ws_started()
    except Exception:
        pass
    print(f"Spectra Finance Alpha 2.0 desktop dashboard listening on http://127.0.0.1:{args.port}")
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
