"""Local desktop dashboard for Spectra Finance Alpha 2.0.

The UI server binds to loopback only. It exposes operational status and a small,
allowlisted set of paper-stack controls; it has no order or live-execution API.
"""
from __future__ import annotations

import argparse
import base64
import json
import os
import shutil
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
    request = urllib.request.Request("http://127.0.0.1:8002/spectra/health")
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
    model = os.environ.get("SPECTRA_INTELLIGENCE_MODEL", "meta-llama/llama-3.1-8b-instruct:free")
    model_error = _validate_model(model)
    has_key = bool(os.environ.get("OPENROUTER_API_KEY", "").strip())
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


def _chat_reply(message: str) -> str:
    """Return a reply from Spectra Intelligence.

    Uses OpenRouter free models only. If no API key is configured,
    returns a helpful message about configuration.
    """
    api_key = os.environ.get("OPENROUTER_API_KEY", "").strip()
    if not api_key:
        return (
            "Intelligence is not configured. Set OPENROUTER_API_KEY in your environment "
            "to enable Spectra Intelligence. Only free models are used (no paid fallback). "
            "Core status: " + ("online" if _core_status_online() else "stopped") + "."
        )
    model = os.environ.get("SPECTRA_INTELLIGENCE_MODEL", "meta-llama/llama-3.1-8b-instruct:free")
    model_error = _validate_model(model)
    if model_error:
        return "Intelligence unavailable: " + model_error
    try:
        request = urllib.request.Request(
            "https://openrouter.ai/api/v1/chat/completions",
            data=json.dumps({
                "model": model,
                "messages": [
                    {"role": "system", "content": "You are Spectra, the AI intelligence of Spectra Finance Alpha 2.0. You are a financial analysis assistant. You do not execute trades. You analyze, explain, and recommend. Paper trading only. Be concise and professional."},
                    {"role": "user", "content": message},
                ],
                "max_tokens": 500,
            }).encode("utf-8"),
            headers={
                "Authorization": f"Bearer {api_key}",
                "Content-Type": "application/json",
                "HTTP-Referer": "https://spectra-finance.local",
                "X-Title": "Spectra Finance Alpha 2.0",
            },
        )
        with urllib.request.urlopen(request, timeout=30) as response:
            body = json.loads(response.read().decode("utf-8"))
            choices = body.get("choices", [])
            if choices:
                return choices[0].get("message", {}).get("content", "No response from model.")
            return "Model returned no choices."
    except Exception as exc:
        return f"Intelligence temporarily unavailable: {str(exc)[:200]}"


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
        self.send_header("Content-Security-Policy", "default-src 'self'; style-src 'self' 'unsafe-inline'; script-src 'self' 'unsafe-inline'; connect-src 'self'")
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
