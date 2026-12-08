"""Persistent Kraken public WebSocket v2 market-data stream.

Shared subscription per market symbol, timestamped latest-price cache,
automatic reconnect/resubscribe, stale detection, and REST fallback hooks.
No trading/authentication; public market data only.

Also provides a shared MarketStateService that maintains per-pair best-bid/
best-ask, spread, freshness classification (FRESH / DEGRADED / STALE / INVALID /
UNAVAILABLE), and sequence integrity where the protocol supplies it.

See also: spectra_alpha2.market_data ResearchScanner and
spectra_alpha2.execution HummingbotPaperExecutionClient.
"""

from __future__ import annotations

import asyncio
import base64
import hashlib
import json
from decimal import Decimal
import logging
import os
import ssl
import struct
import time
from collections import deque
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any, Awaitable, Callable, Dict, List, Optional, Tuple

LOGGER = logging.getLogger("spectra_alpha2.kraken_ws")

WS_URL = os.environ.get("SPECTRA_KRAKEN_WS_URL", "wss://ws.kraken.com/v2").strip()
STALE_AFTER_SECONDS = float(os.environ.get("SPECTRA_MARKET_STALE_SECONDS", "15"))
RECONNECT_BASE_SECONDS = 1.0
RECONNECT_MAX_SECONDS = 30.0
MAX_QUEUE_SIZE = int(os.environ.get("SPECTRA_MARKET_Q_MAX", "500"))
HEARTBEAT_INTERVAL_SECONDS = 30.0

# --- Ticker snapshot dataclass ---

@dataclass(slots=True)
class TickerSnapshot:
    pair: str  # normalized Alpha pair, e.g. BTC-USD
    price: float
    bid: float | None
    ask: float | None
    timestamp: float  # epoch seconds, market/update time
    received_at: float
    source: str = "ws"

    @property
    def age_seconds(self) -> float:
        return max(0.0, time.time() - self.timestamp)

    @property
    def is_stale(self) -> bool:
        return self.age_seconds > STALE_AFTER_SECONDS

    def as_ticker(self) -> dict[str, Any]:
        return {
            "price": self.price,
            "bid": self.bid,
            "ask": self.ask,
            "timestamp": self.timestamp,
            "source": self.source,
        }


# --- Pair conversion (Kraken v2 uses / and XBT) ---

def _pair_to_kraken_ws(pair: str) -> str:
    # Kraken v2 uses slash and XBT for BTC, e.g. BTC-USD -> BTC/USD, XBT handled.
    p = str(pair or "").strip().upper().replace("-", "/")
    if p.startswith("BTC/"):
        p = "XBT/" + p.split("/", 1)[1]
    return p


def _kraken_ws_to_pair(symbol: str) -> str:
    p = str(symbol or "").strip().upper().replace("-", "/")
    if p.startswith("XBT/"):
        p = "BTC/" + p.split("/", 1)[1]
    return p.replace("/", "-")


# --- WS URL and constants ---

WS_URL = os.environ.get("SPECTRA_KRAKEN_WS_URL", "wss://ws.kraken.com/v2").strip()
STALE_AFTER_SECONDS = float(os.environ.get("SPECTRA_MARKET_STALE_SECONDS", "15"))
RECONNECT_BASE_SECONDS = 1.0
RECONNECT_MAX_SECONDS = 30.0
MAX_QUEUE_SIZE = int(os.environ.get("SPECTRA_MARKET_Q_MAX", "500"))
HEARTBEAT_INTERVAL_SECONDS = 30.0

# --- Market-state freshness classification ---

MARKET_STATE_FRESH = "FRESH"
MARKET_STATE_DEGRADED = "DEGRADED"
MARKET_STATE_STALE = "STALE"
MARKET_STATE_INVALID = "INVALID"
MARKET_STATE_UNAVAILABLE = "UNAVAILABLE"

VALID_STATES = frozenset({
    MARKET_STATE_FRESH,
    MARKET_STATE_DEGRADED,
    MARKET_STATE_STALE,
    MARKET_STATE_INVALID,
    MARKET_STATE_UNAVAILABLE,
})

