"""Local desktop dashboard for Spectra Finance Alpha 2.0.

The UI server binds to loopback only. It exposes operational status and a small,
allowlisted set of paper-stack controls; it has no order or live-execution API.
"""
from __future__ import annotations

import argparse
import base64
import json
import os
from decimal import Decimal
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
import urllib.request

from spectra_alpha2 import intelligence, model_catalog, model_tester, portfolio
from spectra_alpha2.free_model_registry import FreeModelRegistry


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
            "SELECT role, content, timestamp FROM messages WHERE conversation_id = ? ORDER BY id",
            (conversation_id,),
        ).fetchall()
        return [dict(r) for r in rows]
    finally:
        conn.close()


def _add_message(conversation_id: str, role: str, content: str) -> None:
    now = time.time()
    conn = _conversation_db()
    try:
        conn.execute(
            "INSERT INTO messages (conversation_id, role, content, timestamp) VALUES (?, ?, ?, ?)",
            (conversation_id, role, content, now),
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
    except (OSError, urllib.error.URLError, TimeoutError) as exc:
        return {"online": False, "paper_flags_valid": paper_flags, "detail": str(exc)[:300]}


# A busy paper Core can take >12s to build its read-only status snapshot.
# The previous 8s budget reported a healthy, running Core as offline.
CORE_STATUS_TIMEOUT_SECONDS = 25


def _core_status() -> dict:
    result = subprocess.run(
        _container_command("exec", "spectra-alpha2-core", "python", "-m", "spectra_alpha2", "status"),
        capture_output=True,
        text=True,
        timeout=CORE_STATUS_TIMEOUT_SECONDS,
        check=False,
    )
    if result.returncode:
        raise RuntimeError((result.stderr or result.stdout or "Core status command failed").strip()[-1200:])
    payload = json.loads(result.stdout)
    if not isinstance(payload, dict):
        raise RuntimeError("Core status response was not a JSON object")
    return payload


_CYCLE_CACHE: dict = {"at": 0.0, "value": {}}


def _last_cycle() -> dict:
    """Last completed portfolio cycle from Core logs. Read-only, short-lived cache."""
    now = time.time()
    if now - _CYCLE_CACHE["at"] < 60:
        return _CYCLE_CACHE["value"]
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
                value = json.loads(raw)
                if isinstance(value, dict):
                    _CYCLE_CACHE["value"] = value
                    break
            except json.JSONDecodeError:
                continue
    except (OSError, subprocess.SubprocessError, ValueError):
        pass
    return _CYCLE_CACHE["value"]


def _policy_from_env() -> dict:
    env = _read_env(CORE_ENV)
    return {
        "min_quote_volume_24h": env.get("SPECTRA_MIN_QUOTE_VOLUME_24H", "100000"),
        "max_spread_fraction": env.get("SPECTRA_MAX_SPREAD_FRACTION", "0.01"),
        "max_slippage_fraction": env.get("SPECTRA_MAX_SLIPPAGE_FRACTION", "0.005"),
        "max_positions": env.get("SPECTRA_MAX_POSITIONS", "50"),
    }


PORTFOLIO_CACHE: dict = {"at": 0.0, "value": None}
LEDGER_CACHE: dict = {"at": 0.0, "value": None}
MARKET_CACHE: dict = {"at": 0.0, "value": None}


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
        exceptions = [dict(row) for row in connection.execute(
            "SELECT event_type,entity_id,payload,occurred_at FROM events "
            "WHERE event_type IN ('RESERVATION_RELEASED','FILL_SETTLED','ORDER_ID_BOUND',"
            "'AUTHORIZATION_CONSUMED','RECOVERY_RESERVED','VCAP_SHARD_ACTIVATED',"
            "'VCAP_SHARD_RECYCLED','POSITION_FLAGGED_MANUAL_REVIEW') "
            "ORDER BY occurred_at DESC LIMIT 500")]
        has_steps = connection.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='position_steps'").fetchone()
        has_shards = connection.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='vcap_shards'").fetchone()
        steps = [dict(row) for row in connection.execute("SELECT * FROM position_steps")] if has_steps else []
        shards = [dict(row) for row in connection.execute("SELECT * FROM vcap_shards")] if has_shards else []
    finally:
        connection.close()
    value = {"lots": lots, "positions": positions, "reservations": reservations,
             "events": exceptions, "steps": steps, "shards": shards, "pools": pools}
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
        return MARKET_CACHE["value"]
    payload = _api_get("/market-data/tickers", timeout=10)
    tickers = (payload.get("tickers") or {}).get("kraken_paper_trade") or {}
    MARKET_CACHE["value"] = tickers
    MARKET_CACHE["at"] = now
    return tickers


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


def portfolio_payload() -> dict:
    """Read-only portfolio valuation with explicit data-quality states."""
    errors = []
    try:
        ledger = _ledger_snapshot()
    except (OSError, sqlite3.Error, RuntimeError, subprocess.SubprocessError) as exc:
        errors.append("Core ledger unavailable: " + str(exc)[:200])
        ledger = {"lots": [], "positions": {}, "reservations": {}, "events": [],
                  "steps": [], "shards": [], "pools": []}
    try:
        tickers = _market_tickers()
    except (OSError, ValueError, urllib.error.URLError) as exc:
        errors.append("Market prices unavailable: " + str(exc)[:200])
        tickers = {}
    orders = {str(order.get("order_id")): order for order in _connector_orders()}
    for reservation in ledger["reservations"].values():
        order = orders.get(str(reservation.get("order_id") or ""))
        if not order:
            continue
        status = str(order.get("status") or "")
        if reservation.get("status") == "RELEASED" and status in {"FILLED", "PARTIALLY_FILLED"}:
            reservation["reconciliation_exception"] = True
        if reservation.get("status") == "SUBMITTED" and status in {"PARTIALLY_FILLED", "OPEN"}:
            reservation["uncertain"] = True
    rows = portfolio.build_rows(
        ledger["lots"], ledger["positions"], ledger["reservations"], tickers)
    steps_by_position: dict[str, list[dict]] = {}
    for step in ledger.get("steps", []):
        # The durable recovery table stores the stage as action_type; older
        # fixtures/payloads may supply stage directly. Normalize at the boundary.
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
        "capital_recycled": str(next((pool["recovered"] for pool in ledger["pools"]
                                      if pool["pool_id"] == "INITIAL"), "0")),
        "concentration": _portfolio_concentration(summary),
        "positions_at_recovery_stage": stage_counts,
    }
    return {
        "strategy": strategy,
        "rows": [{k: v for k, v in row.items() if not k.startswith("_")} for row in rows],
        "positions": {k: v for k, v in ledger["positions"].items()},
        "summary": {k: v for k, v in summary.items() if not k.startswith("_")},
        "events": ledger["events"],
        "market_feed": {"connector": "kraken_paper_trade", "ticker_count": len(tickers),
                        "freshness_seconds": portfolio.STALE_SECONDS},
        "errors": errors,
        "account_equity": None,
        "account_equity_note": "Account equity is not asserted; only ledger-confirmed positions are valued.",
    }


