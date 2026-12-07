"""Application context: the single composition root used by the UI.

Keeping construction in one place means services stay free of global state and
a future cloud-synchronisation layer can be added here without touching the
UI or the database repositories.
"""

from __future__ import annotations

from pathlib import Path

from app.constants import APP_NAME, APP_VERSION
from app.database.database import Database
from app.database.migrations import SCHEMA_VERSION, migrate
from app.database.repositories import Repositories
from app.models.admin import AdminSession, ROLE_ADMIN
from app.services.attendance_service import AttendanceService
from app.services.authentication_service import AuthenticationService
from app.services.backup_service import BackupService
from app.services.employee_service import EmployeeService
from app.services.leave_service import LeaveService
from app.services.qr_service import QRCodeManager
from app.services.report_service import ReportService
from app.services.settings_service import SettingsService
from app.services.shift_service import ShiftService
from app.services.update_service import UpdateService
from app.utils.paths import AppPaths, app_paths
from app.utils.time_utils import TimeUtils


class ApplicationContext:
    """Holds every long-lived object the UI needs."""

    def __init__(
        self,
        db_path: Path | str | None = None,
        paths: AppPaths | None = None,
    ) -> None:
        self.paths = paths or app_paths()
        self.paths.ensure()
        self.database = Database(db_path, self.paths)
        self.bootstrap()
        self.repositories = Repositories(self.database)

        self.settings = SettingsService(self.repositories)
        self.settings.seed_missing()

        self.authentication = AuthenticationService(self.repositories)
        self.employees = EmployeeService(self.repositories)
        self.shifts = ShiftService(self.repositories)
        self.leave = LeaveService(self.repositories)
        self.attendance = AttendanceService(self.repositories, self.settings)
        self.reports = ReportService(self.attendance, self.settings)
        self.backups = BackupService(
            self.database, self.repositories, self.settings, self.paths
        )
        self.updates = UpdateService(self.paths)
        self.qr = QRCodeManager(self.repositories, self.settings, self.paths)
        # Kiosk scan photos (opt-in): encoded by the UI, filed here.
        from app.services.photo_service import PhotoService

        self.photos = PhotoService(self.settings, self.paths)

        # Create the two shared attendance codes up front so the kiosk always
        # has something valid to look for.
        self.qr.ensure_action_token("time_in")
        self.qr.ensure_action_token("time_out")

        # Local-network phone check-in. Constructed but never started here;
        # the UI (or the auto-start setting) starts it explicitly.
        from app.phone.server import PhoneServer

        self.phone = PhoneServer(self)

    # -- lifecycle -----------------------------------------------------------
    def bootstrap(self) -> None:
        migrate(self.database)

    @property
    def needs_setup(self) -> bool:
        return not self.authentication.is_setup_complete()

    @property
    def schema_version(self) -> int:
        return SCHEMA_VERSION

    @property
    def version(self) -> str:
        return APP_VERSION

    @property
    def clock(self) -> TimeUtils:
        return self.settings.time_utils()

    @property
    def organization_name(self) -> str:
        return self.settings.settings.organization_name

    @property
    def display_title(self) -> str:
        return f"{self.settings.settings.app_name}  •  {APP_NAME} v{APP_VERSION}"

    def session(self) -> AdminSession | None:
        return self.authentication.session

    @property
    def current_username(self) -> str:
        """Username of the signed-in administrator (``"system"`` when signed out)."""
        return self.authentication.current_username

    @property
    def current_role(self) -> str:
        """Account type of the signed-in account (``"admin"`` when signed out)."""
        return self.authentication.session.role if self.authentication.session else ROLE_ADMIN

    def require_admin(self) -> str:
        session = self.authentication.require_change_rights()
        return session.username

    def shutdown(self) -> None:
        try:
            self.phone.stop()
        except Exception:  # pragma: no cover - shutdown must never raise
            pass
        try:
            self.database.close_all()
        except Exception:  # pragma: no cover - shutdown must never raise
            pass

    def maybe_autostart_phone(self) -> tuple[bool, str]:
        """Start the phone service if the settings ask for it. Never raises."""
        try:
            settings = self.settings.settings
            if settings.phone_enabled and settings.phone_auto_start:
                return self.phone.start(settings.phone_port)
        except Exception as exc:  # pragma: no cover - best effort
            return False, f"Phone service could not start: {exc}."
        return False, "Phone auto-start is off."


# Convenience factory used by main.py and the test-suite.
_context: ApplicationContext | None = None


def get_context() -> ApplicationContext:
    global _context
    if _context is None:
        _context = ApplicationContext()
        _context.bootstrap()
    return _context


def reset_context(context: ApplicationContext | None = None) -> None:
    """Replace the global context (used by tests)."""
    global _context
    if _context is not None and context is not _context:
        _context.shutdown()
    _context = context


__all__ = ["ApplicationContext", "get_context", "reset_context"]