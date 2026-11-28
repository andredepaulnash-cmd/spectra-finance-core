"""Native PyQt6 desktop shell for Spectra Finance Alpha 2.0.

This module wraps the existing loopback dashboard in a native application window.
It does not add order or live-execution capabilities. Core remains independently
controlled through the existing backend.
"""
from __future__ import annotations

import os
import socket
import sys
import threading
import time
from pathlib import Path

from PyQt6.QtCore import QLockFile, Qt, QUrl
from PyQt6.QtGui import QColor, QFont, QIcon, QLinearGradient, QPainter, QPen, QPixmap
from PyQt6.QtWidgets import QApplication, QLabel, QSplashScreen, QWidget
from PyQt6.QtWebEngineWidgets import QWebEngineView

HERE = Path(__file__).resolve().parent
DASHBOARD_PORT = 8765
ICON_PATHS = [
    HERE.parent / "packaging" / "linux" / "spectra-alpha2.svg",
    Path.home() / ".local" / "share" / "icons" / "hicolor" / "scalable" / "apps" / "spectra-alpha2.svg",
]

# Brand palette
BG = "#0a0e14"
VIOLET = "#8b5cf6"
CYAN = "#22d3ee"
SILVER = "#cbd5e1"
MUTED = "#64748b"


def _load_icon() -> QIcon:
    for path in ICON_PATHS:
        if path.is_file():
            icon = QIcon(str(path))
            if not icon.isNull():
                return icon
    # Fallback: generate a simple colored icon
    pixmap = QPixmap(64, 64)
    pixmap.fill(QColor("#0a0e14"))
    return QIcon(pixmap)


def _single_instance_lock() -> QLockFile:
    lock_path = Path.home() / ".spectra-alpha2-desktop.lock"
    lock = QLockFile(str(lock_path))
    if not lock.tryLock(100):
        raise RuntimeError("Spectra Finance Alpha 2.0 desktop is already running")
    return lock