def status_payload() -> dict:
    api = _api_health()
    try:
        core = _core_status()
        core_online = True
        core_error = ""
    except (OSError, subprocess.SubprocessError, RuntimeError, ValueError, json.JSONDecodeError) as exc:
        core = {}
        core_online = False
        core_error = str(exc)[:500]
    return {
        "paper_only": api.get("paper_flags_valid", False),
        "live_execution": False,
        "connector": "kraken_paper_trade",
        "api": api,
        "core_online": core_online,
        "core_error": core_error,
        "core": core,
        "cycle": _last_cycle(),
        "policy": _policy_from_env(),
    }


def readiness_payload() -> dict:
    """Read-only first-run readiness summary. No trading action is performed."""
    api = _api_health()
    core_online = False
    core_error = ""
    core_status = "unavailable"
    try:
        core = _core_status()
        core_online = True
        core_status = "online"
    except Exception as exc:
        core_error = str(exc)[:300]
        if "state improper" in str(exc).lower() or "not running" in str(exc).lower():
            core_status = "stopped"
    override = _load_intelligence_config()["manual_model_override"]
    model = override or INTELLIGENCE_DEFAULT_MODEL
    model_error = _validate_model(model)
    key, _source = _read_api_key()
    has_key = bool(key)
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
        "policy": {
            "paper_account": 25000,
            "initial_pool": 6250,
            "recovery_pool": 18750,
            "target_positions": 50,
            "hard_maximum": 74,
            "max_new_per_cycle": 10,
            "initial_entry": 30,
            "per_asset_cap": 1000,
            "net_profit_target": 0.0174,
            "vcap_dca": "disabled",
        },
    }


