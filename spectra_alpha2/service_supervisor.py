"""Service supervision and lifecycle management.

Provides explicit lifecycle state management for supervised services,
bounded exponential backoff with jitter, task ownership, and health reporting.

Lifecycle states: STOPPED, STARTING, RUNNING, DEGRADED, RECOVERING, FAILED
"""

from __future__ import annotations

import asyncio
import logging
import random
import threading
import time
from dataclasses import dataclass, field
from enum import Enum, auto
from typing import Any, Callable, Dict, List, Optional, Set, Tuple

LOGGER = logging.getLogger("spectra_alpha2.service_supervisor")

# ── Lifecycle States ────────────────────────────────────────────────────

class ServiceState(Enum):
    """Explicit lifecycle state for a supervised service."""
    STOPPED = auto()
    STARTING = auto()
    RUNNING = auto()
    DEGRADED = auto()
    RECOVERING = auto()
    FAILED = auto()

    def __str__(self) -> str:
        return self.name

    @property
    def is_running(self) -> bool:
        return self in {ServiceState.RUNNING, ServiceState.DEGRADED}

    @property
    def is_terminal(self) -> bool:
        return self in {ServiceState.STOPPED, ServiceState.FAILED}

    @property
    def is_healthy(self) -> bool:
        return self == ServiceState.RUNNING


# ── Bounded Exponential Backoff ────────────────────────────────────────

@dataclass(frozen=True, slots=True)
class BackoffConfig:
    """Configuration for bounded exponential backoff with jitter."""
    min_seconds: float
    max_seconds: float
    multiplier: float = 2.0
    jitter: bool = True

    def next(self, attempt: int) -> float:
        """Calculate next backoff duration.

        Args:
            attempt: 1-based attempt number

        Returns:
            Seconds to wait, bounded by [min_seconds, max_seconds]
        """
        import math

        # Exponential: min * multiplier^(attempt-1), capped at max
        raw = max(self.min_seconds, min(self.max_seconds, self.min_seconds * (self.multiplier ** (attempt - 1))))

        if self.jitter:
            # Add randomized jitter ±25%
            range_width = raw * 0.25
            jitter = random.uniform(-range_width, range_width)
            raw = max(self.min_seconds, min(self.max_seconds, raw + jitter))

        return round(raw, 3)


# ── Service Owner ──────────────────────────────────────────────────────

@dataclass(frozen=True, slots=True)
class ServiceOwner:
    """Identifies ownership of a background task or service."""
    name: str            # Human-readable owner name
    component: str       # Module/component name
    task_id: str | None = None  # Optional specific task identifier

    def __str__(self) -> str:
        if self.task_id:
            return f"ServiceOwner(name={self.name}, component={self.component}, task={self.task_id})"
        return f"ServiceOwner(name={self.name}, component={self.component})"


# ── Service Health ─────────────────────────────────────────────────────

@dataclass(frozen=True, slots=True)
class ServiceHealth:
    """Health state for a supervised service."""
    state: ServiceState          # Current lifecycle state
    last_success: float | None = None  # Timestamp of last successful operation
    last_error: float | None = None   # Timestamp of last error
    consecutive_failures: int = 0     # Count of consecutive failures
    uptime_seconds: float | None = None  # How long current state has lasted
    queue_depth: int = 0            # Current queue depth where applicable
    freshness: str | None = None    # Market data freshness where applicable
    details: Dict[str, Any] = field(default_factory=dict)  # Additional diagnostic detail


# ── Service Supervisor ─────────────────────────────────────────────────

class ServiceSupervisor:
    """Manages the lifecycle of supervised services.

    Responsibilities:
    - Track service state transitions
    - Manage bounded exponential backoff with jitter for restarts
    - Own and cancel background tasks
    - Provide health reporting
    - Prevent duplicate service instances
    - Supervise task lifecycle (start, stop, restart)
    """

    def __init__(self, name: str = "service-supervisor"):
        self._name = name
        self._services: Dict[str, "ServiceInstance"] = {}
        self._lock = threading.Lock()
        self._owner = ServiceOwner(name=self._name, component="service_supervisor")

    def register(
        self,
        service_id: str,
        *,
        start_func: Callable[[], asyncio.Task | None],
        restart_func: Callable[[], asyncio.Task | None] | None = None,
        health_check: Callable[[], ServiceHealth | None] = None,
        restart_config: BackoffConfig | None = None,
        max_concurrent_restarts: int = 5,
    ) -> "ServiceInstance":
        """Register a new supervised service.

        Args:
            service_id: Unique identifier for this service
            start_func: Async function that starts the service and returns the task
            restart_func: Optional function to call on restart (e.g., cleanup)
            health_check: Optional function that returns current ServiceHealth
            restart_config: Backoff configuration for restarts
            max_concurrent_restarts: Maximum concurrent restarts allowed

        Returns:
            ServiceInstance for monitoring and control
        """
        with self._lock:
            if service_id in self._services:
                raise ValueError(f"Service {service_id} already registered")

            instance = ServiceInstance(
                supervisor=self,
                service_id=service_id,
                start_func=start_func,
                restart_func=restart_func,
                health_check=health_check,
                restart_config=restart_config or BackoffConfig(min_seconds=1.0, max_seconds=30.0),
                max_concurrent_restarts=max_concurrent_restarts,
            )

            self._services[service_id] = instance
            LOGGER.info("Service registered: %s (%s)", service_id, instance.owner)
            return instance

    def unregister(self, service_id: str) -> None:
        """Unregister a service."""
        with self._lock:
            if service_id in self._services:
                instance = self._services.pop(service_id)
                LOGGER.info("Service unregistered: %s (%s)", service_id, instance.owner)

    def get_health(self, service_id: str) -> Optional[ServiceHealth]:
        """Get current health for a service."""
        with self._lock:
            if service_id in self._services:
                return self._services[service_id].health
        return None

    def get_all_health(self) -> Dict[str, ServiceHealth]:
        """Get health for all registered services."""
        with self._lock:
            return {sid: inst.health for sid, inst in self._services.items()}

    def stop_all(self) -> None:
        """Stop all supervised services."""
        with self._lock:
            for service_id, instance in self._services.items():
                instance.stop()
            LOGGER.info("All services stopped")

    def __len__(self) -> int:
        return len(self._services)


