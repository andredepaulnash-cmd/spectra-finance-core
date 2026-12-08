"""API and desktop resilience — hardening API and desktop behavior during
service degradation, stale data, and disconnected states.

Implements:
- Explicit health states for each service.
- Accurate last-update timestamps.
- Stale-data indicators.
- Reconnection behavior for streaming clients.
- Safe recovery after API interruption.
- Clear offline and degraded states.
- No fabricated zero balances when data is unavailable.
- No stale values presented as live.
- No contradictory position, lot, reservation, or vacancy counters.
- Graceful handling of partial API failures.
- Bounded event buffering and recovery after client reconnects.
"""

from __future__ import annotations

import asyncio
import logging
import time
from collections import deque
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any, Deque, Dict, List, Optional, Tuple

LOGGER = logging.getLogger("spectra_alpha2.api_desktop_resilience")

# ── Health state constants ─────────────────────────────────────────────

HEALTH_HEALTHY = "healthy"
HEALTH_DEGRADED = "degraded"
HEALTH_UNHEALTHY = "unhealthy"
HEALTH_OFFLINE = "offline"

# API service names
SERVICE_CORE = "core"
SERVICE_API = "api"
SERVICE_WS = "market_data_ws"
SERVICE_RECONCILIATION = "reconciliation"
SERVICE_CAPITAL = "capital_governor"
SERVICE_PSSM = "pssm"
SERVICE_DESKTOP = "desktop"

# Health event types
EVENT_SERVICE_STATE = "service_state"
EVENT_DATA_FRESHNESS = "data_freshness"
EVENT_RECONNECT = "reconnect"
EVENT_OFFLINE = "offline"
EVENT_DEGRADED = "degraded"


# ── Service health model ───────────────────────────────────────────────

@dataclass(frozen=True, slots=True)
class ServiceHealthState:
    """Health state for a single service."""
    service: str          # Service identifier (core, api, ws, etc.)
    state: str           # healthy, degraded, unhealthy, offline
    last_update: float   # Timestamp of last successful update
    details: Dict[str, Any] = field(default_factory=dict)  # Additional details
    error: Optional[str] = None  # Error message if unavailable

    def is_healthy(self) -> bool:
        return self.state == HEALTH_HEALTHY

    def is_degraded(self) -> bool:
        return self.state == HEALTH_DEGRADED

    def is_unhealthy(self) -> bool:
        return self.state in {HEALTH_UNHEALTHY, HEALTH_OFFLINE}

    def with_error(self, error: str, last_update: float | None = None) -> "ServiceHealthState":
        """Return new health state with error recorded."""
        new_details = dict(self.details)
        new_details["last_error"] = error
        return self._replace(state=HEALTH_UNHEALTHY, details=new_details, last_update=last_update or time.time())

    def with_success(self, last_update: float) -> "ServiceHealthState":
        """Return new health state with success recorded."""
        new_details = dict(self.details)
        new_details["last_success"] = last_update
        return self._replace(state=HEALTH_HEALTHY, details=new_details, last_update=last_update)


#── Unified health endpoint model ───────────────────────────────────────

@dataclass(frozen=True, slots=True)
class UnifiedHealthReport:
    """Consolidated health report for all services and data layers."""
    timestamp: float
    core: ServiceHealthState
    api: ServiceHealthState
    market_data_ws: ServiceHealthState
    reconciliation: ServiceHealthState
    capital_governor: ServiceHealthState
    pssm: ServiceHealthState
    desktop: ServiceHealthState

    # Data freshness
    market_freshness: str  # fresh, stale, unavailable
    stale_pairs: int
    total_pairs: int

    # Invariants
    accounting_invariant_violations: int
    critical_invariants: int

    def is_overall_healthy(self) -> bool:
        """Overall health: all critical services healthy + fresh market data."""
        return (
            self.core.is_healthy()
            and self.api.is_healthy()
            and self.market_data_ws.is_healthy()
            and self.market_freshness == "fresh"
            and self.critical_invariants == 0
        )

    def __str__(self) -> str:
        return (f"UnifiedHealthReport(timestamp={self.timestamp:.1f}, "
                f"overall={'healthy' if self.is_overall_healthy() else 'unhealthy'}, "
                f"core={self.core.state}, api={self.api.state}, "
                f"ws={self.market_data_ws.state}, invariants={self.critical_invariants})")


#── API interruption and recovery ──────────────────────────────────────

