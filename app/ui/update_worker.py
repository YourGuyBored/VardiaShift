"""Background workers for update checks and verified downloads."""

from __future__ import annotations

import logging
import threading

from PySide6.QtCore import QThread, Signal

from app.services.update_service import UpdateCancelled, UpdateError

log = logging.getLogger("vardiashift.updates")


class UpdateCheckWorker(QThread):
    found = Signal(object)
    failed = Signal(str)

    def __init__(self, service, parent=None) -> None:
        super().__init__(parent)
        self.service = service

    def run(self) -> None:
        try:
            update = self.service.latest_update()
        except UpdateError as exc:
            self.failed.emit(str(exc))
            return
        except Exception:
            log.warning("Update check failed", exc_info=True)
            self.failed.emit("The update check failed.")
            return
        self.found.emit(update)


class UpdateDownloadWorker(QThread):
    progress = Signal(int, int)
    downloaded = Signal(str)
    failed = Signal(str)
    cancelled = Signal()

    def __init__(self, service, update, parent=None) -> None:
        super().__init__(parent)
        self.service = service
        self.update = update
        self._cancelled = threading.Event()

    def cancel(self) -> None:
        self._cancelled.set()

    def run(self) -> None:
        try:
            path = self.service.download_installer(
                self.update,
                progress=lambda done, total: self.progress.emit(done, total),
                cancelled=self._cancelled.is_set,
            )
        except UpdateCancelled:
            self.cancelled.emit()
            return
        except UpdateError as exc:
            self.failed.emit(str(exc))
            return
        except Exception:
            log.warning("Update download failed", exc_info=True)
            self.failed.emit("The download failed.")
            return
        self.downloaded.emit(str(path))