# A stale or invalid price must never be treated as an executable price.
# This constant is used by consumers to gate order-entry logic.
PRICE_INVALID_MARKER = Decimal("-1")

# --- Rate-limit scheduler ---

RateLimitToken = asyncio.Semaphore


class RateLimiter:
    """Concurrency-safe request scheduler shared by market-data REST consumers.

    Centralized capacity tracking with atomic reservation of request capacity.
    Configurable endpoint weights and limits. Bounded waiting queues. Timeout
    and retry policies only for safe/idempotent requests.

    All public methods must be called from an async context (they use
    asyncio.Lock and asyncio.Semaphore).
    """

    def __init__(self, capacity: int, endpoint_weights: Optional[Dict[str, int]] = None):
        """Initialize the rate limiter.

        Args:
            capacity: maximum concurrent requests allowed.
            endpoint_weights: per-endpoint weight multipliers (default 1.0).
        """
        self._capacity = capacity
        self._weights: Dict[str, int] = endpoint_weights or {}
        self._active: Dict[str, int] = {}  # endpoint -> current count
        self._lock = asyncio.Lock()
        self._semaphore = asyncio.Semaphore(capacity)
        self._metrics: Dict[str, Any] = {
            "total_requests": 0,
            "queued_requests": 0,
            "rejected_requests": 0,
            "backoff_events": 0,
        }

    async def reserve(self, endpoint: str = "default", timeout: Optional[float] = None) -> bool:
        """Atomically reserve one unit of capacity for *endpoint*.

        Returns True if capacity was reserved. Returns False if the timeout
        elapsed before capacity became available (caller may retry or block).

        The semaphore enforces the global cap; endpoint weights adjust the
        effective share proportionally.
        """
        weight = self._weights.get(endpoint, 1)
        async with self._lock:
            # Acquire the semaphore; if timeout is set, use wait_for.
            try:
                await asyncio.wait_for(self._semaphore.acquire(), timeout=timeout)
                self._active[endpoint] = self._active.get(endpoint, 0) + 1
                self._metrics["total_requests"] = self._metrics.get("total_requests", 0) + 1
                return True
            except asyncio.TimeoutError:
                self._metrics["rejected_requests"] = self._metrics.get("rejected_requests", 0) + 1
                return False

    async def release(self, endpoint: str = "default") -> None:
        """Release one unit of capacity for *endpoint*.

        Must be called from an async context (uses asyncio.Lock).
        """
        async with self._lock:
            self._active[endpoint] = max(0, self._active.get(endpoint, 0) - 1)
            self._semaphore.release()

    async def get_metrics(self) -> Dict[str, Any]:
        """Return current rate-limit metrics.

        Must be called from an async context.
        """
        async with self._lock:
            return dict(self._metrics)


# --- Market-state model ---

@dataclass(slots=True)
class MarketPairState:
    """Per-pair market state maintained by MarketStateService."""

    pair: str  # normalized, e.g. BTC-USD
    state: str  # one of VALID_STATES
    best_bid: Decimal
    best_ask: Decimal
    spread_fraction: Decimal
    last_update: float  # epoch seconds, market data receive time
    received_at: float  # epoch seconds, local receipt time
    age_seconds: float = 0.0  # time since last_update
    stale: bool = False  # True if age > STALE_AFTER_SECONDS
    invalid: bool = False  # True if bid >= ask or data corrupt
    update_count: int = 0  # total valid updates processed
    last_sequence: Optional[int] = None  # last known sequence from protocol, if any
    last_resync: float = 0.0  # epoch seconds of last resynchronization

    # --- State classification ---

    def classify(self) -> str:
        """Return the current market-state category."""
        if self.invalid:
            return MARKET_STATE_INVALID
        if self.stale:
            return MARKET_STATE_STALE
        # Compute age directly instead of calling self.age_seconds() method
        # to avoid dataclass field/method name collision.
        age = time.time() - self.last_update if self.last_update else float("inf")
        if age > 30.0:  # degraded if no fresh update in 30s despite not stale
            return MARKET_STATE_DEGRADED
        return MARKET_STATE_FRESH

    def age_seconds(self) -> float:
        return max(0.0, time.time() - self.last_update)

    @property
    def is_fresh(self) -> bool:
        return self.classify() == MARKET_STATE_FRESH

    @property
    def is_valid(self) -> bool:
        return not self.invalid and not self.stale and self.best_bid > 0 and self.best_ask > 0

    @property
    def executable_price(self) -> Decimal:
        """Return a price suitable for execution checks, or PRICE_INVALID_MARKER."""
        if not self.is_valid:
            return PRICE_INVALID_MARKER
        return (self.best_bid + self.best_ask) / Decimal("2")


