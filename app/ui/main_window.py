"""Administrator shell: sidebar navigation + page stack."""

from __future__ import annotations

import logging
from collections.abc import Callable

from PySide6.QtCore import Qt, QTimer, Signal
from PySide6.QtGui import QCloseEvent
from PySide6.QtWidgets import (
    QApplication,
    QFrame,
    QHBoxLayout,
    QLabel,
    QMainWindow,
    QMessageBox,
    QPushButton,
    QStackedWidget,
    QVBoxLayout,
    QWidget,
)

from app.constants import APP_NAME, APP_VERSION
from app.ui import theme
from app.ui.update_worker import UpdateCheckWorker
from app.utils.paths import is_frozen
from app.ui.window_sizing import (
    fit_to_screen,
    restore_window_geometry,
    save_window_geometry,
    was_visible_last_time,
)

NAV_ITEMS = [
    ("dashboard", "Dashboard"),
    ("employees", "Employees"),
    ("shifts", "Shifts"),
    ("attendance", "Attendance"),
    ("qr", "QR Codes"),
    ("reports", "Reports"),
    ("settings", "Settings"),
    ("admin", "Admin Account"),
]

#: What a read-only Viewer account sees. Dashboard and reports, nothing
#: that writes.
VIEWER_NAV_ITEMS = ("dashboard", "reports")


class Sidebar(QFrame):
    """The rail: identity, navigation, the kiosk, and who is signed in.

    The brand sits on its own darker plate so the product name reads as a
    masthead rather than as another navigation item, and the whole rail is
    width-locked so a long organisation name cannot push the buttons about.
    """

    navigate = Signal(str)
    open_kiosk = Signal()
    logout = Signal()

    WIDTH = 236

    def __init__(
        self, organization: str, username: str, role: str = "admin", parent: QWidget | None = None
    ) -> None:
        super().__init__(parent)
        self.setObjectName("Sidebar")
        self.setFixedWidth(self.WIDTH)
        self.role = role

        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(0)

        layout.addWidget(self._build_brand())

        nav = QVBoxLayout()
        nav.setContentsMargins(
            theme.SPACING_S, theme.SPACING_M, theme.SPACING_S, theme.SPACING_S
        )
        nav.setSpacing(theme.SPACING_2XS)

        self._buttons: dict[str, QPushButton] = {}
        for key, label in NAV_ITEMS:
            if role != "admin" and key not in VIEWER_NAV_ITEMS:
                continue
            button = QPushButton(label)
            button.setObjectName("NavButton")
            button.setCheckable(True)
            button.setCursor(Qt.CursorShape.PointingHandCursor)
            button.clicked.connect(lambda _=False, k=key: self.navigate.emit(k))
            nav.addWidget(button)
            self._buttons[key] = button

        nav.addSpacing(theme.SPACING_S)

        kiosk = QPushButton("Attendance Kiosk")
        kiosk.setObjectName("NavKiosk")
        kiosk.setCursor(Qt.CursorShape.PointingHandCursor)
        kiosk.setToolTip("Full-screen employee scanning screen (F11)")
        kiosk.clicked.connect(self.open_kiosk.emit)
        nav.addWidget(kiosk)

        layout.addLayout(nav)
        layout.addStretch(1)
        layout.addWidget(self._build_identity(username, organization))

    def _build_brand(self) -> QWidget:
        plate = QWidget()
        plate.setObjectName("SidebarBrand")
        layout = QVBoxLayout(plate)
        layout.setContentsMargins(
            theme.SPACING_M, theme.SPACING_M, theme.SPACING_S, theme.SPACING_M
        )
        layout.setSpacing(theme.SPACING_2XS)

        brand = QLabel(APP_NAME.upper())
        brand.setObjectName("SidebarTitle")
        layout.addWidget(brand)

        tagline = QLabel("ATTENDANCE")
        tagline.setObjectName("SidebarSubtitle")
        layout.addWidget(tagline)
        return plate

    def _build_identity(self, username: str, organization: str) -> QWidget:
        block = QWidget()
        layout = QVBoxLayout(block)
        layout.setContentsMargins(
            theme.SPACING_M, theme.SPACING_S, theme.SPACING_M, theme.SPACING_M
        )
        layout.setSpacing(theme.SPACING_XS)

        divider = QFrame()
        divider.setObjectName("RailDivider")
        divider.setFixedHeight(1)
        layout.addWidget(divider)

        self._user = QLabel(username)
        self._user.setObjectName("SidebarUser")
        self._user.setWordWrap(True)
        layout.addWidget(self._user)

        self._role = QLabel("Administrator")
        self._role.setObjectName("SidebarRole")
        self._role.setWordWrap(True)
        layout.addWidget(self._role)

        logout = QPushButton("Sign out")
        logout.setObjectName("NavLogout")
        logout.setCursor(Qt.CursorShape.PointingHandCursor)
        logout.clicked.connect(self.logout.emit)
        layout.addWidget(logout)

        footer = QLabel(f"v{APP_VERSION}")
        footer.setObjectName("SidebarVersion")
        layout.addWidget(footer)

        self._organization = organization
        return block

    def set_user(self, username: str, organization: str = "") -> None:
        self._user.setText(username)
        if organization:
            self._role.setText(organization)

    def select(self, key: str) -> None:
        for name, button in self._buttons.items():
            button.setChecked(name == key)