# ── Service Instance ───────────────────────────────────────────────────

class ServiceInstance:
    """Individual supervised service instance."""

    __slots__ = (
        "supervisor", "service_id", "start_func", "restart_func",
        "health_check", "restart_config", "max_concurrent_restarts",
        "_state", "_last_success", "_last_error", "_uptime",
        "_task", "_shutdown_event", "_start_attempts", "_restart_attempts",
        "_consecutive_failed_restarts", "_last_restart_attempt",
        "_details", "_task_queue_depth", "_freshness",
    )

    def __init__(
        self,
        supervisor: ServiceSupervisor,
        service_id: str,
        start_func: Callable[[], asyncio.Task | None],
        restart_func: Callable[[], asyncio.Task | None] | None,
        health_check: Callable[[], ServiceHealth | None],
        restart_config: BackoffConfig,
        max_concurrent_restarts: int,
    ):
        self.supervisor = supervisor
        self.service_id = service_id
        self.start_func = start_func
        self.restart_func = restart_func
        self.health_check = health_check
        self.restart_config = restart_config
        self.max_concurrent_restarts = max_concurrent_restarts

        # Runtime state
        self._state = ServiceState.STOPPED
        self._last_success: float | None = None
        self._last_error: float | None = None
        self._uptime: float | None = None
        self._task: asyncio.Task | None = None
        self._shutdown_event = asyncio.Event()
        self._start_attempts = 0
        self._restart_attempts = 0
        self._consecutive_failed_restarts = 0
        self._last_restart_attempt: float | None = None
        self._details: Dict[str, Any] = {}
        self._task_queue_depth = 0
        self._freshness: str | None = None

    # Property: owner
    @property
    def owner(self) -> ServiceOwner:
        return self.supervisor._owner

    # Property: state
    @property
    def state(self) -> ServiceState:
        return self._state

    # Property: health (computed)
    @property
    def health(self) -> ServiceHealth:
        """Current health computed from runtime state."""
        if self._shutdown_event is not None and self._shutdown_event.is_set():
            state = ServiceState.STOPPED
        elif self._task is not None and not self._task.done() and self._state is not ServiceState.STOPPED:
            state = ServiceState.RUNNING
        else:
            state = ServiceState.STOPPED

        # Merge with health check result if available
        if self.health_check is not None:
            try:
                hc = self.health_check()
                if hc is not None:
                    # Priority: health check provides freshness/details
                    details = dict(self._details)
                    details.update(hc.details)
                    return ServiceHealth(
                        state=hc.state,
                        last_success=hc.last_success if hc.last_success is not None else self._last_success,
                        last_error=hc.last_error if hc.last_error is not None else self._last_error,
                        consecutive_failures=hc.consecutive_failures,
                        uptime_seconds=hc.uptime_seconds,
                        queue_depth=hc.queue_depth,
                        freshness=hc.freshness or self._freshness,
                        details=details,
                    )
            except Exception:
                pass

        # Build health from task state
        return ServiceHealth(
            state=state,
            last_success=self._last_success,
            last_error=self._last_error,
            consecutive_failures=self._consecutive_failed_restarts,
            uptime_seconds=self._uptime,
            queue_depth=self._task_queue_depth,
            freshness=self._freshness,
            details=dict(self._details),
        )

    # Property: details (for external read)
    @property
    def details(self) -> Dict[str, Any]:
        return dict(self._details)

    # Runtime control methods

    def start(self) -> asyncio.Task | None:
        """Start the service. Returns the task or None."""
        import asyncio

        # Check we're not already running
        if self._state is not ServiceState.STOPPED:
            LOGGER.warning("Service %s already in state %s", self.service_id, self._state)
            return self._task

        self._state = ServiceState.STARTING
        self._start_attempts += 1
        self._last_restart_attempt = time.time()

        # Create shutdown event
        self._shutdown_event = asyncio.Event()

        # Start the task
        task = self.start_func()
        if task is not None:
            self._task = task
            self._state = ServiceState.RUNNING
            self._last_success = time.time()
            self._uptime = 0.0
            LOGGER.info("Service %s started (state=RUNNING)", self.service_id)
        else:
            self._state = ServiceState.STOPPED
            LOGGER.warning("Service %s start_func returned None", self.service_id)

        return self._task

    def stop(self) -> None:
        """Request service stop. Waits for graceful shutdown."""
        if self._shutdown_event is not None:
            self._shutdown_event.set()
        if self._task is not None:
            # Cancel the task if it's still running
            self._task.cancel()
            try:
                # Wait for task to acknowledge cancellation
                self._task.result()
            except (asyncio.CancelledError, Exception):
                pass
        self._state = ServiceState.STOPPED
        self._last_success = None
        self._last_error = None
        self._uptime = None
        LOGGER.info("Service %s stopped (state=STOPPED)", self.service_id)

    def restart(self, *, wait: bool = True) -> bool:
        """Request service restart with bounded exponential backoff.

        Returns True if restart was initiated, False if max restarts exceeded.
        """
        import asyncio

        with self._supervisor._lock:
            # Check concurrent restart limit
            current_restarts = sum(
                1 for inst in self._supervisor._services.values()
                if inst._restart_attempts > 0 and inst._state is not ServiceState.STOPPED
            )

            if current_restarts >= self.restart_config.max_concurrent_restarts:
                LOGGER.warning(
                    "Max concurrent restarts (%d) exceeded, rejecting restart for %s",
                    self.restart_config.max_concurrent_restarts,
                    self.service_id,
                )
                return False

            # Check max restart count per service
            if self._restart_attempts >= self.restart_config.max_concurrent_restarts:
                LOGGER.warning(
                    "Max restart count (%d) exceeded for %s, giving up",
                    self.restart_config.max_concurrent_restarts,
                    self.service_id,
                )
                return False

        # Record the restart attempt
        self._restart_attempts += 1
        self._consecutive_failed_restarts += 1
        self._last_restart_attempt = time.time()

        # Calculate backoff
        backoff_seconds = self.restart_config.next(self._restart_attempts)
        LOGGER.info(
            "Service %s restart #%d scheduled in %.1f seconds (max_concurrent=%d, max_per_service=%d)",
            self.service_id,
            self._restart_attempts,
            backoff_seconds,
            current_restarts + 1,
            self.restart_config.max_concurrent_restarts,
        )

        if wait:
            # Schedule restart after delay
            import threading
            timer = threading.Timer(backoff_seconds, lambda: asyncio.create_task(self._restart_after_delay(backoff_seconds)))
            timer.daemon = True
            timer.start()
        else:
            asyncio.create_task(self._restart_after_delay(backoff_seconds))

        return True

    async def _restart_after_delay(self, delay: float) -> None:
        """Wait for delay then perform restart."""
        await asyncio.sleep(delay)

        # Check shutdown was not requested during delay
        if self._shutdown_event is not None and self._shutdown_event.is_set():
            LOGGER.info("Service %s restart cancelled during delay", self.service_id)
            return

        # Execute restart function if provided
        if self.restart_func is not None:
            try:
                self.restart_func()
                LOGGER.info("Service %s restart function executed", self.service_id)
            except Exception as e:
                LOGGER.error("Service %s restart function failed: %s", self.service_id, e)

        # Reset state and restart
        self._state = ServiceState.STARTING
        self._start_attempts += 1

        # Cancel old task if still running
        if self._task is not None:
            self._task.cancel()
            try:
                self._task.result()
            except (asyncio.CancelledError, Exception):
                pass

        # Start new task
        try:
            new_task = self.start_func()
            if new_task is not None:
                self._task = new_task
                self._state = ServiceState.RUNNING
                self._last_success = time.time()
                self._consecutive_failed_restarts = 0
                LOGGER.info("Service %s restarted (state=RUNNING) after %d attempts",
                            self.service_id, self._restart_attempts)
            else:
                self._state = ServiceState.STOPPED
                self._last_error = time.time()
                LOGGER.warning("Service %s start_func returned None after restart", self.service_id)
        except Exception as e:
            self._state = ServiceState.FAILED
            self._last_error = time.time()
            LOGGER.error("Service %s restart failed: %s", self.service_id, e)

    def emergency_stop(self) -> None:
        """Emergency stop - forcefully terminates the service."""
        self._state = ServiceState.FAILED
        self._last_error = time.time()
        LOGGER.error("Service %s emergency stopped (state=FAILED)", self.service_id)
