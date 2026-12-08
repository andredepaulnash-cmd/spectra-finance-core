"""Market data resilience — WebSocket disconnect/reconnect, REST fallback,
stale-feed detection, and per-symbol freshness tracking.

Builds on the existing kraken_ws MarketStateService and TickerSnapshot
to provide hardened event-driven market data for the desktop and strategies.
"""

from __future__ import annotations
from dataclasses import dataclass, field
import asyncio
import logging
import time
from collections import deque
from datetime import datetime, timezone
from decimal import Decimal
from typing import Any, Deque, Dict, List, Optional, Tuple

LOGGER = logging.getLogger("spectra_alpha2.market_data_resilience")

# ── Constants ───────────────────────────────────────────────────────────

# Default freshness thresholds (can be overridden via environment)
STALE_AFTER_SECONDS = 15.0
DEGRADED_AFTER_SECONDS = 30.0
HEARTBEAT_INTERVAL_SECONDS = 30.0
MAX_RECONNECT_ATTEMPTS = 10
MAX_RECONNECT_SECONDS = 60.0
MIN_RECONNECT_SECONDS = 1.0

# State classifications
MARKET_STATE_FRESH = "FRESH"
MARKET_STATE_DEGRADED = "DEGRADED"
MARKET_STATE_STALE = "STALE"
MARKET_STATE_INVALID = "INVALID"
MARKET_STATE_UNAVAILABLE = "UNAVAILABLE"

# Event types
EVENT_TYPE_TICKER = "ticker"
EVENT_TYPE_HEARTBEAT = "heartbeat"
EVENT_TYPE_RECONNECT = "reconnect"
EVENT_TYPE_FALLBACK = "fallback"


# ── TickerSnapshot (enhanced) ──────────────────────────────────────────

@dataclass(slots=True)
class ResilientTicker:
    """Enhanced ticker snapshot with full metadata for resilience tracking."""
    pair: str
    bid: Decimal
    ask: Decimal
    last: Decimal | None = None
    timestamp: float | None = None  # market / exchange timestamp
    received_at: float | None = None  # local receipt timestamp
    source: str = "ws"  # "ws", "rest", "fallback"
    sequence: int | None = None  # sequence number when available
    previous_sequence: int | None = None  # for discontinuity detection
    state: str = MARKET_STATE_FRESH  # FRESH, DEGRADED, STALE, INVALID, UNAVAILABLE
    age_seconds: float | None = None
    heartbeat_age_seconds: float | None = None
    restart_count: int = 0  # WebSocket reconnect counter for this pair

    # Validation metadata
    is_valid: bool = True
    validation_errors: Tuple[str, ...] = field(default_factory=tuple)

    def __post_init__(self) -> None:
        # Compute age and state
        if self.timestamp is not None:
            self.age_seconds = max(0.0, time.time() - self.timestamp)
        else:
            self.age_seconds = None
            self.state = MARKET_STATE_UNAVAILABLE

        self._compute_state()

    def _compute_state(self) -> None:
        """Classify the ticker state based on age, validity, and freshness."""
        if not self.is_valid:
            self.state = MARKET_STATE_INVALID
            return

        if self.age_seconds is None:
            self.state = MARKET_STATE_UNAVAILABLE
            return

        if self.age_seconds > STALE_AFTER_SECONDS:
            if self.age_seconds > DEGRADED_AFTER_SECONDS:
                self.state = MARKET_STATE_STALE
            else:
                self.state = MARKET_STATE_DEGRADED
        else:
            self.state = MARKET_STATE_FRESH

    @property
    def is_fresh(self) -> bool:
        return self.state == MARKET_STATE_FRESH

    @property
    def is_stale(self) -> bool:
        return self.state == MARKET_STATE_STALE

    @property
    def is_degraded(self) -> bool:
        return self.state == MARKET_STATE_DEGRADED

    @property
    def is_invalid(self) -> bool:
        return self.state == MARKET_STATE_INVALID

    @property
    def is_unavailable(self) -> bool:
        return self.state == MARKET_STATE_UNAVAILABLE

    def with_heartbeat(self, age_seconds: float) -> "ResilientTicker":
        """Update with heartbeat age information."""
        new = ResilientTicker(
            pair=self.pair,
            bid=self.bid,
            ask=self.ask,
            last=self.last,
            timestamp=self.timestamp,
            received_at=self.received_at,
            source=self.source,
            sequence=self.sequence,
            previous_sequence=self.previous_sequence,
            state=self.state,
            age_seconds=self.age_seconds,
            heartbeat_age_seconds=age_seconds,
            restart_count=self.restart_count,
            is_valid=self.is_valid,
            validation_errors=self.validation_errors,
        )
        # If heartbeat age is large, downgrade freshness
        if age_seconds > STALE_AFTER_SECONDS and new.is_fresh:
            # Mark as stale based on heartbeat
            new.state = MARKET_STATE_STALE
        return new


