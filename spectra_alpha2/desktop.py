"""Local desktop dashboard for Spectra Finance Alpha 2.0.

The UI server binds to loopback only. It exposes operational status and a small,
allowlisted set of paper-stack controls; it has no order or live-execution API.
"""
from __future__ import annotations

import argparse
import base64
import json
import os
import re
import shutil
import socket
import sqlite3
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
import subprocess
import urllib.error
import urllib.request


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


def _core_status() -> dict:
    result = subprocess.run(
        _container_command("exec", "spectra-alpha2-core", "python", "-m", "spectra_alpha2", "status"),
        capture_output=True,
        text=True,
        timeout=8,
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
    model = _load_intelligence_config()["selected_model"]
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
APPROVED_FREE_MODELS = frozenset({
    "meta-llama/llama-3.1-8b-instruct:free",
    "meta-llama/llama-3.2-3b-instruct:free",
    "google/gemma-2-9b-it:free",
    "mistralai/mistral-7b-instruct:free",
    "qwen/qwen-2.5-7b-instruct:free",
})


def _validate_model(model: str) -> str | None:
    """Validate model against approved free-model allowlist. Returns error message or None."""
    if not model:
        return "Model name is empty."
    if model not in APPROVED_FREE_MODELS:
        return (
            "Model '" + model + "' is not in the approved free-model allowlist. "
            "Approved models: " + ", ".join(sorted(APPROVED_FREE_MODELS))
        )
    if not model.endswith(":free"):
        return "Model '" + model + "' does not have a :free suffix. Only free models are permitted."
    return None


# --- Spectra Intelligence credential + provider policy ---------------------
# Intelligence is independent of Core. It cannot place orders or authorize
# capital. The key never enters frontend assets, logs, API responses, or .env.
OPENROUTER_CHAT_URL = "https://openrouter.ai/api/v1/chat/completions"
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
    selected = config.get("selected_model", DEFAULT_MODEL)
    if _validate_model(selected):
        selected = DEFAULT_MODEL
    return {"selected_model": selected}


def _save_intelligence_config(config: dict) -> None:
    _ensure_private_dir()
    fd = os.open(INTELLIGENCE_CONFIG_FILE, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as handle:
        json.dump({"selected_model": config.get("selected_model", DEFAULT_MODEL)}, handle)
    os.chmod(INTELLIGENCE_CONFIG_FILE, 0o600)


def _model_order(selected: str) -> list[str]:
    """Failover order: selected approved free model first, then approved free models only."""
    if _validate_model(selected):
        selected = DEFAULT_MODEL
    return [selected] + sorted(m for m in APPROVED_FREE_MODELS if m != selected)


def intelligence_config_payload() -> dict:
    """Status only. This response never contains a credential value."""
    key, source = _read_api_key()
    selected = _load_intelligence_config()["selected_model"]
    backend = _credential_backend()
    return {
        "provider": "openrouter",
        "configured": bool(key),
        "credential_source": source if key else "none",
        "credential_backend": backend,
        "api_key_value": None,
        "approved_models": sorted(APPROVED_FREE_MODELS),
        "selected_model": selected,
        "failover_order": _model_order(selected),
        "policy": {
            "free_only": True,
            "no_paid_fallback": True,
            "strict_budget_usd": 0,
            "provider_discovery": False,
            "allowlist_approval_required": True,
        },
        "storage_note": (
            "Credential stored in the OS Secret Service (libsecret)."
            if backend == "secret-service"
            else "Secret Service unavailable; credential stored in a 0600 file in ~/.config/spectra-alpha2/ (never in browser storage)."
        ),
    }


def _reason_detail(reason: str | None) -> str:
    return PROVIDER_REASONS.get(reason or "provider_error", PROVIDER_REASONS["provider_error"])


def _provider_request(api_key: str, model: str, message: str, *, max_tokens: int, timeout: int) -> tuple[str | None, str | None]:
    """One bounded OpenRouter request. Returns (content, error_reason)."""
    if _validate_model(model):
        return None, "no_approved_model"
    request = urllib.request.Request(
        OPENROUTER_CHAT_URL,
        data=json.dumps({
            "model": model,
            "messages": [
                {"role": "system", "content": (
                    "You are Spectra, the AI intelligence of Spectra Finance Alpha 2.0. "
                    "You are a financial analysis assistant. You do not execute trades. "
                    "You analyze, explain, and recommend. Paper trading only. "
                    "Be concise and professional."
                )},
                {"role": "user", "content": message},
            ],
            "max_tokens": max_tokens,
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
    except urllib.error.HTTPError as exc:
        code = exc.code
        if code in (401, 403):
            return None, "invalid_credential"
        if code == 402:
            return None, "paid_requirement"
        if code == 429:
            return None, "rate_limited"
        if 500 <= code < 600:
            return None, "provider_outage"
        return None, "provider_error"
    except (urllib.error.URLError, TimeoutError, socket.timeout, OSError):
        return None, "network_failure"
    except (json.JSONDecodeError, UnicodeDecodeError, ValueError):
        return None, "provider_error"
    choices = body.get("choices", []) if isinstance(body, dict) else []
    if not choices:
        return None, "no_choices"
    content = choices[0].get("message", {}).get("content")
    return (content or ""), None


def test_provider_connection() -> dict:
    """Non-trading provider test using only approved free models."""
    key, source = _read_api_key()
    if not key:
        return {"ok": False, "reason": "no_credential", "detail": _reason_detail("no_credential")}
    if not APPROVED_FREE_MODELS:
        return {"ok": False, "reason": "no_approved_model", "detail": _reason_detail("no_approved_model")}
    selected = _load_intelligence_config()["selected_model"]
    errors = []
    for model in _model_order(selected):
        _, error = _provider_request(key, model, "Reply with the single word: ready",
                                     max_tokens=8, timeout=10)
        if error is None:
            return {"ok": True, "reason": "ok", "model": model,
                    "credential_source": source, "detail": "OpenRouter connection verified on an approved free model."}
        errors.append(error)
        if error in {"invalid_credential", "paid_requirement", "no_approved_model"}:
            break
    reason = "all_models_failed" if len(errors) > 1 else (errors[0] if errors else "provider_error")
    return {"ok": False, "reason": reason, "detail": _reason_detail(reason),
            "credential_source": source, "attempted_models": len(errors)}


def _chat_reply(message: str) -> str:
    """Return a reply from Spectra Intelligence using approved free models only."""
    api_key, source = _read_api_key()
    if not api_key:
        return (
            "Intelligence is not configured. Add an OpenRouter API key in "
            "Settings → Intelligence Configuration. Only approved free models are used "
            "(no paid fallback). Core status: "
            + ("online" if _core_status_online() else "stopped") + "."
        )
    models = _model_order(_load_intelligence_config()["selected_model"])
    if not models:
        return "Intelligence unavailable: " + _reason_detail("no_approved_model")
    errors = []
    for model in models:
        content, error = _provider_request(api_key, model, message, max_tokens=500, timeout=30)
        if error is None:
            return content or "Model returned no content."
        errors.append(error)
        if error in {"invalid_credential", "paid_requirement", "no_approved_model"}:
            break
    reason = "all_models_failed" if len(errors) > 1 else (errors[0] if errors else "provider_error")
    return "Intelligence unavailable: " + _reason_detail(reason)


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
        elif self.path == "/api/intelligence/config":
            self._json(200, intelligence_config_payload())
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
        if route == "/api/intelligence/api-key":
            result = _save_api_key(str(payload.get("api_key", "")))
        elif route == "/api/intelligence/api-key/remove":
            result = _remove_api_key()
        elif route == "/api/intelligence/model":
            model = str(payload.get("model", ""))
            error = _validate_model(model)
            if error:
                self._json(400, {"ok": False, "reason": "unapproved_model", "detail": error})
                return
            config = _load_intelligence_config()
            config["selected_model"] = model
            _save_intelligence_config(config)
            result = {"ok": True, "selected_model": model}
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
            _add_message(conv_id, "user", message.strip())
            reply = _chat_reply(message.strip())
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
