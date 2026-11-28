"""Shared fail-closed shutdown gate for Spectra Finance Alpha 2.0.

Signal handlers set the gate; the execution boundary checks it before dispatch.
This is the single source of truth for shutdown state.
"""
from __future__ import annotations

import threading

_shutdown_requested = False
_lock = threading.Lock()


def request_shutdown() -> None:
    """Mark the process as shutting down. Thread-safe."""
    global _shutdown_requested
    with _lock:
        _shutdown_requested = True


def is_shutdown_requested() -> bool:
    """Return True if shutdown has been requested. Thread-safe."""
    with _lock:
        return _shutdown_requested


def reset_shutdown() -> None:
    """Reset the shutdown gate (for testing only)."""
    global _shutdown_requested
    with _lock:
        _shutdown_requested = False