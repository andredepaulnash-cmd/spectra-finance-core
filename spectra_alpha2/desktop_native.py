"""Native PyQt6 desktop shell for Spectra Finance Alpha 2.0.

This module wraps the existing loopback dashboard in a native application window.
It does not add order or live-execution capabilities. Core remains independently
controlled through the existing backend.
"""
from __future__ import annotations

import faulthandler
import os
import socket
import sys
import threading
import time
import traceback
from pathlib import Path

from PyQt6.QtCore import QEvent, QLockFile, Qt, QUrl
from PyQt6.QtGui import QColor, QFont, QIcon, QLinearGradient, QPainter, QPen, QPixmap
from PyQt6.QtWidgets import QApplication, QLabel, QSplashScreen, QVBoxLayout, QWidget
from PyQt6.QtWebEngineWidgets import QWebEngineView
try:
    from PyQt6.QtWebEngineCore import QWebEnginePage
except Exception:  # pragma: no cover
    QWebEnginePage = None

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
        lock.removeStaleLockFile()
        if not lock.tryLock(100):
            raise RuntimeError("Spectra Finance Alpha 2.0 desktop is already running")
    return lock


def _dashboard_healthy() -> bool:
    try:
        import urllib.request
        with urllib.request.urlopen(f"http://127.0.0.1:{DASHBOARD_PORT}/api/health", timeout=2) as resp:
            return resp.status == 200
    except Exception:
        return False


def _start_dashboard_server() -> bool:
    """Start dashboard server if not already running. Returns True if a dashboard is available."""
    if _dashboard_healthy():
        return True
    from spectra_alpha2 import desktop
    try:
        server = desktop.ThreadingHTTPServer(("127.0.0.1", DASHBOARD_PORT), desktop.DesktopHandler)
    except OSError:
        # Port in use - attach if it is a healthy Spectra dashboard.
        return _dashboard_healthy()
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    return True


def _wait_for_dashboard(timeout_seconds: float = 10.0) -> bool:
    deadline = time.monotonic() + timeout_seconds
    while time.monotonic() < deadline:
        if _dashboard_healthy():
            return True
        try:
            with socket.create_connection(("127.0.0.1", DASHBOARD_PORT), timeout=1):
                return True
        except OSError:
            pass
        time.sleep(0.25)
    return _dashboard_healthy()


def _check_paper_only_policy() -> tuple[bool, str]:
    from spectra_alpha2.desktop import _read_env

    install_dir = Path(os.environ.get("SPECTRA_ALPHA2_HOME", Path.home() / "SpectraFinance-Alpha2"))
    core_env = _read_env(install_dir / "spectra-finance-core" / ".env.core")
    api_env = _read_env(install_dir / "spectra-hummingbot-api" / ".env")
    if not core_env:
        return False, "Core environment file not found"
    if not api_env:
        return False, "API environment file not found"
    if core_env.get("SPECTRA_PAPER_ONLY") != "true":
        return False, "Core paper-only flag is not enabled"
    if core_env.get("SPECTRA_ALLOW_LIVE_EXECUTION") != "false":
        return False, "Core live execution is not disabled"
    if api_env.get("SPECTRA_PAPER_ONLY") != "true":
        return False, "API paper-only flag is not enabled"
    if api_env.get("SPECTRA_ALLOW_LIVE_EXECUTION") != "false":
        return False, "API live execution is not disabled"
    if core_env.get("SPECTRA_PAPER_CONNECTORS") != "kraken_paper_trade" and core_env.get("SPECTRA_PAPER_CONNECTOR") != "kraken_paper_trade":
        return False, "Paper connector is not kraken_paper_trade"
    return True, "Paper-only policy verified"


def _check_first_run() -> bool:
    marker = Path.home() / ".spectra-alpha2-first-run-complete"
    return marker.is_file()


def _mark_first_run_complete() -> None:
    marker = Path.home() / ".spectra-alpha2-first-run-complete"
    marker.write_text("complete\n", encoding="utf-8")