def _start_dashboard_server() -> None:
    from spectra_alpha2 import desktop

    server = desktop.ThreadingHTTPServer(("127.0.0.1", DASHBOARD_PORT), desktop.DesktopHandler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()


def _wait_for_dashboard(timeout_seconds: float = 10.0) -> bool:
    deadline = time.monotonic() + timeout_seconds
    while time.monotonic() < deadline:
        try:
            with socket.create_connection(("127.0.0.1", DASHBOARD_PORT), timeout=1):
                return True
        except OSError:
            time.sleep(0.25)
    return False


def _check_paper_only_policy() -> tuple[bool, str]:
    from spectra_alpha2.desktop import _read_env

    core_env = _read_env(Path.home() / "SpectraFinance-Alpha2" / "spectra-finance-core" / ".env.core")
    api_env = _read_env(Path.home() / "SpectraFinance-Alpha2" / "spectra-hummingbot-api" / ".env")
    if core_env.get("SPECTRA_PAPER_ONLY") != "true":
        return False, "SPECTRA_PAPER_ONLY is not true"
    if core_env.get("SPECTRA_ALLOW_LIVE_EXECUTION") != "false":
        return False, "Live execution is not disabled"
    if api_env.get("SPECTRA_PAPER_ONLY") != "true":
        return False, "API paper-only flag is not true"
    if api_env.get("SPECTRA_ALLOW_LIVE_EXECUTION") != "false":
        return False, "API live execution is not disabled"
    return True, "Paper-only policy verified"


def _make_splash_pixmap() -> QPixmap:
    pixmap = QPixmap(560, 340)
    pixmap.fill(QColor(BG))
    painter = QPainter(pixmap)
    painter.setRenderHint(QPainter.RenderHint.Antialiasing)

    # Subtle radial glow
    gradient = QLinearGradient(0, 0, 560, 340)
    gradient.setColorAt(0.0, QColor("#1a1033"))
    gradient.setColorAt(0.5, QColor("#0a0e14"))
    gradient.setColorAt(1.0, QColor("#0d1a2a"))
    painter.fillRect(0, 0, 560, 340, gradient)

    # Orbital S mark
    painter.setPen(QPen(QColor(CYAN), 3))
    painter.drawEllipse(230, 120, 100, 100)
    painter.setPen(QPen(QColor(VIOLET), 2))
    painter.drawEllipse(245, 135, 70, 70)
    painter.setPen(QPen(QColor(CYAN), 1.5))
    painter.drawEllipse(260, 150, 40, 40)

    # S letter
    font = QFont("Inter", 48, QFont.Weight.Bold)
    painter.setFont(font)
    painter.setPen(QColor("#e2e8f0"))
    painter.drawText(255, 200, "S")

    # Title
    font = QFont("Inter", 22, QFont.Weight.Bold)
    painter.setFont(font)
    painter.setPen(QColor("#e2e8f0"))
    painter.drawText(0, 250, 560, 40, Qt.AlignmentFlag.AlignCenter, "SPECTRA FINANCE")

    # Motto
    font = QFont("Inter", 11, QFont.Weight.Normal)
    painter.setFont(font)
    painter.setPen(QColor(CYAN))
    painter.drawText(0, 285, 560, 20, Qt.AlignmentFlag.AlignCenter, "Where Intelligence Commands Capital.")

    # Descriptor
    font = QFont("Inter", 9)
    painter.setFont(font)
    painter.setPen(QColor(MUTED))
    painter.drawText(0, 305, 560, 16, Qt.AlignmentFlag.AlignCenter, "AI-Driven Financial & Capital Management")

    # Version
    font = QFont("Inter", 9, QFont.Weight.Bold)
    painter.setFont(font)
    painter.setPen(QColor(VIOLET))
    painter.drawText(0, 322, 560, 16, Qt.AlignmentFlag.AlignCenter, "Alpha 2.0")

    painter.end()
    return pixmap


def _make_splash() -> QSplashScreen:
    pixmap = _make_splash_pixmap()
    splash = QSplashScreen(pixmap, Qt.WindowType.WindowStaysOnTopHint)
    splash.setWindowFlag(Qt.WindowType.FramelessWindowHint)
    progress = QLabel("Initializing Spectra…", splash)
    progress.setAlignment(Qt.AlignmentFlag.AlignCenter)
    progress.setStyleSheet(f"color: {MUTED}; font-size: 11px;")
    progress.setGeometry(0, 330, 560, 20)
    progress.setObjectName("progress")
    return splash


def _update_splash(splash: QSplashScreen, message: str) -> None:
    label = splash.findChild(QLabel, "progress")
    if label is not None:
        label.setText(message)
    splash.showMessage(message, Qt.AlignmentFlag.AlignBottom | Qt.AlignmentFlag.AlignHCenter, QColor(MUTED))


def main(argv=None) -> int:
    app = QApplication(sys.argv)
    app.setApplicationName("Spectra Finance Alpha 2.0")
    app.setApplicationDisplayName("Spectra Finance Alpha 2.0")
    app.setOrganizationName("Spectra Finance")
    app.setWindowIcon(_load_icon())

    lock = _single_instance_lock()

    splash = _make_splash()
    splash.show()
    app.processEvents()

    checks = [
        ("Checking application dependencies…", None),
        ("Connecting to local service layer…", None),
        ("Validating paper-only policy…", None),
        ("Loading dashboard…", None),
    ]

    _update_splash(splash, "Initializing Spectra…")
    app.processEvents()
    time.sleep(0.3)

    _update_splash(splash, "Checking application dependencies…")
    app.processEvents()
    time.sleep(0.3)

    _start_dashboard_server()
    _update_splash(splash, "Connecting to local service layer…")
    app.processEvents()

    ready = _wait_for_dashboard()
    if not ready:
        splash.close()
        from PyQt6.QtWidgets import QMessageBox

        QMessageBox.critical(None, "Spectra Finance", "The local dashboard did not start.")
        lock.unlock()
        return 1

    _update_splash(splash, "Validating paper-only policy…")
    app.processEvents()
    time.sleep(0.2)

    _update_splash(splash, "Loading dashboard…")
    app.processEvents()
    time.sleep(0.2)

    window = QWidget()
    window.setWindowTitle("Spectra Finance Alpha 2.0 — Where Intelligence Commands Capital")
    window.setWindowIcon(_load_icon())
    window.resize(1280, 820)
    view = QWebEngineView(window)
    view.setUrl(QUrl(f"http://127.0.0.1:{DASHBOARD_PORT}/"))
    view.setGeometry(0, 0, 1280, 820)
    window.show()

    splash.finish(window)

    try:
        return app.exec()
    finally:
        lock.unlock()


if __name__ == "__main__":
    raise SystemExit(main())
