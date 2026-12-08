"""Application entry point: wires the context, the windows and the page stack."""

from __future__ import annotations

import logging
import os
import sys
import traceback
from pathlib import Path

from app.constants import APP_NAME, APP_VERSION, APP_TAGLINE
from app.context import ApplicationContext, get_context, reset_context

LOG_FILE_NAME = "vardiashift.log"

#: Must match the file installed by installer/linux/install.sh, so a Linux
#: desktop can associate this window with its menu entry.
DESKTOP_FILE_NAME = "vardiashift.desktop"


def _configure_logging(paths) -> None:
    """Write a rotating log next to the database so support can diagnose issues."""
    try:
        paths.ensure()
        logging.basicConfig(
            level=logging.INFO,
            format="%(asctime)s %(levelname)-7s %(name)s: %(message)s",
            handlers=[
                logging.StreamHandler(sys.stderr),
                logging.FileHandler(paths.logs_dir / LOG_FILE_NAME, encoding="utf-8"),
            ],
        )
    except Exception:  # pragma: no cover - logging must never block start-up
        logging.basicConfig(level=logging.INFO)


def _excepthook(exc_type, exc_value, exc_tb) -> None:  # pragma: no cover
    logging.getLogger("vardiashift").error(
        "Unhandled exception", exc_info=(exc_type, exc_value, exc_tb)
    )
    try:
        from PySide6.QtWidgets import QApplication, QMessageBox

        if QApplication.instance() is not None:
            QMessageBox.critical(
                None,
                f"{APP_NAME} - unexpected error",
                "Something went wrong.\n\n"
                f"{exc_type.__name__}: {exc_value}\n\n"
                f"Details were written to:\n{_log_path()}",
            )
    except Exception:
        pass


def _log_path() -> str:
    from app.utils.paths import app_paths

    return str(app_paths().logs_dir / LOG_FILE_NAME)


class _PageRegistry:
    """Read-only page map that builds a page the first time it is looked up.

    ``build_pages`` used to return a plain dict because every page already
    existed. Pages are lazy now, so this keeps the old ``pages[key]`` access
    working while still building only what somebody asks for.
    """

    def __init__(self, window, keys: tuple[str, ...]) -> None:
        self._window = window
        self._keys = keys

    def __getitem__(self, key: str):
        if key not in self._keys:
            raise KeyError(key)
        page = self._window.ensure_page(key)
        if page is None:
            raise KeyError(key)
        return page

    def __iter__(self):
        return iter(self._keys)

    def __len__(self) -> int:
        return len(self._keys)

    def __contains__(self, key: object) -> bool:
        return key in self._keys

    def keys(self) -> list[str]:
        return list(self._keys)

    def values(self) -> list:
        return [self[key] for key in self._keys]

    def items(self) -> list[tuple[str, object]]:
        return [(key, self[key]) for key in self._keys]


#: Admin pages that are built on first visit. The page modules are imported
#: by name inside ``page_factory``, so PyInstaller cannot find them by
#: scanning imports. VardiaShift.spec lists them as hidden imports, and
#: tests/test_packaging.py keeps the two lists in step.
LAZY_PAGE_FACTORIES = (
    ("shifts", "app.ui.shifts_view", "ShiftsPage"),
    ("attendance", "app.ui.attendance_view", "AttendancePage"),
    ("qr", "app.ui.qr_management", "QRManagementPage"),
    ("reports", "app.ui.reports", "ReportsPage"),
    ("settings", "app.ui.settings", "SettingsPage"),
    ("admin", "app.ui.admin_account", "AdminAccountPage"),
)

#: Every module the packaged app has to bundle for a lazy page to open.
LAZY_PAGE_MODULES = (
    "app.ui.employee_management",
    *(module for _key, module, _class in LAZY_PAGE_FACTORIES),
)


def build_pages(window, context) -> _PageRegistry:
    """Build the dashboard now, then load each other page when first opened.

    Constructing all eight pages after sign-in meant the employee list,
    attendance history, reports and settings all queried the database before
    the dashboard was on screen. On a full roster that was a couple of
    seconds of a blank window for pages the administrator may never visit.
    The dashboard stays eager because it is the first page shown; the rest
    are factories on the window.
    """
    from app.ui.dashboard import DashboardPage

    window.register("dashboard", DashboardPage(context))

    def employees_page():
        from app.ui.employee_management import EmployeePage

        page = EmployeePage(context)
        # "View Attendance" jumps to that employee's history. Attendance may
        # not have been built yet, so build and show it on the way through.
        page.open_attendance.connect(
            lambda employee_id: _open_attendance(window, employee_id)
        )
        return page

    def page_factory(module_name: str, class_name: str):
        def build():
            module = __import__(module_name, fromlist=[class_name])
            return getattr(module, class_name)(context)

        return build

    window.register_factory("employees", employees_page)
    for key, module_name, class_name in LAZY_PAGE_FACTORIES:
        window.register_factory(key, page_factory(module_name, class_name))

    window.show_page("dashboard")
    return _PageRegistry(
        window,
        ("dashboard", "employees", "shifts", "attendance", "qr", "reports", "settings", "admin"),
    )


