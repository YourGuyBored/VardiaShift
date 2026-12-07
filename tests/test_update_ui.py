"""Update workers, Settings > Updates, and the startup update prompt."""

from __future__ import annotations

from pathlib import Path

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
