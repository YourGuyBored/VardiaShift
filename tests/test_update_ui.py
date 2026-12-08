"""Update workers, Settings > Updates, and the startup update prompt."""

from __future__ import annotations

from app.services.update_service import UpdateCancelled, UpdateError, UpdateInfo


class FakeCheckService:
    def __init__(self, result=None, error=None):
        self.result = result
        self.error = error

    def latest_update(self):
        if self.error is not None:
            raise self.error
        return self.result


class FakeDownloadService:
    def __init__(self, result=None, error=None, progress=None):
        self.result = result
        self.error = error
        self.progress = progress

    def download_installer(self, update, progress=None, cancelled=None):
        if self.progress is not None:
            self.progress(1, 2)
        if progress is not None:
            progress(2, 2)
        if self.error is not None:
            raise self.error
        return self.result


def test_check_worker_emits_the_update(qt_app):
    from app.ui.update_worker import UpdateCheckWorker

    info = UpdateInfo(
        version="1.9.0", tag_name="v1.9.0", title="VardiaShift 1.9.0",
        notes="Notes", page_url="https://github.com/x", published_at="",
        installer=None, checksum=None,
    )
    worker = UpdateCheckWorker(FakeCheckService(info))
    found = []
    worker.found.connect(found.append)
    worker.start()
    assert worker.wait(3000)
    qt_app.processEvents()
    assert found == [info]
    worker.deleteLater()


def test_check_worker_emits_a_friendly_error(qt_app):
    from app.ui.update_worker import UpdateCheckWorker

    worker = UpdateCheckWorker(FakeCheckService(error=UpdateError("Offline.")))
    errors = []
    worker.failed.connect(errors.append)
    worker.start()
    assert worker.wait(3000)
    qt_app.processEvents()
    assert errors == ["Offline."]
    worker.deleteLater()


def test_download_worker_emits_progress_and_path(qt_app, tmp_path):
    from app.ui.update_worker import UpdateDownloadWorker

    destination = tmp_path / "setup.exe"
    worker = UpdateDownloadWorker(
        FakeDownloadService(result=destination),
        UpdateInfo("1.9.0", "v1.9.0", "t", "", "https://x", "", None, None),
    )
    progress = []
    paths = []
    worker.progress.connect(lambda done, total: progress.append((done, total)))
    worker.downloaded.connect(paths.append)
    worker.start()
    assert worker.wait(3000)
    qt_app.processEvents()
    assert progress == [(2, 2)]
    assert paths == [str(destination)]
    worker.deleteLater()


def test_download_worker_reports_cancellation(qt_app):
    from app.ui.update_worker import UpdateDownloadWorker

    worker = UpdateDownloadWorker(
        FakeDownloadService(error=UpdateCancelled("Download canceled.")),
        UpdateInfo("1.9.0", "v1.9.0", "t", "", "https://x", "", None, None),
    )
    cancelled = []
    worker.cancelled.connect(lambda: cancelled.append(True))
    worker.start()
    assert worker.wait(3000)
    qt_app.processEvents()
    assert cancelled == [True]
    worker.deleteLater()


def _info(version="1.9.0", page_url="https://github.com/YourGuyBored/VardiaShift/releases/tag/v1.9.0", installer=False):
    assets = None
    if installer:
        from app.services.update_service import (
            WINDOWS_CHECKSUM,
            WINDOWS_INSTALLER,
            ReleaseAsset,
        )

        assets = (
            ReleaseAsset(
                name=WINDOWS_INSTALLER,
                url="https://github.com/example/setup.exe",
                size=1234,
            ),
            ReleaseAsset(
                name=WINDOWS_CHECKSUM,
                url="https://github.com/example/setup.exe.sha256",
                size=90,
            ),
        )
    return UpdateInfo(
        version=version, tag_name=f"v{version}", title=f"VardiaShift {version}",
        notes="Split shifts and a smoother camera.",
        page_url=page_url, published_at="2026-12-07T10:00:00Z",
        installer=assets[0] if assets else None,
        checksum=assets[1] if assets else None,
    )


class FakeInstallService:
    current_version = "1.7.0"

    def __init__(self, update, installable=False):
        self.update = update
        self.installable = installable

    def latest_update(self):
        return self.update

    def supports_install(self):
        return self.installable