def _open_attendance(window, employee_id: int) -> None:
    """Show the Attendance page and select one employee's history."""
    if window.ensure_page("attendance") is None:
        return
    window.show_page("attendance")
    attendance = window.pages.get("attendance")
    if attendance is not None:
        attendance.select_employee(employee_id)


class Application:
    """State machine: setup -> login -> main window -> login -> ..."""

    def __init__(self, context: ApplicationContext | None = None) -> None:
        self.context = context or get_context()
        self.qt_app = None
        self.window = None
        self._pages = None
        self._login = None
        self._setup = None
        self._pending_notice = ""
        self._kiosk = None
        self._startup_update_check_started = False
        self._shutting_down = False

    # -- Qt ------------------------------------------------------------------
    def create_qt_app(self):
        from PySide6.QtWidgets import QApplication

        existing = QApplication.instance()
        if existing is not None:
            self.qt_app = existing
        else:
            self._declare_windows_app_id()
            self.qt_app = QApplication(sys.argv)
            self.qt_app.setApplicationVersion(APP_VERSION)
            self.qt_app.setOrganizationName(APP_NAME)
            # Lets a desktop match this window to vardiashift.desktop, so the
            # taskbar shows the installed icon rather than a generic one.
            self.qt_app.setDesktopFileName(DESKTOP_FILE_NAME)
        from PySide6.QtGui import QIcon

        from app.ui.theme import apply_accent
        from app.utils.paths import resource_path

        apply_accent(self.qt_app, self.context.settings.settings.accent)
        icon_path = resource_path("assets/icon.png")
        if icon_path.is_file():
            self.qt_app.setWindowIcon(QIcon(str(icon_path)))
            self._app_icon = icon_path
        return self.qt_app

    @staticmethod
    def _declare_windows_app_id() -> None:
        """Give Windows a stable AppUserModelID before any window exists.

        Without it the taskbar groups VardiaShift under python.exe and shows
        Python's icon, because the ID is read when the first window is created.
        """
        if os.name != "nt":
            return
        try:
            import ctypes

            ctypes.windll.shell32.SetCurrentProcessExplicitAppUserModelID(
                "VardiaShift.Desktop"
            )
        except Exception:
            # A missing icon grouping is not worth refusing to start over.
            logging.getLogger("vardiashift").debug(
                "Could not set the Windows AppUserModelID", exc_info=True
            )

    def _apply_window_icon(self, window) -> None:
        """Set the icon on a window, not just on the application.

        A window with no icon of its own falls back to the desktop's guess,
        which on Linux is the generic Python icon and on Windows is nothing at
        all until the taskbar has a matching AppUserModelID.
        """
        from PySide6.QtGui import QIcon

        icon_path = getattr(self, "_app_icon", None)
        if icon_path is None:
            return
        icon = QIcon(str(icon_path))
        window.setWindowIcon(icon)
        if os.name == "nt":
            self._pin_windows_taskbar_icon(window, icon)

    @staticmethod
    def _pin_windows_taskbar_icon(window, icon) -> None:
        """Hand the icon to the Windows taskbar for this window handle.

        Qt sets the icon on the window but not on the taskbar button, which is
        why a PyInstaller app can show the right icon in its title bar and the
        wrong one in the taskbar. Windows wants the handle, so the window has to
        be native before this can run.
        """
        try:
            import ctypes

            handle = int(window.winId())
            ctypes.windll.user32.SendMessageW(handle, 0x0080, 0, 0)  # WM_SETICON
            ctypes.windll.user32.SendMessageW(handle, 0x0080, 1, 0)
        except Exception:
            logging.getLogger("vardiashift").debug(
                "Could not pin the Windows taskbar icon", exc_info=True
            )

    # -- kiosk ---------------------------------------------------------------
    @property
    def kiosk(self):
        """The running kiosk window, or ``None``.

        Owned here rather than by the admin window so signing out leaves
        scanning running.
        """
        return self._kiosk

    def open_kiosk(self) -> None:
        from app.ui.attendance_kiosk import KioskWindow

        if self._kiosk is None:
            self._kiosk = KioskWindow(self.context)
            self._kiosk.finished.connect(self._on_kiosk_finished)
        self._kiosk.show_kiosk()
        if self.window is not None:
            self._pre_kiosk_minimized = (
                self.window.isMaximized() or self.window.isFullScreen()
            )
            self.window.showMinimized()

    def _on_kiosk_finished(self) -> None:
        # Guard against re-entrancy: closing the kiosk emits `finished`,
        # which would otherwise recurse into this slot.
        kiosk, self._kiosk = self._kiosk, None
        if kiosk is not None:
            try:
                kiosk.finished.disconnect(self._on_kiosk_finished)
            except (TypeError, RuntimeError):
                pass
            kiosk.force_close()
            kiosk.deleteLater()
        if self.window is not None:
            if getattr(self, "_pre_kiosk_minimized", False):
                self.window.showMaximized()
            else:
                self.window.showNormal()
            self.window.raise_()
            self.window.activateWindow()

    def close_kiosk(self) -> None:
        """Drop the kiosk without touching any other window."""
        kiosk, self._kiosk = self._kiosk, None
        if kiosk is None:
            return
        try:
            kiosk.finished.disconnect(self._on_kiosk_finished)
        except (TypeError, RuntimeError):
            pass
        try:
            kiosk.force_close()
            kiosk.deleteLater()
        except RuntimeError:
            pass  # C++ object already gone

    # -- flow ----------------------------------------------------------------
    def start(self) -> int:
        self.create_qt_app()
        self.context.maybe_autostart_phone()
        if self.context.needs_setup:
            self._show_setup()
        else:
            self._show_login()
        return self.qt_app.exec()

    def _show_setup(self) -> None:
        from app.ui.setup_window import SetupWindow

        if self._setup is None:
            self._setup = SetupWindow(
                data_directory=str(self.context.paths.root),
                version=APP_VERSION,
            )
            self._setup.account_created.connect(self._create_first_admin)
            self._apply_window_icon(self._setup)
        self._setup.show()
        self._setup.raise_()
        self._setup.activateWindow()

    def _create_first_admin(self, username: str, password: str, full_name: str) -> None:
        try:
            self.context.authentication.create_first_admin(
                username, password, password, full_name
            )
            # The freshly created administrator is signed in immediately, so
            # first launch lands on the dashboard - no extra sign-in step.
            self.context.authentication.authenticate(username, password)
        except Exception as exc:
            from PySide6.QtWidgets import QMessageBox

            if self._setup is not None:
                self._setup._create_button.setEnabled(True)
                self._setup._show_error(getattr(exc, "message", str(exc)))
            QMessageBox.critical(None, "Setup failed", getattr(exc, "message", str(exc)))
            return
        if self._setup is not None:
            self._apply_setup_choices(self._setup.organisation_type, self._setup.clock_in_mode)
            self._setup.close()
            self._setup = None
        self._show_main_window(welcome=True)

    def _apply_setup_choices(self, organisation_type: str, clock_in_mode: str) -> None:
        from app.services.presets import apply_clock_in_mode, apply_organisation_type

        username = self.context.authentication.current_username or "admin"
        try:
            apply_organisation_type(self.context.settings, organisation_type, username)
            apply_clock_in_mode(self.context.settings, clock_in_mode, username)
        except Exception:
            logging.getLogger("vardiashift").warning(
                "Could not apply the setup choices", exc_info=True
            )

    def _show_login(self) -> None:
        from app.ui.login_window import LoginWindow

        if self._login is None:
            self._login = LoginWindow(
                organization=self.context.organization_name, version=APP_VERSION
            )
            self._login.authenticated.connect(self._authenticate)
            self._apply_window_icon(self._login)
        if self._pending_notice:
            from PySide6.QtWidgets import QMessageBox

            QMessageBox.information(self._login, APP_NAME, self._pending_notice)
            self._pending_notice = ""
        self._login.show()
        self._login.raise_()
        self._login.activateWindow()

    def _authenticate(self, username: str, password: str) -> None:
        try:
            self.context.authentication.authenticate(username, password)
        except Exception as exc:
            message = getattr(exc, "message", str(exc))
            if self._login is not None:
                self._login.reset()
                self._login._show_error(message)
            return
        if self._login is not None:
            self._login.close()
            self._login = None
        self._show_main_window()

    def _show_main_window(self, welcome: bool = False) -> None:
        from app.ui.main_window import MainWindow

        if self.window is None:
            self.window = MainWindow(self.context)
            self._apply_window_icon(self.window)
            self.window.sidebar.open_kiosk.connect(self.open_kiosk)
            self._pages = build_pages(self.window, self.context)
            self.window.signed_out.connect(self._on_signed_out)
            self.window.update_install_requested.connect(self._install_update)
            # Remembered size/position, re-clamped to this screen. Only
            # restore a maximized window when it was already up last time,
            # so a fresh install never opens maximized by surprise.
            from app.ui.window_sizing import restore_window_geometry, was_visible_last_time

            restore_window_geometry(self.window, "main")
            if was_visible_last_time("main"):
                self.window.showMaximized()
        self.window.sidebar.set_user(
            self.context.authentication.current_admin.display_name
            if self.context.authentication.current_admin
            else "admin",
            self.context.organization_name,
        )
        self.window.show()
        self.window.raise_()
        self.window.activateWindow()
        if welcome:
            self._show_welcome()
        self._start_startup_update_check()

    def _start_startup_update_check(self) -> None:
        if self._startup_update_check_started:
            return
        self._startup_update_check_started = True
        if self.window is not None:
            self.window.start_startup_update_check()

    def _install_update(self, path: str) -> None:
        from PySide6.QtWidgets import QMessageBox

        from app.services.backup_service import BackupError
        from app.services.update_service import UpdateError

        try:
            self.context.backups.create_backup(
                admin_username=self.context.current_username,
                label="pre-update",
            )
        except BackupError as exc:
            answer = QMessageBox.question(
                self.window,
                "Backup failed",
                f"{exc}\n\nContinue with the update anyway?",
                QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
                QMessageBox.StandardButton.No,
            )
            if answer != QMessageBox.StandardButton.Yes:
                return

        try:
            self.context.updates.install(Path(path))
        except UpdateError as exc:
            QMessageBox.warning(self.window, "Install update", str(exc))
            return

        self.shutdown()

    def _show_welcome(self) -> None:
        from PySide6.QtWidgets import QMessageBox

        stats = self.context.employees.stats()
        if stats.total == 0:
            QMessageBox.information(
                self.window,
                f"Welcome to {APP_NAME}",
                "Your administrator account is ready.\n\n"
                "Next steps:\n"
                "  1. Add your employees on the Employees page.\n"
                "  2. Set the weekly work goal in Settings.\n"
                "  3. Print the QR codes from the QR Codes page.\n"
                "  4. Open the Attendance Kiosk for employees to scan.",
            )

    def _on_signed_out(self, message: str) -> None:
        self.window = None
        self._pages = None
        self._pending_notice = message
        self._show_login()

    def _stop_update_workers(self) -> None:
        """Let update threads finish before the Qt application is destroyed."""
        if self.qt_app is None:
            return
        try:
            from PySide6.QtCore import QThread

            workers = self.qt_app.findChildren(QThread)
        except Exception:
            return
        for worker in workers:
            cancel = getattr(worker, "cancel", None)
            if callable(cancel):
                cancel()
            try:
                worker.wait(65_000)
            except Exception:
                logging.getLogger("vardiashift.updates").debug(
                    "An update worker did not stop cleanly", exc_info=True
                )

    def shutdown(self) -> None:
        # The one place that stops everything: the kiosk and the phone run
        # without an admin session, so only a real quit may end them.
        if self._shutting_down:
            return
        self._shutting_down = True
        self._stop_update_workers()
        try:
            self.close_kiosk()
        except Exception:
            logging.getLogger("vardiashift").debug(
                "Kiosk would not close on shutdown", exc_info=True
            )
        try:
            self.context.phone.stop()
        except Exception:
            logging.getLogger("vardiashift").debug(
                "Phone service would not stop on shutdown", exc_info=True
            )
        try:
            if self.qt_app is not None:
                self.qt_app.quit()
        finally:
            self.context.shutdown()


def main(argv: list[str] | None = None) -> int:
    """Program entry point used by ``run.py`` and the packaged executable."""
    argv = list(argv if argv is not None else sys.argv)

    from app.utils.paths import app_paths

    paths = app_paths()
    _configure_logging(paths)

    logging.getLogger("vardiashift").info(
        "%s %s starting (frozen=%s, data=%s)",
        APP_NAME,
        APP_VERSION,
        getattr(sys, "frozen", False),
        paths.root,
    )

    if "--reset-demo" in argv:  # pragma: no cover - developer convenience
        import shutil

        if paths.database_file.exists():
            shutil.rmtree(paths.root)
            logging.getLogger("vardiashift").info("Demo data cleared")

    sys.excepthook = _excepthook

    context = ApplicationContext()
    reset_context(context)
    application = Application(context)
    try:
        return application.start()
    finally:
        application.shutdown()


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main())