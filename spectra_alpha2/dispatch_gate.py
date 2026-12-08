"""Durable fail-closed operational dispatch authorization gate.

Paper-only mode answers which environment is permitted. This gate answers
whether NEW order dispatch is currently authorized at all. It is independent of
paper-only mode and defaults to HELD.
"""
from __future__ import annotations

import json
import os
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

DEFAULT_DISPATCH_AUTH_FILE = "/data/dispatch_authorization.json"


class DispatchHeld(RuntimeError):
    """Raised when order dispatch is not explicitly authorized."""


@dataclass(frozen=True)
class DispatchAuthorizationStatus:
    dispatch_authorized: bool
    held: bool
    reason: str
    operator: str | None
    issued_at: str | None
    path: str
    paper_only_ack: bool

    def as_dict(self) -> dict[str, Any]:
        return {
            "dispatch_authorized": self.dispatch_authorized,
            "held": self.held,
            "reason": self.reason,
            "operator": self.operator,
            "issued_at": self.issued_at,
            "path": self.path,
            "paper_only_ack": self.paper_only_ack,
        }


def dispatch_auth_file(environment: dict[str, str] | None = None) -> str:
    env = os.environ if environment is None else environment
    return (env.get("SPECTRA_DISPATCH_AUTH_FILE") or DEFAULT_DISPATCH_AUTH_FILE).strip() or DEFAULT_DISPATCH_AUTH_FILE


def load_dispatch_authorization(environment: dict[str, str] | None = None) -> DispatchAuthorizationStatus:
    path = dispatch_auth_file(environment)
    p = Path(path)
    if not p.exists():
        return DispatchAuthorizationStatus(False, True, "dispatch authorization file missing (fail-closed)", None, None, path, False)
    try:
        data = json.loads(p.read_text(encoding="utf-8"))
    except Exception:
        return DispatchAuthorizationStatus(False, True, "dispatch authorization file malformed (fail-closed)", None, None, path, False)
    if not isinstance(data, dict):
        return DispatchAuthorizationStatus(False, True, "dispatch authorization file invalid (fail-closed)", None, None, path, False)
    authorized = data.get("dispatch_authorized") is True
    paper_ack = data.get("paper_only_ack") is True
    operator = str(data.get("operator") or "").strip() or None
    reason = str(data.get("reason") or "").strip() or None
    issued_at = str(data.get("issued_at") or "").strip() or None
    if not authorized:
        return DispatchAuthorizationStatus(False, True, reason or "dispatch not authorized (fail-closed)", operator, issued_at, path, paper_ack)
    if not paper_ack:
        return DispatchAuthorizationStatus(False, True, "paper_only_ack missing/false (fail-closed)", operator, issued_at, path, paper_ack)
    if not operator or not reason or not issued_at:
        return DispatchAuthorizationStatus(False, True, "operator/reason/issued_at required (fail-closed)", operator, issued_at, path, paper_ack)
    return DispatchAuthorizationStatus(True, False, reason, operator, issued_at, path, paper_ack)


def assert_dispatch_authorized(*, action: str, environment: dict[str, str] | None = None) -> DispatchAuthorizationStatus:
    status = load_dispatch_authorization(environment)
    if status.held or not status.dispatch_authorized:
        raise DispatchHeld(f"dispatch held for {action}: {status.reason}")
    return status


def write_dispatch_authorization(*, operator: str, reason: str, environment: dict[str, str] | None = None, paper_only_ack: bool = True) -> DispatchAuthorizationStatus:
    """Explicit operator action. Do NOT call automatically/startup/health checks."""
    path = dispatch_auth_file(environment)
    payload = {
        "dispatch_authorized": True,
        "paper_only_ack": bool(paper_only_ack),
        "operator": str(operator).strip(),
        "reason": str(reason).strip(),
        "issued_at": datetime.now(timezone.utc).isoformat(),
    }
    if not payload["operator"] or not payload["reason"] or paper_only_ack is not True:
        raise DispatchHeld("explicit operator, reason, and paper_only_ack=true required")
    p = Path(path)
    p.parent.mkdir(parents=True, exist_ok=True)
    tmp = p.with_suffix(".tmp")
    tmp.write_text(json.dumps(payload, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    tmp.replace(p)
    return load_dispatch_authorization(environment)


def revoke_dispatch_authorization(*, operator: str, reason: str, environment: dict[str, str] | None = None) -> DispatchAuthorizationStatus:
    path = dispatch_auth_file(environment)
    payload = {
        "dispatch_authorized": False,
        "paper_only_ack": False,
        "operator": str(operator).strip(),
        "reason": str(reason).strip() or "dispatch revoked",
        "issued_at": datetime.now(timezone.utc).isoformat(),
    }
    p = Path(path)
    p.parent.mkdir(parents=True, exist_ok=True)
    tmp = p.with_suffix(".tmp")
    tmp.write_text(json.dumps(payload, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    tmp.replace(p)
    return load_dispatch_authorization(environment)
