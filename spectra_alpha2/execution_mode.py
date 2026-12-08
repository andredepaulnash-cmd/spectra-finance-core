"""Central execution-mode guard for order-mutating operations.

Paper-only does not mean mutation-free. Every order-mutating path must pass
through this guard before any exchange mutation.
"""
from __future__ import annotations

from dataclasses import dataclass
from enum import Enum
from typing import Mapping


class ExecutionModeGuardError(RuntimeError):
    """Order mutation denied by execution-mode guard."""


class RuntimeExecutionMode(str, Enum):
    CONNECTED_PAPER_EXECUTION = "CONNECTED_PAPER_EXECUTION"
    ISOLATED_PAPER_TEST = "ISOLATED_PAPER_TEST"
    CONNECTED_READ_ONLY = "CONNECTED_READ_ONLY"
    LIVE_EXECUTION = "LIVE_EXECUTION"


# Legacy aliases accepted for backward compatibility with existing profile config.
_LEGACY = {
    "PAPER": RuntimeExecutionMode.CONNECTED_PAPER_EXECUTION,
    "LIVE": RuntimeExecutionMode.LIVE_EXECUTION,
}

_CONNECTED_CONNECTORS = frozenset({"kraken_paper_trade"})


@dataclass(frozen=True, slots=True)
class ExecutionModeGuard:
    mode: RuntimeExecutionMode
    connected_account: str
    connected_connector: str
    isolated_connectors: frozenset[str]

    @classmethod
    def from_environment(cls, env: Mapping[str, str]) -> "ExecutionModeGuard":
        raw = str(env.get("SPECTRA_EXECUTION_MODE", "CONNECTED_PAPER_EXECUTION")).strip().upper()
        mode = _LEGACY.get(raw)
        if mode is None:
            try:
                mode = RuntimeExecutionMode(raw)
            except ValueError as exc:
                raise ExecutionModeGuardError(
                    "SPECTRA_EXECUTION_MODE must be CONNECTED_PAPER_EXECUTION, "
                    "ISOLATED_PAPER_TEST, CONNECTED_READ_ONLY, or LIVE_EXECUTION"
                ) from exc

        connected_account = str(env.get("SPECTRA_PAPER_ACCOUNT", "master_account")).strip() or "master_account"
        connected_connector = str(env.get("SPECTRA_PAPER_CONNECTOR", "kraken_paper_trade")).strip().lower() or "kraken_paper_trade"
        if connected_connector not in _CONNECTED_CONNECTORS:
            raise ExecutionModeGuardError("connected paper connector identity is unknown or invalid")

        raw_isolated = str(env.get("SPECTRA_ISOLATED_PAPER_CONNECTORS", "")).strip()
        isolated = frozenset(
            item.strip().lower() for item in raw_isolated.split(",") if item.strip()
        )
        if mode is RuntimeExecutionMode.ISOLATED_PAPER_TEST:
            if not isolated and str(env.get("SPECTRA_ISOLATED_PAPER_TEST_FIXTURE", "")).strip().lower() == "true":
                isolated = frozenset({connected_connector})
            if not isolated:
                raise ExecutionModeGuardError(
                    "ISOLATED_PAPER_TEST requires SPECTRA_ISOLATED_PAPER_CONNECTORS or "
                    "SPECTRA_ISOLATED_PAPER_TEST_FIXTURE=true"
                )
            for conn in isolated:
                if not conn.endswith("_paper_trade"):
                    raise ExecutionModeGuardError(
                        f"isolated paper connector '{conn}' must be a paper-trade connector"
                    )

        if mode is RuntimeExecutionMode.LIVE_EXECUTION:
            if str(env.get("SPECTRA_LIVE_PROFILE_ENABLED", "")).strip().lower() != "true":
                raise ExecutionModeGuardError("LIVE_EXECUTION is not explicitly enabled")

        return cls(
            mode=mode,
            connected_account=connected_account,
            connected_connector=connected_connector,
            isolated_connectors=isolated,
        )

    def assert_order_mutation_allowed(
        self,
        *,
        operation: str,
        connector_name: str,
        account_name: str | None = None,
        order_id: str | None = None,
    ) -> None:
        op = str(operation or "").strip() or "unknown"
        connector = str(connector_name or "").strip().lower()
        account = str(account_name or self.connected_account).strip()
        if not connector:
            raise ExecutionModeGuardError(f"{op}: connector is required")

        if self.mode is RuntimeExecutionMode.LIVE_EXECUTION:
            raise ExecutionModeGuardError(f"{op}: LIVE_EXECUTION is disabled for this campaign")

        if self.mode is RuntimeExecutionMode.CONNECTED_READ_ONLY:
            raise ExecutionModeGuardError(
                f"{op}: connected-account mutation denied in CONNECTED_READ_ONLY"
                + (f" (order_id={order_id})" if order_id else "")
            )

        if self.mode is RuntimeExecutionMode.ISOLATED_PAPER_TEST:
            if connector not in self.isolated_connectors:
                raise ExecutionModeGuardError(
                    f"{op}: connector '{connector}' is not an explicitly configured isolated test connector"
                )
            return

        # CONNECTED_PAPER_EXECUTION - only the known connected paper connector/account.
        if connector != self.connected_connector:
            raise ExecutionModeGuardError(
                f"{op}: connector '{connector}' is not the connected paper connector"
            )
        if account != self.connected_account:
            raise ExecutionModeGuardError(
                f"{op}: account '{account}' is not the connected paper account"
            )

    def assert_read_allowed(self, *, operation: str) -> None:
        if self.mode is RuntimeExecutionMode.LIVE_EXECUTION:
            raise ExecutionModeGuardError(f"{operation}: LIVE_EXECUTION is disabled for this campaign")