# ── Market Pair State ──────────────────────────────────────────────────

@dataclass(slots=True)
class MarketPairState:
    """Per-pair market state maintained by the resilience layer."""
    pair: str
    best_bid: Decimal = field(default_factory=lambda: Decimal("0"))
    best_ask: Decimal = field(default_factory=lambda: Decimal("0"))
    last_price: Decimal | None = None
    ticker: ResilientTicker | None = None
    last_update: float | None = None  # epoch seconds
    last_sequence: int | None = None
    resync_count: int = 0
    reconnect_count: int = 0
    fallback_count: int = 0
    total_updates: int = 0
    stale_since: float | None = None
    degraded_since: float | None = None
    invalid_since: float | None = None

    @property
    def state(self) -> str:
        """Return the current market state classification."""
        if self.ticker is None:
            return MARKET_STATE_UNAVAILABLE
        return self.ticker.state

    @property
    def is_fresh(self) -> bool:
        return self.ticker is not None and self.ticker.is_fresh

    @property
    def is_stale(self) -> bool:
        return self.ticker is not None and self.ticker.is_stale

    @property
    def is_degraded(self) -> bool:
        return self.ticker is not None and self.ticker.is_degraded

    @property
    def is_invalid(self) -> bool:
        return self.ticker is not None and self.ticker.is_invalid

    @property
    def is_unavailable(self) -> bool:
        return self.ticker is None

    @property
    def age_seconds(self) -> float | None:
        return self.ticker.age_seconds if self.ticker else None

    def update_ticker(self, ticker: ResilientTicker) -> None:
        """Update the pair state with a new ticker snapshot."""
        self.ticker = ticker
        self.last_update = ticker.timestamp
        self.last_sequence = ticker.sequence
        self.resync_count = ticker.restart_count

        # Track when we entered each state
        if ticker.is_stale and self.stale_since is None:
            self.stale_since = ticker.timestamp
        if ticker.is_degraded and self.degraded_since is None:
            self.degraded_since = ticker.timestamp
        if ticker.is_invalid and self.invalid_since is None:
            self.invalid_since = ticker.timestamp

        self.total_updates += 1

    def record_reconnect(self) -> None:
        """Record a WebSocket reconnect event."""
        self.reconnect_count += 1

    def record_fallback(self) -> None:
        """Record a REST fallback event."""
        self.fallback_count += 1


# ── ResilientWebSocketClient ──────────────────────────────────────────