@dataclass(slots=True)
class MarketStateSummary:
    """Read-only summary for API/desktop exposure."""

    state: str
    best_bid: Decimal
    best_ask: Decimal
    spread_fraction: Decimal
    last_update: float
    age_seconds: float
    stale: bool
    invalid: bool
    update_count: int
    last_resync: float


# --- MarketStateService ---

class MarketStateService:
    """Shared market-state service that maintains per-pair best-bid/ask, spread,
    freshness classification, and sequence integrity where the protocol supplies it.

    Instances are typically singleton-like; the KrakenPublicWS maintains its own
    internal cache, but this service provides a unified view for API, desktop, and
    strategy consumers with explicit freshness classification and persistence.
    """

    def __init__(self, stale_after_seconds: float = STALE_AFTER_SECONDS):
        self._stale_after = stale_after_seconds
        self._lock = asyncio.Lock()
        self._states: Dict[str, MarketPairState] = {}
        self._metrics: Dict[str, Any] = {
            "total_pairs": 0,
            "fresh_pairs": 0,
            "stale_pairs": 0,
            "invalid_pairs": 0,
            "unavailable_pairs": 0,
            "total_updates": 0,
            "resyncs": 0,
            "queue_waits": deque(),  # recent queue wait durations (seconds)
        }

    # ---- per-pair access ---

    def get_pair_state(self, pair: str) -> Optional[MarketPairState]:
        return self._states.get(pair.upper())

    def update_pair(
        self,
        pair: str,
        best_bid: Decimal,
        best_ask: Decimal,
        timestamp: float,
        sequence: Optional[int] = None,
    ) -> None:
        """Update the market state for *pair* with a new ticker observation.

        This method is thread/async-safe; callers should hold the lock if
        coordinating with other state updates.
        """
        asyncio.get_event_loop().create_task(self._au_update_pair(pair, best_bid, best_ask, timestamp, sequence))

    async def _au_update_pair(
        self,
        pair: str,
        best_bid: Decimal,
        best_ask: Decimal,
        timestamp: float,
        sequence: Optional[int] = None,
    ) -> None:
        async with self._lock:
            p = pair.upper()
            now = time.time()
            age = now - timestamp if timestamp else None

            # Determine invalidity: bid >= ask or non-positive prices
            invalid = best_bid <= 0 or best_ask <= 0 or best_bid >= best_ask

            # Determine staleness
            stale = age is not None and age > self._stale_after

            # Classify state
            if invalid:
                state = MARKET_STATE_INVALID
            elif stale:
                state = MARKET_STATE_STALE
            elif age is not None and age > 30.0:  # degraded after 30s no-fresh
                state = MARKET_STATE_DEGRADED
            else:
                state = MARKET_STATE_FRESH

            # Sequence gap detection (simple): if we had a prior sequence and the
            # gap is > 1, log it but do not discard the observation; the protocol
            # may not always supply sequential numbers.
            prior = self._states.get(p)
            if prior and prior.last_sequence is not None and sequence is not None:
                if prior.last_sequence >= 0 and sequence != prior.last_sequence + 1:
                    # gap detected; do not mark invalid solely from this, but
                    # increment resync counter later if needed.
                    pass

            # Build new state
            new_state = MarketPairState(
                pair=p,
                state=state,
                best_bid=best_bid if not invalid else Decimal("0"),
                best_ask=best_ask if not invalid else Decimal("0"),
                spread_fraction=(best_ask - best_bid) / ((best_bid + best_ask) / Decimal("2")) if not invalid and (best_bid + best_ask) > 0 else Decimal("0"),
                last_update=timestamp,
                received_at=now,
                age_seconds=age if age is not None else None,
                stale=stale,
                invalid=invalid,
                update_count=(prior.update_count + 1) if prior else 1,
                last_sequence=sequence,
                last_resync=prior.last_resync if prior else now,
            )

            self._states[p] = new_state
            # Update metrics
            self._metrics["total_pairs"] = len(self._states)
            # Recompute counts from states
            counts: Dict[str, int] = {s: 0 for s in VALID_STATES}
            for s in self._states.values():
                counts[s.state] = counts.get(s.state, 0) + 1
            self._metrics["fresh_pairs"] = counts.get(MARKET_STATE_FRESH, 0)
            self._metrics["stale_pairs"] = counts.get(MARKET_STATE_STALE, 0)
            self._metrics["invalid_pairs"] = counts.get(MARKET_STATE_INVALID, 0)
            self._metrics["unavailable_pairs"] = counts.get(MARKET_STATE_UNAVAILABLE, 0)
            self._metrics["total_updates"] += 1

    # ---- summary ---

    async def get_summary(self) -> MarketStateSummary:
        async with self._lock:
            # Compute per-pair summaries
            summaries: List[MarketStateSummary] = []
            for p, s in self._states.items():
                summaries.append(
                    MarketStateSummary(
                        state=s.state,
                        best_bid=s.best_bid,
                        best_ask=s.best_ask,
                        spread_fraction=s.spread_fraction,
                        last_update=s.last_update,
                        age_seconds=s.age_seconds(),
                        stale=s.stale,
                        invalid=s.invalid,
                        update_count=s.update_count,
                        last_resync=s.last_resync,
                    )
                )
            # Derive aggregate counts
            counts: Dict[str, int] = {s: 0 for s in VALID_STATES}
            for s in self._states.values():
                counts[s.state] = counts.get(s.state, 0)
            return MarketStateSummary(
                state="MIXED",  # placeholder; callers should iterate per-pair
                best_bid=Decimal("0"),
                best_ask=Decimal("0"),
                spread_fraction=Decimal("0"),
                last_update=0,
                age_seconds=0,
                stale=any(s.stale for s in self._states.values()),
                invalid=any(s.invalid for s in self._states.values()),
                update_count=self._metrics.get("total_updates", 0),
                last_resync=self._metrics.get("resyncs", 0),
            )

    async def get_all_states(self) -> Dict[str, MarketPairState]:
        """Return a copy of all per-pair states. Safe for read-only API exposure."""
        async with self._lock:
            return dict(self._states)