class MainWindow(QMainWindow):
    """Hosts every admin page and the kiosk."""

    signed_out = Signal(str)
    update_install_requested = Signal(str)

    def __init__(self, context, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.context = context
        self._update_check_worker: UpdateCheckWorker | None = None
        admin = context.authentication.current_admin
        self.setWindowTitle(context.display_title)
        # Clamped to the real screen: a minimum wider than the screen makes
        # the window impossible to move, resize or minimize on small laptops
        # and on HiDPI / high display-scale setups.
        fit_to_screen(self, (1180, 720), (1360, 820))

        central = QWidget()
        root = QHBoxLayout(central)
        root.setContentsMargins(0, 0, 0, 0)
        root.setSpacing(0)

        self.sidebar = Sidebar(
            context.organization_name,
            admin.display_name if admin else "admin",
            admin.role if admin else "admin",
        )
        self.sidebar.navigate.connect(self.show_page)
        self.sidebar.logout.connect(self._confirm_logout)
        root.addWidget(self.sidebar)

        self.stack = QStackedWidget()
        root.addWidget(self.stack, 1)
        self.setCentralWidget(central)

        self._pages: dict[str, QWidget] = {}
        self._factories: dict[str, Callable[[], QWidget]] = {}
        self._current_key = "dashboard"

        self._idle_timer = QTimer(self)
        self._idle_timer.setInterval(30_000)
        self._idle_timer.timeout.connect(self._check_auto_logout)
        self._idle_timer.start()

        self._refresh_clock = QTimer(self)
        self._refresh_clock.setInterval(60_000)
        self._refresh_clock.timeout.connect(self._on_clock_tick)
        self._refresh_clock.start()

        self.statusBar().showMessage(f"Data folder: {context.paths.root}")

    # -- page registry -------------------------------------------------------
    def register(self, key: str, widget: QWidget) -> None:
        self._factories.pop(key, None)
        self._pages[key] = widget
        self.stack.addWidget(widget)

    def register_factory(self, key: str, factory: Callable[[], QWidget]) -> None:
        """Build a page the first time it is opened.

        Every page used to be built after sign-in, which meant the employee
        list, attendance history, reports and settings all loaded before the
        dashboard appeared. On a full roster that held the window back by a
        couple of seconds for pages the administrator might not visit. The
        factory defers that work until the page is actually shown.
        """
        if key in self._pages:
            return
        self._factories[key] = factory

    def ensure_page(self, key: str) -> QWidget | None:
        """Return the page for ``key``, building it on first use."""
        widget = self._pages.get(key)
        if widget is not None:
            return widget
        factory = self._factories.pop(key, None)
        if factory is None:
            return None
        widget = factory()
        self.register(key, widget)
        return widget

    @property
    def pages(self) -> dict[str, QWidget]:
        """Pages built so far, keyed by navigation name."""
        return self._pages

    def show_page(self, key: str) -> None:
        widget = self._pages.get(key)
        built_now = widget is None
        if widget is None:
            widget = self.ensure_page(key)
        if widget is None:
            return
        self._current_key = key
        self.sidebar.select(key)
        self.stack.setCurrentWidget(widget)
        # A page that was just built already loaded its data in its
        # constructor. Refreshing it here would query everything twice, which
        # is most of the cost of opening the Reports page for the first time.
        if not built_now:
            refresh = getattr(widget, "refresh", None)
            if callable(refresh):
                refresh()
        self.statusBar().showMessage(f"Data folder: {self.context.paths.root}")

    def refresh_current(self) -> None:
        widget = self._pages.get(self._current_key)
        refresh = getattr(widget, "refresh", None)
        if callable(refresh):
            refresh()

    def _on_clock_tick(self) -> None:
        """Refresh live pages only, once a minute.

        The old tick refreshed whatever page was open. On the Reports page
        that reset the chosen From/To range back to this week and rebuilt the
        report every minute, even though nobody had asked for a new one. A
        page opts in with ``follows_clock = True``.
        """
        widget = self._pages.get(self._current_key)
        if widget is None or not getattr(widget, "follows_clock", False):
            return
        tick = getattr(widget, "tick", None)
        if callable(tick):
            tick()
            return
        refresh = getattr(widget, "refresh", None)
        if callable(refresh):
            refresh()

    # -- session -------------------------------------------------------------
    def _check_auto_logout(self) -> None:
        minutes = self.context.settings.settings.auto_logout_minutes
        if minutes <= 0:
            return
        if self.context.authentication.session_expired(minutes):
            self.context.authentication.logout("Session expired (auto sign-out)")
            self._force_logout("Your session timed out. Please sign in again.")

    def _confirm_logout(self) -> None:
        answer = QMessageBox.question(
            self,
            "Sign out",
            "Sign out of VardiaShift?\n\nAny unsaved form will be discarded.",
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
            QMessageBox.StandardButton.No,
        )
        if answer == QMessageBox.StandardButton.Yes:
            self.context.authentication.logout()
            self._force_logout("You have been signed out.")

    def _force_logout(self, message: str) -> None:
        # Belt and braces: the session must be dead when the shell closes, no
        # matter which path got us here.
        if self.context.authentication.is_signed_in():
            self.context.authentication.logout("Signed out")
        self.close()
        self.signed_out.emit(message)

    # -- updates -------------------------------------------------------------
    def start_startup_update_check(self) -> None:
        if not is_frozen():
            return
        if not self.context.settings.settings.update_check_on_start:
            return
        if self._update_check_worker is not None:
            return
        self._start_update_check()

    def _start_update_check(self) -> None:
        worker = UpdateCheckWorker(
            self.context.updates, QApplication.instance()
        )
        self._update_check_worker = worker
        worker.found.connect(self._on_startup_update_found)
        worker.failed.connect(self._on_startup_update_failed)
        worker.finished.connect(self._on_startup_update_finished)
        worker.start()

    def _on_startup_update_found(self, info) -> None:
        if info is None:
            return
        if not self._prompt_for_update(info):
            return
        self.show_page("settings")
        page = self.pages.get("settings")
        if page is not None:
            page.show_update(info)

    def _prompt_for_update(self, info) -> bool:
        box = QMessageBox(self)
        box.setWindowTitle("Update available")
        box.setIcon(QMessageBox.Icon.Information)
        box.setText(f"VardiaShift {info.version} is available.")
        box.setInformativeText(
            "Open Settings > Updates to review and install it."
        )
        open_button = box.addButton(
            "Open Updates", QMessageBox.ButtonRole.AcceptRole
        )
        box.addButton("Later", QMessageBox.ButtonRole.RejectRole)
        box.exec()
        return box.clickedButton() is open_button

    def _on_startup_update_failed(self, message: str) -> None:
        logging.getLogger("vardiashift.updates").info(
            "Startup update check failed: %s", message
        )

    def _on_startup_update_finished(self) -> None:
        worker, self._update_check_worker = self._update_check_worker, None
        if worker is not None:
            worker.deleteLater()

    def request_update_install(self, path: str) -> None:
        self.update_install_requested.emit(path)

    def closeEvent(self, event: QCloseEvent) -> None:  # noqa: N802
        # The admin shell is disposable now: the kiosk and the phone service
        # are owned by the Application and survive this window closing. Real
        # shutdown stops them together in `Application.shutdown`.
        settings = self._pages.get("settings")
        if settings is not None:
            stop = getattr(settings, "stop_update_workers", None)
            if callable(stop):
                stop()
        worker = self._update_check_worker
        if worker is not None and worker.isRunning():
            worker.wait(5000)
            if worker.isRunning():
                try:
                    worker.disconnect(self)
                except (TypeError, RuntimeError):
                    pass
                worker.finished.connect(worker.deleteLater)
            self._update_check_worker = None
        save_window_geometry(self, "main")
        event.accept()


__all__ = ["MainWindow", "NAV_ITEMS", "Sidebar"]