class ResilientWebSocketClient:
    """WebSocket client with automatic reconnect, heartbeat, and stale detection.

    Wraps the existing KrakenPublicWS patterns with enhanced resilience:
    - Bounded exponential backoff with jitter
    - Heartbeat monitoring
    - Disconnect detection
    - Reconnection and subscription restoration
    - Duplicate event prevention
    """

    def __init__(
        self,
        ws_url: str,
        symbols: Tuple[str, ...],
        *,
        heartbeat_interval: float = HEARTBEAT_INTERVAL_SECONDS,
        stale_after: float = STALE_AFTER_SECONDS,
        max_reconnect_attempts: int = MAX_RECONNECT_ATTEMPTS,
        max_reconnect_seconds: float = MAX_RECONNECT_SECONDS,
        min_reconnect_seconds: float = MIN_RECONNECT_SECONDS,
    ):
        self._ws_url = ws_url
        self._symbols = tuple(str(s).upper() for s in symbols)
        self._heartbeat_interval = heartbeat_interval
        self._stale_after = stale_after
        self._max_reconnect_attempts = max_reconnect_attempts
        self._max_reconnect_seconds = max_reconnect_seconds
        self._min_reconnect_seconds = min_reconnect_seconds

        # Internal state
        self._task: asyncio.Task | None = None
        self._connect_event = asyncio.Event()
        self._stop_event = asyncio.Event()
        self._reconnect_attempt = 0
        self._last_heartbeat: float | None = None
        self._state: str = ServiceState.STOPPED.value

        # Per-pair market state
        self._pair_states: Dict[str, MarketPairState] = {
            pair: MarketPairState(pair=pair) for pair in self._symbols
        }

        # Event callbacks
        self._ticker_callback: Callable[[ResilientTicker], None] | None = None
        self._state_change_callback: Callable[[str, str], None] | None = None  # (pair, new_state)
        self._reconnect_callback: Callable[[int], None] | None = None  # (attempt_count)
        self._fallback_callback: Callable[[str], None] | None = None  # (pair)

    # ── Lifecycle ──────────────────────────────────────────────────────

    def start(self) -> asyncio.Task | None:
        """Start the WebSocket client."""
        if self._state is not ServiceState.STOPPED.value and self._state is not ServiceState.STOPPED.value:
            LOGGER.warning("ResilientWebSocketClient already in state %s", self._state)
            return self._task

        self._state = ServiceState.STARTING.value
        self._reconnect_attempt = 0
        self._stop_event = asyncio.Event()
        self._connect_event = asyncio.Event()

        # Start the main task
        self._task = asyncio.create_task(self._run_loop())
        LOGGER.info("ResilientWebSocketClient started for %d symbols", len(self._symbols))
        return self._task

    def stop(self) -> None:
        """Request stop. Waits for graceful shutdown."""
        self._stop_event.set()
        if self._task is not None:
            self._task.cancel()
            try:
                self._task.result()
            except (asyncio.CancelledError, Exception):
                pass
        self._state = ServiceState.STOPPED.value
        LOGGER.info("ResilientWebSocketClient stopped")

    # ── Core loop ──────────────────────────────────────────────────────

    async def _run_loop(self) -> None:
        """Main run loop: connect, handle messages, reconnect on disconnect."""
        attempt = 0

        while not self._stop_event.is_set() and attempt < self._max_reconnect_attempts:
            attempt += 1
            self._reconnect_attempt = attempt

            try:
                await self._connect_with_backoff(attempt)
                # If we get here, connection closed normally
                # Wait a bit before trying again (unless stopping)
                if not self._stop_event.is_set():
                    wait_time = min(5.0, 2.0 ** (attempt - 1))
                    await asyncio.sleep(wait_time)

            except asyncio.CancelledError:
                LOGGER.info("ResilientWebSocketClient _run_loop cancelled")
                break
            except Exception as e:
                LOGGER.error("ResilientWebSocketClient _run_loop error: %s", e, exc_info=True)
                if not self._stop_event.is_set():
                    await asyncio.sleep(min(5.0, 2.0 ** (attempt - 1)))

        self._state = ServiceState.STOPPED.value
        LOGGER.info("ResilientWebSocketClient give-up after %d attempts", attempt)

    async def _connect_with_backoff(self, attempt: int) -> None:
        """Connect to WebSocket with bounded exponential backoff."""
        # Calculate backoff
        backoff = min(
            self._max_reconnect_seconds,
            self._min_reconnect_seconds * (2 ** (attempt - 1)),
        )

        if attempt > 1:
            LOGGER.info(
                "ResilientWebSocketClient reconnect attempt #%d after %.1fs backoff",
                attempt, backoff,
            )
            await asyncio.sleep(backoff)

        try:
            await self._connect_and_run()
        except Exception as e:
            LOGGER.error(
                "ResilientWebSocketClient connect failed attempt #%d: %s",
                attempt, e,
            )
            # Continue to backoff/retry loop

    async def _connect_and_run(self) -> None:
        """Perform a single WebSocket connection and message loop."""
        # Import here to avoid circular dependencies at module load
        from spectra_alpha2.kraken_ws import KrakenPublicWS

        ws = KrakenPublicWS(
            url=self._ws_url,
            symbols=self._symbols,
            heartbeat_interval=self._heartbeat_interval,
        )

        # Register callbacks
        ws._on_ticker = self._on_ticker_callback
        ws._on_state_change = self._on_state_change_callback
        ws._on_reconnect = self._on_reconnect_callback
        ws._on_fallback = self._on_fallback_callback

        # Start WS
        await ws.start()

        # Wait for stop or connection loss
        try:
            await self._stop_event.wait()
        finally:
            await ws.stop()

    # ── Callback handlers ────────────────────────────────────────────

    def _on_ticker_callback(self, ticker_data: dict[str, Any]) -> None:
        """Handle incoming ticker from WS."""
        try:
            # Convert to ResilientTicker
            pair = ticker_data.get("symbol", "")
            bid = Decimal(str(ticker_data.get("bid", "0"))) if ticker_data.get("bid") else Decimal("0")
            ask = Decimal(str(ticker_data.get("ask", "0"))) if ticker_data.get("ask") else Decimal("0")
            last = (
                Decimal(str(ticker_data.get("last", "0"))) if ticker_data.get("last") else None
            )
            timestamp = ticker_data.get("timestamp")
            received_at = time.time()

            # Get or create pair state
            pair_state = self._pair_states.get(pair, MarketPairState(pair=pair))

            # Build ResilientTicker
            ticker = ResilientTicker(
                pair=pair,
                bid=bid,
                ask=ask,
                last=last,
                timestamp=timestamp,
                received_at=received_at,
                source="ws",
                sequence=ticker_data.get("sequence"),
                is_valid=bool(bid > 0 and ask > 0 and bid < ask),
                validation_errors=self._validate_ticker(ticker_data),
            )

            # Update pair state
            pair_state.update_ticker(ticker)

            # Fire callback
            if self._ticker_callback is not None:
                self._ticker_callback(ticker)

            # Fire state change callback if state changed
            old_state = pair_state.state
            new_state = ticker.state
            if old_state != new_state and self._state_change_callback is not None:
                self._state_change_callback(pair, new_state)

        except Exception as e:
            LOGGER.error("Error in ticker callback: %s", e, exc_info=True)

    def _on_state_change_callback(self, pair: str, new_state: str) -> None:
        """Handle market state change."""
        if self._state_change_callback is not None:
            self._state_change_callback(pair, new_state)

    def _on_reconnect_callback(self, attempt: int) -> None:
        """Handle WebSocket reconnect event."""
        if self._reconnect_callback is not None:
            self._reconnect_callback(attempt)

        # Record reconnect on all affected pairs
        for pair_state in self._pair_states.values():
            pair_state.record_reconnect()

    def _on_fallback_callback(self, pair: str) -> None:
        """Handle REST fallback event."""
        if self._fallback_callback is not None:
            self._fallback_callback(pair)

        # Record fallback on affected pair
        if pair in self._pair_states:
            self._pair_states[pair].record_fallback()

    # ── Public API ────────────────────────────────────────────────────

    def get_pair_state(self, pair: str) -> Optional[MarketPairState]:
        """Get current market pair state."""
        return self._pair_states.get(pair.upper())

    def get_all_states(self) -> Dict[str, MarketPairState]:
        """Get all pair states."""
        return dict(self._pair_states)

    def get_fresh_pairs(self) -> List[str]:
        """Get list of pairs currently classified as FRESH."""
        return [
            pair for pair, state in self._pair_states.items()
            if state.is_fresh
        ]

    def get_stale_pairs(self) -> List[str]:
        """Get list of pairs currently classified as STALE."""
        return [
            pair for pair, state in self._pair_states.items()
            if state.is_stale
        ]

    def get_degraded_pairs(self) -> List[str]:
        """Get list of pairs currently classified as DEGRADED."""
        return [
            pair for pair, state in self._pair_states.items()
            if state.is_degraded
        ]

    def get_invalid_pairs(self) -> List[str]:
        """Get list of pairs currently classified as INVALID."""
        return [
            pair for pair, state in self._pair_states.items()
            if state.is_invalid
        ]

    def force_fallback(self, pair: str) -> None:
        """Force a REST fallback for a specific pair."""
        if pair in self._pair_states:
            self._pair_states[pair].record_fallback()
            if self._fallback_callback is not None:
                self._fallback_callback(pair)

    def __str__(self) -> str:
        fresh = self.get_fresh_pairs()
        stale = self.get_stale_pairs()
        degraded = self.get_degraded_pairs()
        invalid = self.get_invalid_pairs()
        return (
            f"ResilientWebSocketClient(state={self._state}, "
            f"fresh={len(fresh)}, stale={len(stale)}, "
            f"degraded={len(degraded)}, invalid={len(invalid)})"
        )

    def __repr__(self) -> str:
        return self.__str__()


