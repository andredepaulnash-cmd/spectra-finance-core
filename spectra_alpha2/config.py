"""Validated runtime configuration for the paper-only Alpha 2.0 service."""
from __future__ import annotations

import os
from dataclasses import dataclass
from decimal import Decimal
from pathlib import Path

from .policy import INITIAL_TARGET_POSITIONS, MAX_NEW_POSITIONS_PER_CYCLE, MAX_OPEN_POSITIONS
from .safety import PaperSafetySettings
from .recovery import RecoveryPolicy


@dataclass(frozen=True, slots=True)
class Alpha2Config:
    database_path: Path
    hummingbot_api_url: str
    hummingbot_api_username: str
    hummingbot_api_password: str
    scan_interval_seconds: float
    target_positions: int
    max_new_positions_per_cycle: int
    min_quote_volume_24h: Decimal | None
    entry_quote_assets: frozenset[str]
    max_spread_fraction: Decimal
    max_slippage_fraction: Decimal
    order_timeout_seconds: float
    recovery_policy: RecoveryPolicy
    initial_entry_gross: Decimal
    pause_new_admissions: bool
    admission_pause_reason: str
    reconcile_timeout_seconds: float

    @classmethod
    def from_environment(cls, env=None) -> "Alpha2Config":
        env=os.environ if env is None else env
        PaperSafetySettings.from_environment(env).assert_paper_mode()
        if env.get("SPECTRA_PAPER_CONNECTORS")!="kraken_paper_trade":
            raise RuntimeError("Alpha 2.0 requires SPECTRA_PAPER_CONNECTORS=kraken_paper_trade")
        def integer(name,default):
            try: value=int(env.get(name,str(default)))
            except (TypeError,ValueError) as exc: raise ValueError(f"{name} must be an integer") from exc
            return value
        def decimal(name,default):
            try: value=Decimal(str(env.get(name,str(default))))
            except Exception as exc: raise ValueError(f"{name} must be a decimal") from exc
            if not value.is_finite(): raise ValueError(f"{name} must be finite")
            return value
        # Configured operating target, separate from the hard concurrent ceiling.
        # SPECTRA_MAX_POSITIONS: default INITIAL_TARGET_POSITIONS (50), range 1..MAX_OPEN_POSITIONS (74).
        target=integer("SPECTRA_MAX_POSITIONS",INITIAL_TARGET_POSITIONS)
        if not 1<=target<=MAX_OPEN_POSITIONS:
            raise ValueError(f"SPECTRA_MAX_POSITIONS must be between 1 and {MAX_OPEN_POSITIONS}")
        # SPECTRA_MAX_NEW_POSITIONS_PER_CYCLE: default MAX_NEW_POSITIONS_PER_CYCLE (10), range 1..10.
        # An environment value can lower it but can never silently raise it above 10.
        max_new=integer("SPECTRA_MAX_NEW_POSITIONS_PER_CYCLE",MAX_NEW_POSITIONS_PER_CYCLE)
        if not 1<=max_new<=MAX_NEW_POSITIONS_PER_CYCLE:
            raise ValueError(f"SPECTRA_MAX_NEW_POSITIONS_PER_CYCLE must be between 1 and {MAX_NEW_POSITIONS_PER_CYCLE}")
        interval=float(env.get("SPECTRA_SCAN_INTERVAL_SECONDS","10"))
        timeout=float(env.get("SPECTRA_ORDER_TIMEOUT_SECONDS","60"))
        if interval<=0 or timeout<=0: raise ValueError("scan and order timeout values must be positive")
        # Fail closed: an unreadable/absent value keeps new admissions paused.
        # Only the explicit string "false" resumes ordinary admissions.
        raw_pause=env.get("SPECTRA_PAUSE_NEW_ADMISSIONS")
        pause_new_admissions=True if raw_pause is None else raw_pause.strip().lower() != "false"
        pause_reason=str(env.get("SPECTRA_PAUSE_NEW_ADMISSIONS_REASON","")).strip()[:200]
        if not pause_reason:
            pause_reason=("new-admission containment active (SPECTRA_PAUSE_NEW_ADMISSIONS)"
                          if pause_new_admissions else "new admissions enabled")
        reconcile_timeout=float(env.get("SPECTRA_RECONCILE_TIMEOUT_SECONDS","5"))
        if not 1<=reconcile_timeout<=30:
            raise ValueError("SPECTRA_RECONCILE_TIMEOUT_SECONDS must be between 1 and 30")
        raw_min_volume=env.get("SPECTRA_MIN_QUOTE_VOLUME_24H","100000").strip()
        min_volume=decimal("SPECTRA_MIN_QUOTE_VOLUME_24H",raw_min_volume) if raw_min_volume else None
        quote_assets=frozenset(
            item.strip().upper()
            for item in env.get("SPECTRA_ENTRY_QUOTE_ASSETS","USD").split(",")
            if item.strip()
        )
        if min_volume is not None and min_volume <= 0:
            raise ValueError("SPECTRA_MIN_QUOTE_VOLUME_24H must be positive when configured")
        max_spread=decimal("SPECTRA_MAX_SPREAD_FRACTION","0.01")
        max_slippage=decimal("SPECTRA_MAX_SLIPPAGE_FRACTION","0.005")
        if not Decimal("0")<=max_spread<=Decimal("0.02") or not Decimal("0")<=max_slippage<=Decimal("0.02"):
            raise ValueError("market volume, spread, or slippage configuration is outside safe bounds")
        username=env.get("SPECTRA_HB_API_USERNAME","")
        password=env.get("SPECTRA_HB_API_PASSWORD","")
        if not username or not password:
            raise RuntimeError("internal Hummingbot API service credentials are required")
        return cls(
            database_path=Path(env.get("SPECTRA_DB_PATH","/data/spectra_alpha2.sqlite3")),
            hummingbot_api_url=env.get("SPECTRA_HB_API_URL","http://hummingbot-api:8000"),
            hummingbot_api_username=username,
            hummingbot_api_password=password,
            scan_interval_seconds=interval,
            target_positions=target,
            max_new_positions_per_cycle=max_new,
            min_quote_volume_24h=min_volume,
            entry_quote_assets=quote_assets,
            max_spread_fraction=max_spread,
            max_slippage_fraction=max_slippage,
            order_timeout_seconds=timeout,
            recovery_policy=RecoveryPolicy.from_environment(env),
            initial_entry_gross=RecoveryPolicy.from_environment(env).initial_entry_gross,
            pause_new_admissions=pause_new_admissions,
            admission_pause_reason=pause_reason,
            reconcile_timeout_seconds=reconcile_timeout,
        )