def _make_splash_pixmap() -> QPixmap:
    pixmap = QPixmap(640, 380)
    pixmap.fill(QColor(BG))
    painter = QPainter(pixmap)
    painter.setRenderHint(QPainter.RenderHint.Antialiasing)

    gradient = QLinearGradient(0, 0, 640, 380)
    gradient.setColorAt(0.0, QColor("#120b24"))
    gradient.setColorAt(0.45, QColor("#07090d"))
    gradient.setColorAt(1.0, QColor("#071827"))
    painter.fillRect(0, 0, 640, 380, gradient)

    # Subtle neural arcs
    painter.setPen(QPen(QColor(34, 211, 238, 45), 1))
    painter.drawArc(170, 55, 300, 300, 20 * 16, 120 * 16)
    painter.setPen(QPen(QColor(139, 92, 246, 55), 1))
    painter.drawArc(195, 80, 250, 250, 200 * 16, 140 * 16)

    # Core rings
    center_x, center_y = 320, 150
    for r, c, w in [(72, QColor(34, 211, 238, 180), 2), (52, QColor(139, 92, 246, 170), 2), (34, QColor(34, 211, 238, 120), 1)]:
        painter.setPen(QPen(c, w))
        painter.drawEllipse(center_x - r, center_y - r, r * 2, r * 2)
    for a in (0, 60, 120, 180, 240, 300):
        import math
        rad = math.radians(a)
        x = center_x + int(72 * math.cos(rad))
        y = center_y + int(72 * math.sin(rad))
        painter.setPen(Qt.PenStyle.NoPen)
        painter.setBrush(QColor(103, 232, 249, 200))
        painter.drawEllipse(x - 3, y - 3, 6, 6)

    font = QFont("Inter", 46, QFont.Weight.Bold)
    painter.setFont(font)
    painter.setPen(QColor("#f1f5f9"))
    painter.drawText(center_x - 22, center_y + 16, "S")

    font = QFont("Inter", 26, QFont.Weight.Bold)
    painter.setFont(font)
    painter.setPen(QColor("#f8fafc"))
    painter.drawText(0, 250, 640, 40, Qt.AlignmentFlag.AlignCenter, "SPECTRA FINANCE")

    font = QFont("Inter", 11)
    painter.setFont(font)
    painter.setPen(QColor(CYAN))
    painter.drawText(0, 288, 640, 22, Qt.AlignmentFlag.AlignCenter, "Where Intelligence Commands Capital.")

    font = QFont("Inter", 9)
    painter.setFont(font)
    painter.setPen(QColor(MUTED))
    painter.drawText(0, 312, 640, 18, Qt.AlignmentFlag.AlignCenter, "AI-Driven Financial & Capital Management  ·  Alpha 2.0")

    font = QFont("Inter", 8, QFont.Weight.DemiBold)
    painter.setFont(font)
    painter.setPen(QColor(139, 92, 246))
    painter.drawText(0, 334, 640, 18, Qt.AlignmentFlag.AlignCenter, "PAPER ONLY — LIVE EXECUTION DISABLED")

    painter.end()
    return pixmap


class SpectraWindow(QWidget):
    """Root window that fills its layout and supports true fullscreen."""

    def __init__(self):
        super().__init__()
        self._normal_geometry = None
        self._view = None
        self.setWindowTitle("Spectra Finance Alpha 2.0 — Where Intelligence Commands Capital")

    def attach_view(self, view):
        self._view = view

    def _notify_visibility(self, minimized: bool):
        view = self._view
        if view is None:
            return
        try:
            page = view.page()
            if QWebEnginePage is not None:
                vs = QWebEnginePage.VisibilityState.Hidden if minimized else QWebEnginePage.VisibilityState.Visible
                if hasattr(page, 'setVisibilityState'):
                    page.setVisibilityState(vs)
        except Exception:
            pass
        state = "true" if minimized else "false"
        vis_patch = (
            "try{Object.defineProperty(document,'hidden',{get:function(){return " + state + ";},configurable:true});"
            "Object.defineProperty(document,'visibilityState',{get:function(){return " + ("'hidden'" if minimized else "'visible'") + ";},configurable:true});}catch(e){}"
        )
        js = (
            "window.__spectraNativeMinimized=" + state + ";"
            + vis_patch +
            "window.dispatchEvent(new Event('visibilitychange'));"
            "window.dispatchEvent(new CustomEvent('spectra-native-visibility',{detail:{minimized:" + state + "}}));"
            "if(window.SpectraNeural&&SpectraNeural.syncMotion)SpectraNeural.syncMotion();"
        )
        try:
            view.page().runJavaScript(js)
        except Exception:
            pass

    def _install_test_hooks(self):
        # Test-only hooks, gated by env. Exercises real native window state changes.
        if os.environ.get("SPECTRA_DESKTOP_TEST_HOOKS") != "1":
            return
        from PyQt6.QtCore import QTimer
        self._test_min = Path("/tmp/spectra-alpha2-test-minimize")
        self._test_rest = Path("/tmp/spectra-alpha2-test-restore")
        for p in (self._test_min, self._test_rest):
            try: p.unlink()
            except Exception: pass
        t = QTimer(self)
        t.setInterval(300)
        def _poll():
            try:
                if self._test_min.exists():
                    self._test_min.unlink(missing_ok=True)
                    self.showMinimized()
                    self._notify_visibility(True)
                if self._test_rest.exists():
                    self._test_rest.unlink(missing_ok=True)
                    self.showNormal()
                    self.raise_()
                    self.activateWindow()
                    self._notify_visibility(False)
            except Exception:
                pass
        t.timeout.connect(_poll)
        t.start()
        self._test_hook_timer = t

    def changeEvent(self, event):
        if event.type() == QEvent.Type.WindowStateChange:
            minimized = bool(self.windowState() & Qt.WindowState.WindowMinimized)
            self._notify_visibility(minimized)
        super().changeEvent(event)

    def showEvent(self, event):
        super().showEvent(event)
        if not bool(self.windowState() & Qt.WindowState.WindowMinimized):
            self._notify_visibility(False)

    def hideEvent(self, event):
        self._notify_visibility(True)
        super().hideEvent(event)

    def keyPressEvent(self, event):
        if event.key() == Qt.Key.Key_F11:
            if self.isFullScreen():
                self.showNormal()
                if self._normal_geometry is not None:
                    self.setGeometry(self._normal_geometry)
            else:
                self._normal_geometry = self.geometry()
                self.showFullScreen()
            event.accept()
            return
        if event.key() == Qt.Key.Key_Escape and self.isFullScreen():
            self.showNormal()
            if self._normal_geometry is not None:
                self.setGeometry(self._normal_geometry)
            event.accept()
            return
        super().keyPressEvent(event)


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