def test_updates_tab_shows_installed_version_and_setting(context, qt_app):
    from app.models.settings import GROUP_UPDATES
    from app.ui.settings import FIELD_WIDTH, SettingsPage, tab_label

    page = SettingsPage(context)
    labels = [page._tabs.tabText(i) for i in range(page._tabs.count())]
    assert tab_label(GROUP_UPDATES) in labels
    assert context.version in page._update_current_label.text()
    assert page._editors["update_check_on_start"].isChecked() is True
    assert page._editors["update_check_on_start"].maximumWidth() == FIELD_WIDTH
    page.deleteLater()


def test_show_update_renders_notes_and_selects_tab(context, qt_app):
    from app.models.settings import GROUP_UPDATES, GROUPS
    from app.ui.settings import SettingsPage

    page = SettingsPage(context)
    page.show_update(_info())
    assert page._tabs.currentIndex() == GROUPS.index(GROUP_UPDATES)
    assert "1.9.0" in page._update_status_label.text()
    assert "Split shifts" in page._update_notes.toPlainText()
    page.deleteLater()


def test_updates_tab_keeps_the_found_release_after_a_refresh(context, qt_app):
    from app.ui.settings import SettingsPage

    page = SettingsPage(context)
    page.show_update(_info())
    page.refresh()

    assert "1.9.0" in page._update_status_label.text()
    assert "Split shifts" in page._update_notes.toPlainText()
    page.deleteLater()


def test_updates_tab_shows_when_there_is_nothing_newer(context, qt_app):
    from app.ui.settings import SettingsPage

    page = SettingsPage(context)
    page._on_check_found(None)

    assert "up to date" in page._update_status_label.text()
    page.deleteLater()


def test_updates_tab_reports_an_unreachable_github(context, qt_app):
    from app.ui.settings import SettingsPage

    page = SettingsPage(context)
    page._on_check_failed("Could not reach GitHub.")

    assert page._update_status_label.text() == "Could not reach GitHub."
    page.deleteLater()


def test_installable_build_enables_the_install_action(context, qt_app):
    from app.ui.settings import SettingsPage

    context.updates = FakeInstallService(_info(installer=True), installable=True)
    page = SettingsPage(context)
    page.show_update(_info(installer=True))

    assert page._update_install_button.isEnabled() is True
    assert page._update_install_button.text() == "Download and install"
    page.deleteLater()


def test_non_installable_install_action_opens_the_release_page(
    context, qt_app, monkeypatch
):
    from PySide6.QtGui import QDesktopServices

    from app.ui.settings import SettingsPage

    context.updates = FakeInstallService(_info())
    opened = []
    monkeypatch.setattr(
        QDesktopServices, "openUrl", lambda url: opened.append(url.toString())
    )
    page = SettingsPage(context)
    page.show_update(_info())

    page.download_and_install()

    assert opened == [_info().page_url]
    page.deleteLater()


def test_stopping_the_page_cancels_and_deletes_update_workers(
    context, qt_app, monkeypatch
):
    from app.ui.settings import SettingsPage

    class FakeWorker:
        def __init__(self):
            self.cancelled = False
            self.deleted = False

        def cancel(self):
            self.cancelled = True

        def isRunning(self):
            return False

        def deleteLater(self):
            self.deleted = True

    page = SettingsPage(context)
    worker = FakeWorker()
    page._download_worker = worker

    page.stop_update_workers()

    assert worker.cancelled is True
    assert worker.deleted is True
    assert page._download_worker is None
    page.deleteLater()


def test_non_installable_build_opens_the_release_page(
    context, qt_app, monkeypatch
):
    from PySide6.QtGui import QDesktopServices

    from app.ui.settings import SettingsPage

    context.updates = FakeInstallService(_info())
    opened = []
    monkeypatch.setattr(QDesktopServices, "openUrl", lambda url: opened.append(url.toString()))

    page = SettingsPage(context)
    page.show_update(_info())
    page._update_release_button.click()

    assert opened == ["https://github.com/YourGuyBored/VardiaShift/releases/tag/v1.9.0"]
    page.deleteLater()


def test_startup_check_is_skipped_when_the_setting_is_off(
    context, qt_app, session, monkeypatch
):
    import app.ui.main_window as main_window_module
    from app.ui.main_window import MainWindow

    monkeypatch.setattr(main_window_module, "is_frozen", lambda: True)
    context.settings.set("update_check_on_start", False, "admin")
    window = MainWindow(context)
    started = []
    monkeypatch.setattr(window, "_start_update_check", lambda: started.append(True))
    window.start_startup_update_check()
    assert started == []
    window.close()
    window.deleteLater()