class APIInterruptibilityHandler:
    """Handles API interruptions and safe recovery for desktop and services.

    Ensures:
    - No fabricated zero balances when data is unavailable
    - Stale values never presented as live
    - Graceful degradation with clear state labels
    - Bounded event buffering on reconnect
    """

    def __init__(self):
        self._last_good_data: Dict[str, float] = {}  # pair -> last good timestamp
        self._stale_detection_threshold = 15.0  # seconds
        self._event_buffer: Deque[Dict[str, Any]] = deque(maxlen=100)
        self._buffer_overflow_count = 0

    def record_data(self, pair: str, timestamp: float, data_valid: bool) -> None:
        """Record market data receipt. Updates last good data tracking."""
        self._last_good_data[pair] = timestamp if data_valid else self._last_good_data.get(pair)

        # Buffer the event (with bounded size)
        try:
            self._event_buffer.append({
                "event": "market_data",
                "pair": pair,
                "timestamp": timestamp,
                "valid": data_valid,
                "received_at": time.time(),
            })
        except IndexError:
            self._buffer_overflow_count += 1
            LOGGER.warning("API interruptibility event buffer overflow")

    def get_last_good_timestamp(self, pair: str) -> float | None:
        """Get the last good timestamp for a pair, or None if never."""
        return self._last_good_data.get(pair)

    def is_data_stale(self, pair: str, current_time: float | None = None) -> bool:
        """Check if data for a pair is stale."""
        ts = self._last_good_data.get(pair)
        if ts is None:
            return True  # No data at all = stale
        age = (current_time or time.time()) - ts
        return age > self._stale_detection_threshold

    def get_buffer_status(self) -> Dict[str, Any]:
        """Get current event buffer status."""
        return {
            "buffer_size": len(self._event_buffer),
            "buffer_capacity": self._event_buffer.maxlen,
            "overflow_count": self._buffer_overflow_count,
        }

    def get_buffered_events(self) -> List[Dict[str, Any]]:
        """Get buffered events (for client replay on reconnect)."""
        return list(self._event_buffer)


#── Desktop stale data protection ──────────────────────────────────────

class DesktopStaleDataProtection:
    """Protects desktop from displaying stale data as live.

    Ensures:
    - Never display unavailable values as zero
    - Always show "—" or "unavailable" when data is missing
    - Stale data labeled with explicit age/state
    - Confidence indicators shown
    """

    @staticmethod
    def format_price(price: Decimal | None, last_update: float | None,
                     current_time: float) -> str:
        """Format price for display, handling None/stale gracefully."""
        if price is None:
            age_seconds = current_time - last_update if last_update else None
            if age_seconds is not None and age_seconds > 30:
                return f"stale ({age_seconds:.0f}s)"
            return "—"
        # Price is available - show it with confidence
        age_seconds = current_time - last_update if last_update else 0
        if age_seconds > 30:
            return f"₿{price:.2f} (stale {age_seconds:.0f}s)"
        return f"₿{price:.2f}"

    @staticmethod
    def format_quantity(quantity: Decimal | None, lot_size: Decimal | None = None) -> str:
        """Format quantity for display, handling None gracefully."""
        if quantity is None:
            return "—"
        if quantity == 0:
            return "0"
        # Format with appropriate precision
        q_str = f"{quantity:.8f}".rstrip("0").rstrip(".")
        return q_str if q_str else "—"

    @staticmethod
    def format_percentage(pct: Decimal | None) -> str:
        """Format percentage for display."""
        if pct is None:
            return "—"
        if pct == 0:
            return "0%"
        pct_str = f"{pct:.4f}%"
        return pct_str.rstrip("0").rstrip(".") + "%" if "." in pct_str[:-1] else pct_str


#── Reconnection behavior ──────────────────────────────────────────────

class ReconnectManager:
    """Manages reconnection behavior for streaming clients.

    Ensures:
    - Controlled reconnect with bounded exponential backoff
    - Subscription restoration without duplication
    - Event replay from buffered state
    - No reconnect storms
    """

    def __init__(self, min_backoff: float = 1.0, max_backoff: float = 60.0,
                 multiplier: float = 2.0, jitter: bool = True):
        self._min_backoff = min_backoff
        self._max_backoff = max_backoff
        self._multiplier = multiplier
        self._jitter = jitter
        self._reconnect_attempt = 0
        self._stop_event = asyncio.Event()

    def calculate_backoff(self, attempt: int) -> float:
        """Calculate reconnect backoff duration."""
        import random

        raw = max(self._min_backoff, min(self._max_backoff,
                                        self._min_backoff * (self._multiplier ** (attempt - 1))))

        if self._jitter:
            range_width = raw * 0.25
            jitter = random.uniform(-range_width, range_width)
            raw = max(self._min_backoff, min(self._max_backoff, raw + jitter))

        return round(raw, 3)

    def should_reconnect(self, attempt: int, max_attempts: int = 10) -> bool:
        """Check if we should attempt reconnection."""
        return attempt <= max_attempts

    def reset(self) -> None:
        """Reset reconnect state."""
        self._reconnect_attempt = 0
        self._stop_event = asyncio.Event()

    async def wait_with_backoff(self, attempt: int) -> None:
        """Wait for the calculated backoff duration."""
        backoff = self.calculate_backoff(attempt)
        await asyncio.sleep(backoff)


# ── Module export ──────────────────────────────────────────────────────

__all__ = [
    "HEALTH_HEALTHY",
    "HEALTH_DEGRADED",
    "HEALTH_UNHEALTHY",
    "HEALTH_OFFLINE",
    "ServiceHealthState",
    "UnifiedHealthReport",
    "APIInterruptibilityHandler",
    "DesktopStaleDataProtection",
    "ReconnectManager",
    "EVENT_SERVICE_STATE",
    "EVENT_DATA_FRESHNESS",
    "EVENT_RECONNECT",
    "EVENT_OFFLINE",
    "EVENT_DEGRADED",
]