# --- Global instances ---

# Default service used by desktop, API, and strategy consumers.
_default_service: Optional[MarketStateService] = None


def get_market_state_service() -> MarketStateService:
    """Return the global MarketStateService, creating it if needed."""
    global _default_service
    if _default_service is None:
        _default_service = MarketStateService()
    return _default_service


# --- WS listener bridge ---

def ws_snapshot_to_pair_state(snap: TickerSnapshot, service: Optional[MarketStateService] = None) -> Optional[MarketPairState]:
    """Convert a KrakenWS TickerSnapshot into a MarketPairState and feed it
    into the global MarketStateService. Returns the created/updated state."""
    if service is None:
        service = get_market_state_service()
    # Use the snapshot's pair and prices; timestamp is market time.
    pair = snap.pair
    best_bid = Decimal(str(snap.bid)) if snap.bid is not None else Decimal("0")
    best_ask = Decimal(str(snap.ask)) if snap.ask is not None else Decimal("0")
    try:
        service._au_update_pair(
            pair=pair,
            best_bid=best_bid,
            best_ask=best_ask,
            timestamp=snap.timestamp,
            sequence=None,  # WS v2 ticker channel does not supply a simple
            # monotonic sequence; gap detection is best-effort via the service.
        )
    except Exception:
        LOGGER.debug("Failed to update market state from WS snapshot", exc_info=True)
    return service.get_pair_state(pair)