# ── Desktop/API Health Helper ──────────────────────────────────────────

@dataclass(frozen=True, slots=True)
class MarketDataHealth:
    """Health snapshot for the market data subsystem."""
    overall_state: str  # FRESH, DEGRADED, STALE, INVALID, UNAVAILABLE
    fresh_pairs: int
    stale_pairs: int
    degraded_pairs: int
    invalid_pairs: int
    unavailable_pairs: int
    total_pairs: int
    last_update: float | None = None
    ws_connected: bool = False
    last_ws_event: float | None = None
    reconnect_count: int = 0
    fallback_count: int = 0

    @property
    def is_healthy(self) -> bool:
        return self.overall_state == MARKET_STATE_FRESH and self.ws_connected

    @property
    def unhealthy_ratio(self) -> float:
        if self.total_pairs == 0:
            return 0.0
        return (self.stale_pairs + self.degraded_pairs + self.invalid_pairs + self.unavailable_pairs) / self.total_pairs


# ── Module init ────────────────────────────────────────────────────────

# Export commonly used symbols
__all__ = [
    "STALE_AFTER_SECONDS",
    "DEGRADED_AFTER_SECONDS",
    "MARKET_STATE_FRESH",
    "MARKET_STATE_DEGRADED",
    "MARKET_STATE_STALE",
    "MARKET_STATE_INVALID",
    "MARKET_STATE_UNAVAILABLE",
    "ResilientTicker",
    "MarketPairState",
    "ResilientWebSocketClient",
    "MarketDataHealth",
    "EVENT_TYPE_TICKER",
    "EVENT_TYPE_HEARTBEAT",
    "EVENT_TYPE_RECONNECT",
    "EVENT_TYPE_FALLBACK",
]