def run_action(action: str) -> dict:
    if action not in ALLOWED_ACTIONS:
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
APPROVED_FREE_MODELS = frozenset(FreeModelRegistry().approved_models())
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
    APPROVED_FREE_MODELS = frozenset(_free_registry().approved_models())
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
    return {"content": choices[0].get("message", {}).get("content") or "",
            "error": None, "usage": usage, "rate_limits": rate_limits}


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


def _chat_reply(message: str, history: list[dict] | None = None) -> str:
    """Reply via adaptive routing. No Core dependency and no trading capability."""
    api_key, _source = _read_api_key()
    result = _orchestrator().respond(
        api_key, message, history=history,
        manual_override=_load_intelligence_config()["manual_model_override"])
    return result["reply"]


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
        elif self.path == "/api/status":
            try:
                self._json(200, status_payload())
            except Exception as exc:
                self._json(503, {"error": str(exc)[:500], "paper_only": True, "live_execution": False})
        elif self.path == "/api/logs":
            self._json(200, {"logs": recent_logs()})
        elif self.path == "/api/chat":
            self._json(405, {"error": "Use POST /api/chat"})
        elif self.path == "/api/readiness":
            self._json(200, readiness_payload())
        elif self.path == "/api/portfolio":
            try:
                self._json(200, portfolio_payload())
            except portfolio.PortfolioDataError as exc:
                self._json(503, {"error": "PORTFOLIO_DATA_INTEGRITY: " + str(exc)[:450],
                                 "data_integrity": True, "rows": [], "summary": {}})
            except Exception as exc:
                self._json(503, {"error": str(exc)[:500], "rows": [], "summary": {}})
        elif self.path == "/api/intelligence/config":
            self._json(200, intelligence_config_payload())
        elif self.path == "/api/intelligence/trace":
            self._json(200, _orchestrator().trace())
        elif self.path == "/api/conversations":
            self._json(200, {"conversations": _list_conversations()})
        elif self.path.startswith("/api/conversations/") and self.path.endswith("/messages"):
            parts = self.path.split("/")
            if len(parts) == 5:
                conv_id = parts[3]
                self._json(200, {"messages": _get_messages(conv_id)})
            else:
                self._json(404, {"error": "Not found"})
        else:
            self._json(404, {"error": "Not found"})

    def do_POST(self) -> None:
        if not self._host_allowed():
            self._json(403, {"error": "Only the loopback host is accepted"})
            return
        if self.path == "/api/chat":
            self._handle_chat()
            return
        if self.path == "/api/conversations":
            self._handle_conversations()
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
            self._json(400, {"error": str(exc)})
        except Exception as exc:
            self._json(500, {"error": str(exc)[:1000]})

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
                self._json(400, {"ok": False, "error": str(exc)[:300]})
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
                    results.append({"task": task, "ok": False, "error": type(exc).__name__ + ": " + str(exc)[:200]})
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
        title = "New conversation"
        if 0 < length <= 1024:
            try:
                payload = json.loads(self.rfile.read(length))
                if isinstance(payload, dict) and isinstance(payload.get("title"), str):
                    title = payload["title"][:80]
            except (ValueError, json.JSONDecodeError):
                pass
        conv_id = _create_conversation(title)
        self._json(200, {"id": conv_id, "title": title})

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
            reply = _chat_reply(message.strip(), history=history)
            _add_message(conv_id, "assistant", reply)
            self._json(200, {"reply": reply, "conversation_id": conv_id})
        except (ValueError, json.JSONDecodeError) as exc:
            self._json(400, {"error": str(exc)})
        except Exception as exc:
            self._json(500, {"error": str(exc)[:500]})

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