def test_startup_prompt_opens_the_updates_tab(
    context, qt_app, session, monkeypatch
):
    from app.main import build_pages
    from app.models.settings import GROUP_UPDATES, GROUPS
    from app.ui.main_window import MainWindow

    window = MainWindow(context)
    build_pages(window, context)
    monkeypatch.setattr(window, "_prompt_for_update", lambda info: True)
    window._on_startup_update_found(_info())
    assert window._current_key == "settings"
    page = window.pages["settings"]
    assert page._tabs.currentIndex() == GROUPS.index(GROUP_UPDATES)
    window.close()
    window.deleteLater()


def test_startup_prompt_later_does_not_open_settings(
    context, qt_app, session, monkeypatch
):
    from app.main import build_pages
    from app.ui.main_window import MainWindow

    window = MainWindow(context)
    build_pages(window, context)
    monkeypatch.setattr(window, "_prompt_for_update", lambda info: False)
    opened = []
    window.show_page = lambda key: opened.append(key)

    window._on_startup_update_found(_info())

    assert opened == []
    window.close()
    window.deleteLater()


def test_application_runs_the_startup_check_once(context, monkeypatch):
    from types import SimpleNamespace

    from app.main import Application

    app = Application(context)
    calls = []
    app.window = SimpleNamespace(start_startup_update_check=lambda: calls.append(True))
    app._start_startup_update_check()
    app._start_startup_update_check()
    assert calls == [True]


def test_application_install_creates_backup_and_shuts_down(
    context, qt_app, session, monkeypatch, tmp_path
):
    from app.main import Application

    app = Application(context)
    path = tmp_path / "setup.exe"
    calls = []
    monkeypatch.setattr(
        context.backups, "create_backup",
        lambda admin_username="system", label="": calls.append(("backup", label)) or path,
    )
    monkeypatch.setattr(
        context.updates, "install",
        lambda installer: calls.append(("install", str(installer))),
    )
    monkeypatch.setattr(app, "shutdown", lambda: calls.append(("shutdown", None)))

    app._install_update(str(path))

    assert calls == [
        ("backup", "pre-update"),
        ("install", str(path)),
        ("shutdown", None),
    ]


def test_failed_backup_requires_an_explicit_choice(
    context, qt_app, session, monkeypatch, tmp_path
):
    from PySide6.QtWidgets import QMessageBox

    from app.main import Application
    from app.services.backup_service import BackupError

    app = Application(context)
    calls = []
    monkeypatch.setattr(
        context.backups, "create_backup",
        lambda **kwargs: (_ for _ in ()).throw(BackupError("disk full")),
    )
    monkeypatch.setattr(
        context.updates, "install",
        lambda installer: calls.append("install"),
    )
    monkeypatch.setattr(app, "shutdown", lambda: calls.append("shutdown"))
    monkeypatch.setattr(
        QMessageBox,
        "question",
        staticmethod(lambda *args, **kwargs: QMessageBox.StandardButton.No),
    )

    app._install_update(str(tmp_path / "setup.exe"))

    assert calls == []


def test_failed_backup_can_be_overridden(
    context, qt_app, session, monkeypatch, tmp_path
):
    from PySide6.QtWidgets import QMessageBox

    from app.main import Application
    from app.services.backup_service import BackupError

    app = Application(context)
    calls = []
    monkeypatch.setattr(
        context.backups, "create_backup",
        lambda **kwargs: (_ for _ in ()).throw(BackupError("disk full")),
    )
    monkeypatch.setattr(
        context.updates, "install",
        lambda installer: calls.append(("install", str(installer))),
    )
    monkeypatch.setattr(app, "shutdown", lambda: calls.append(("shutdown", None)))
    monkeypatch.setattr(
        QMessageBox,
        "question",
        staticmethod(lambda *args, **kwargs: QMessageBox.StandardButton.Yes),
    )

    app._install_update(str(tmp_path / "setup.exe"))

    assert calls == [
        ("install", str(tmp_path / "setup.exe")),
        ("shutdown", None),
    ]


def test_application_shutdown_stops_update_workers(context, qt_app):
    import time

    from PySide6.QtCore import QThread

    from app.main import Application

    class SlowWorker(QThread):
        finished_work = False

        def run(self):
            time.sleep(0.15)
            self.finished_work = True

    app = Application(context)
    app.qt_app = qt_app
    worker = SlowWorker(qt_app)
    worker.start()

    app._stop_update_workers()

    assert worker.finished_work is True
    worker.deleteLater()