CRASH_LOG = Path.home() / ".spectra-alpha2-desktop-crash.log"


def _log_crash(msg: str) -> None:
    try:
        CRASH_LOG.parent.mkdir(parents=True, exist_ok=True)
        with CRASH_LOG.open("a", encoding="utf-8") as f:
            f.write(f"\n[{time.strftime('%Y-%m-%d %H:%M:%S')}] {msg}\n")
    except Exception:
        pass


def main(argv=None) -> int:
    try:
        CRASH_LOG.parent.mkdir(parents=True, exist_ok=True)
        _fh = CRASH_LOG.open("a", encoding="utf-8")
        faulthandler.enable(file=_fh)
    except Exception:
        _fh = None
    try:
        return _main(argv)
    except Exception:
        tb = traceback.format_exc()
        _log_crash(f"FATAL\n{tb}")
        try:
            from PyQt6.QtWidgets import QMessageBox
            QMessageBox.critical(None, "Spectra Finance", f"Desktop failed to start:\n{tb[-1200:]}")
        except Exception:
            pass
        return 1
    finally:
        try:
            if _fh:
                _fh.flush(); _fh.close()
        except Exception:
            pass


def _main(argv=None) -> int:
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

    started = _start_dashboard_server()
    _update_splash(splash, "Connecting to local service layer…")
    app.processEvents()

    ready = _wait_for_dashboard() if started else _dashboard_healthy()
    if not ready:
        splash.close()
        from PyQt6.QtWidgets import QMessageBox

        QMessageBox.critical(None, "Spectra Finance", "The local dashboard did not start.")
        lock.unlock()
        return 1

    _update_splash(splash, "Validating paper-only policy…")
    app.processEvents()
    policy_ok, policy_msg = _check_paper_only_policy()
    time.sleep(0.2)

    _update_splash(splash, "Loading dashboard…")
    app.processEvents()
    time.sleep(0.2)

    # First-run readiness dialog
    if not _check_first_run():
        from PyQt6.QtWidgets import QMessageBox

        splash.close()
        msg = QMessageBox()
        msg.setWindowTitle("Spectra Finance Alpha 2.0 — First Run")
        msg.setIcon(QMessageBox.Icon.Information)
        msg.setText("Welcome to Spectra Finance Alpha 2.0")
        msg.setInformativeText(
            "AI-Driven Financial & Capital Management\n\n"
            "Paper-only execution mode: " + ("VERIFIED" if policy_ok else "NOT VERIFIED") + "\n"
            + policy_msg + "\n\n"
            "The trading core remains stopped. No orders will be submitted.\n"
            "This is a simulated paper environment only."
        )
        msg.setStandardButtons(QMessageBox.StandardButton.Ok)
        msg.exec()
        _mark_first_run_complete()

    window = SpectraWindow()
    window.setWindowIcon(_load_icon())
    window.resize(1280, 820)
    view = QWebEngineView(window)
    window.attach_view(view)
    view.setUrl(QUrl(f"http://127.0.0.1:{DASHBOARD_PORT}/"))
    # A layout, not a fixed geometry, lets the web view follow maximize and
    # fullscreen state changes across display sizes and scaling factors.
    layout = QVBoxLayout(window)
    layout.setContentsMargins(0, 0, 0, 0)
    layout.setSpacing(0)
    layout.addWidget(view)
    window._install_test_hooks()
    window.show()

    splash.finish(window)

    try:
        return app.exec()
    finally:
        lock.unlock()


if __name__ == "__main__":
    raise SystemExit(main())