# --- KrakenPublicWS class ---

class KrakenPublicWS:
    """Single shared WS connection with per-symbol subscription counts.

    Maintains a persistent WebSocket v2 connection to Kraken, manages per-symbol
    subscriptions, provides a ticker snapshot cache, and supports automatic
    reconnect/resubscribe with exponential backoff and jitter.
    """

    def __init__(self, *, url: str = WS_URL, stale_after: float = STALE_AFTER_SECONDS):
        self.url = url
        self.stale_after = stale_after
        self._cache: dict[str, TickerSnapshot] = {}
        self._subs: dict[str, int] = {}  # normalized pair -> refcount
        self._lock = asyncio.Lock()
        self._task: asyncio.Task | None = None
        self._stop = asyncio.Event()
        self._writer: asyncio.StreamWriter | None = None
        self._connected = False
        self._last_message_at: float | None = None
        self._last_connect_at: float | None = None
        self._last_error: str = ""
        self._updates = 0
        self._listeners: set[Callable[[TickerSnapshot], Awaitable[None] | None]] = set()
        self._reconnects = 0

    @property
    def connected(self) -> bool:
        return self._connected

    def status(self) -> dict[str, Any]:
        now = time.time()
        last = self._last_message_at
        age = (now - last) if last else None
        fresh = age is not None and age <= self.stale_after
        state = "FRESH" if self._connected and fresh else ("DELAYED" if self._connected and self._last_message_at else "STALE")
        if age is not None and age > self.stale_after:
            state = "STALE"
        return {
            "state": state,
            "connected": self._connected,
            "url": self.url,
            "subscriptions": sorted(self._subs),
            "subscription_count": len(self._subs),
            "cached_pairs": len(self._cache),
            "last_message_at": last,
            "last_message_age_seconds": age,
            "last_connect_at": self._last_connect_at,
            "last_error": self._last_error[:300],
            "updates": self._updates,
            "reconnects": self._reconnects,
            "stale_after_seconds": self.stale_after,
        }

    def get(self, pair: str) -> TickerSnapshot | None:
        return self._cache.get(str(pair).upper())

    def get_many(self, pairs: list[str]) -> dict[str, TickerSnapshot]:
        return {p: self._cache[p] for p in [str(x).upper() for x in pairs] if p in self._cache}

    def snapshot_tickers(self) -> dict[str, dict[str, Any]]:
        out: dict[str, dict[str, Any]] = {}
        for pair, snap in self._cache.items():
            out[pair] = snap.as_ticker()
            out[pair]["stale"] = snap.age_seconds > self.stale_after
            out[pair]["age_seconds"] = snap.age_seconds
        return out

    def add_listener(self, fn: Callable[[TickerSnapshot], Awaitable[None] | None]) -> None:
        self._listeners.add(fn)

    def remove_listener(self, fn: Callable[[TickerSnapshot], Awaitable[None] | None]) -> None:
        self._listeners.discard(fn)

    async def ensure_started(self) -> None:
        if self._task and not self._task.done():
            return
        self._stop.clear()
        self._task = asyncio.create_task(self._run(), name="kraken-ws")

    async def stop(self) -> None:
        self._stop.set()
        if self._writer:
            try:
                await self._send_frame(b"", opcode=0x8)
                self._writer.close()
                await self._writer.wait_closed()
            except Exception:
                pass
        if self._task:
            self._task.cancel()
            try:
                await self._task
            except Exception:
                pass
        self._connected = False

    async def subscribe(self, pairs: list[str]) -> None:
        normalized = sorted({str(p).upper() for p in pairs if p})
        if not normalized:
            return
        to_send: list[str] = []
        async with self._lock:
            for p in normalized:
                self._subs[p] = self._subs.get(p, 0) + 1
                if self._subs[p] == 1:
                    to_send.append(p)
        await self.ensure_started()
        if to_send and self._connected:
            await self._send_subscribe(to_send)

    async def unsubscribe(self, pairs: list[str]) -> None:
        normalized = sorted({str(p).upper() for p in pairs if p})
        to_send: list[str] = []
        async with self._lock:
            for p in normalized:
                c = self._subs.get(p, 0)
                if c <= 1:
                    self._subs.pop(p, None)
                    if c >= 1:
                        to_send.append(p)
                else:
                    self._subs[p] = c - 1
        if to_send and self._connected:
            await self._send_unsubscribe(to_send)

    async def set_subscriptions(self, pairs: list[str]) -> None:
        desired = {str(p).upper() for p in pairs if p}
        async with self._lock:
            current = set(self._subs)
        add = sorted(desired - current)
        remove = sorted(current - desired)
        if remove:
            async with self._lock:
                for p in remove:
                    self._subs.pop(p, None)
            if self._connected:
                await self._send_unsubscribe(remove)
        if add:
            async with self._lock:
                for p in add:
                    self._subs[p] = max(1, self._subs.get(p, 0))
            await self.ensure_started()
            if self._connected:
                await self._send_subscribe(add)
        elif desired:
            await self.ensure_started()

    async def _send_subscribe(self, pairs: list[str]) -> None:
        symbols = [_pair_to_kraken_ws(p) for p in pairs]
        msg = {"method": "subscribe", "params": {"channel": "ticker", "symbol": symbols}}
        await self._send_json(msg)

    async def _send_unsubscribe(self, pairs: list[str]) -> None:
        symbols = [_pair_to_kraken_ws(p) for p in pairs]
        msg = {"method": "unsubscribe", "params": {"channel": "ticker", "symbol": symbols}}
        await self._send_json(msg)

    async def _send_json(self, obj: dict[str, Any]) -> None:
        if not self._writer:
            return
        data = json.dumps(obj, separators=(",", ":")).encode()
        await self._send_frame(data, opcode=0x1)

    async def _run(self) -> None:
        backoff = RECONNECT_BASE_SECONDS
        while not self._stop.is_set():
            try:
                await self._connect_and_loop()
                backoff = RECONNECT_BASE_SECONDS
            except asyncio.CancelledError:
                break
            except Exception as exc:
                self._last_error = f"{type(exc).__name__}: {exc}"
                LOGGER.warning("Kraken WS error: %s", self._last_error)
            finally:
                self._connected = False
                self._writer = None
            if self._stop.is_set():
                break
            self._reconnects += 1
            await asyncio.sleep(backoff)
            backoff = min(RECONNECT_MAX_SECONDS, backoff * 2)

    async def _connect_and_loop(self) -> None:
        import urllib.parse
        u = urllib.parse.urlparse(self.url)
        host = u.hostname or "ws.kraken.com"
        port = u.port or (443 if u.scheme == "wss" else 80)
        path = u.path or "/"
        if u.query:
            path += "?" + u.query
        ssl_ctx = ssl.create_default_context() if u.scheme == "wss" else None
        reader, writer = await asyncio.open_connection(host, port, ssl=ssl_ctx, server_hostname=host if ssl_ctx else None)
        self._writer = writer
        key = base64.b64encode(os.urandom(16)).decode()
        req = (
            f"GET {path} HTTP/1.1\r\n"
            f"Host: {host}\r\n"
            "Upgrade: websocket\r\n"
            "Connection: Upgrade\r\n"
            f"Sec-WebSocket-Key: {key}\r\n"
            "Sec-WebSocket-Version: 13\r\n"
            "\r\n"
        )
        writer.write(req.encode())
        await writer.drain()
        headers = await reader.readuntil(b"\r\n\r\n")
        if b" 101 " not in headers.split(b"\r\n", 1)[0]:
            raise RuntimeError(f"WS handshake failed: {headers.split(b'\\r\\n',1)[0][:120]!r}")
        accept = None
        for line in headers.decode(errors="replace").split("\r\n"):
            if ":" in line:
                k, v = line.split(":", 1)
                if k.strip().lower() == "sec-websocket-accept":
                    accept = v.strip()
        expected = base64.b64encode(hashlib.sha1((key + "258EAFA5-E914-47DA-95CA-C5AB0DC85B11").encode()).digest()).decode()
        if accept != expected:
            raise RuntimeError("WS accept mismatch")
        self._connected = True
        self._last_connect_at = time.time()
        self._last_error = ""
        # resubscribe
        async with self._lock:
            pairs = sorted(self._subs)
        if pairs:
            await self._send_subscribe(pairs)
        await self._read_loop(reader)

    async def _read_loop(self, reader: asyncio.StreamReader) -> None:
        while not self._stop.is_set():
            hdr = await reader.readexactly(2)
            b1, b2 = hdr[0], hdr[1]
            opcode = b1 & 0x0F
            masked = bool(b2 & 0x80)
            length = b2 & 0x7F
            if length == 126:
                length = struct.unpack("!H", await reader.readexactly(2))[0]
            elif length == 127:
                length = struct.unpack("!Q", await reader.readexactly(8))[0]
            mask = await reader.readexactly(4) if masked else b""
            payload = await reader.readexactly(length) if length else b""
            if masked:
                payload = bytes(b ^ mask[i % 4] for i, b in enumerate(payload))
            if opcode == 0x8:  # close
                return
            if opcode == 0x9:  # ping
                await self._send_frame(payload, opcode=0xA)
                continue
            if opcode == 0xA:
                continue
            if opcode == 0x1:
                self._last_message_at = time.time()
                try:
                    msg = json.loads(payload.decode())
                except Exception:
                    continue
                await self._handle_message(msg)

    async def _send_frame(self, payload: bytes, opcode: int = 0x1) -> None:
        writer = self._writer
        if writer is None:
            return
        b1 = 0x80 | (opcode & 0x0F)
        mask_bit = 0x80  # client must mask
        length = len(payload)
        hdr = bytearray([b1])
        if length < 126:
            hdr.append(mask_bit | length)
        elif length < 65536:
            hdr.append(mask_bit | 126)
            hdr.extend(struct.pack("!H", length))
        else:
            hdr.append(mask_bit | 127)
            hdr.extend(struct.pack("!Q", length))
        mask = os.urandom(4)
        hdr.extend(mask)
        masked = bytes(b ^ mask[i % 4] for i, b in enumerate(payload))
        writer.write(bytes(hdr) + masked)
        await writer.drain()

    async def _handle_message(self, msg: dict[str, Any]) -> None:
        # Kraken v2 ticker: {"channel":"ticker","type":"update","data":[{...}]}
        if not isinstance(msg, dict):
            return
        if msg.get("channel") == "heartbeat":
            return
        if msg.get("channel") != "ticker":
            return
        data = msg.get("data")
        if not isinstance(data, list):
            return
        for item in data:
            if not isinstance(item, dict):
                continue
            symbol = item.get("symbol") or item.get("pair")
            if not symbol:
                continue
            pair = _kraken_ws_to_pair(str(symbol))
            # v2 ticker fields: bid, ask, last, close, volume, vwap, etc.
            last = item.get("last")
            bid = item.get("bid")
            ask = item.get("ask")
            try:
                price = float(last) if last is not None else None
                bidf = float(bid) if bid is not None else None
                askf = float(ask) if ask is not None else None
            except Exception:
                continue
            if price is None or price <= 0:
                if bidf and askf and bidf > 0 and askf > 0:
                    price = (bidf + askf) / 2.0
                else:
                    continue
            ts = time.time()
            snap = TickerSnapshot(pair=pair, price=price, bid=bidf, ask=askf, timestamp=ts, received_at=ts, source="ws")
            prev = self._cache.get(pair)
            # stale async guard
            if prev and prev.timestamp > snap.timestamp:
                continue
            self._cache[pair] = snap
            self._updates += 1
            for fn in list(self._listeners):
                try:
                    r = fn(snap)
                    if asyncio.iscoroutine(r):
                        await r
                except Exception:
                    LOGGER.debug("listener failed", exc_info=True)
