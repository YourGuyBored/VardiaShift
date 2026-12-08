"""GitHub release checks, verified downloads, and installer launch."""

from __future__ import annotations

import hashlib
import json
import re
import subprocess
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable
from urllib.error import HTTPError, URLError
from urllib.request import Request, urlopen

from app.constants import APP_VERSION
from app.utils.paths import AppPaths, is_frozen

UPDATE_REPOSITORY = "YourGuyBored/VardiaShift"
LATEST_RELEASE_URL = f"https://api.github.com/repos/{UPDATE_REPOSITORY}/releases/latest"
RELEASES_PAGE_URL = f"https://github.com/{UPDATE_REPOSITORY}/releases/latest"
WINDOWS_INSTALLER = "VardiaShift-Setup-Windows-x64.exe"
WINDOWS_CHECKSUM = f"{WINDOWS_INSTALLER}.sha256"
USER_AGENT = f"VardiaShift/{APP_VERSION}"
METADATA_TIMEOUT = 15
DOWNLOAD_TIMEOUT = 60
CHUNK_SIZE = 64 * 1024
MAX_DOWNLOAD_BYTES = 512 * 1024 * 1024

# ``subprocess`` only exposes these on Windows, so the numeric values keep the
# launch code importable on Linux while still detaching the installer on
# Windows. Detaching lets the installer survive the app quitting.
_DETACHED_PROCESS = getattr(subprocess, "DETACHED_PROCESS", 0x00000008)
_CREATE_NEW_PROCESS_GROUP = getattr(
    subprocess, "CREATE_NEW_PROCESS_GROUP", 0x00000200
)

_VERSION_RE = re.compile(r"^v?(\d+(?:\.\d+)*)$")


class UpdateError(RuntimeError):
    """A short message the UI can show without exposing a traceback."""


class UpdateCancelled(UpdateError):
    """The user canceled a download."""


@dataclass(frozen=True)
class ReleaseAsset:
    name: str
    url: str
    size: int


@dataclass(frozen=True)
class UpdateInfo:
    version: str
    tag_name: str
    title: str
    notes: str
    page_url: str
    published_at: str
    installer: ReleaseAsset | None
    checksum: ReleaseAsset | None


def parse_version(text: str) -> tuple[int, ...] | None:
    match = _VERSION_RE.match(str(text).strip())
    if not match:
        return None
    return tuple(int(part) for part in match.group(1).split("."))


def is_newer(candidate: str, current: str) -> bool:
    left = parse_version(candidate)
    right = parse_version(current)
    if left is None or right is None:
        return False
    width = max(len(left), len(right))
    return left + (0,) * (width - len(left)) > right + (0,) * (width - len(right))


class UpdateService:
    def __init__(
        self,
        paths: AppPaths,
        current_version: str = APP_VERSION,
        opener: Callable[..., Any] | None = None,
    ) -> None:
        self.paths = paths
        self.current_version = current_version
        self._opener = opener or urlopen

    def supports_install(self) -> bool:
        return sys.platform.startswith("win") and is_frozen()

    def install(self, installer: Path) -> None:
        if not self.supports_install():
            raise UpdateError("Install is available in the packaged Windows app.")
        if not installer.is_file():
            raise UpdateError("The downloaded installer is missing.")
        try:
            creationflags = 0
            if sys.platform.startswith("win"):
                creationflags = _DETACHED_PROCESS | _CREATE_NEW_PROCESS_GROUP
            subprocess.Popen(
                [
                    str(installer),
                    "/CLOSEAPPLICATIONS",
                    "/RESTARTAPPLICATIONS",
                ],
                close_fds=True,
                creationflags=creationflags,
            )
        except OSError as exc:
            raise UpdateError("The installer could not be opened.") from exc

    def _open(self, url: str, *, accept: str, timeout: int = METADATA_TIMEOUT):
        request = Request(
            url,
            headers={"Accept": accept, "User-Agent": USER_AGENT},
        )
        return self._opener(request, timeout=timeout)

    @staticmethod
    def _asset(assets: list[dict[str, Any]], name: str) -> ReleaseAsset | None:
        for item in assets:
            if not isinstance(item, dict):
                continue
            if item.get("name") != name:
                continue
            url = str(item.get("browser_download_url") or "")
            if not url.startswith("https://"):
                raise UpdateError("The release asset URL is not HTTPS.")
            return ReleaseAsset(name=name, url=url, size=int(item.get("size") or 0))
        return None

    def latest_update(self) -> UpdateInfo | None:
        try:
            with self._open(
                LATEST_RELEASE_URL, accept="application/vnd.github+json"
            ) as response:
                payload = json.loads(response.read().decode("utf-8"))
        except HTTPError as exc:
            if exc.code in (403, 429):
                raise UpdateError(
                    "GitHub is limiting update checks. Try again later."
                ) from exc
            raise UpdateError(
                "Could not read the release information from GitHub."
            ) from exc
        except (URLError, TimeoutError, OSError) as exc:
            raise UpdateError(
                "Could not reach GitHub. Check your internet connection."
            ) from exc
        except (json.JSONDecodeError, UnicodeDecodeError) as exc:
            raise UpdateError("The release information could not be read.") from exc

        if not isinstance(payload, dict):
            raise UpdateError("The release information could not be read.")
        if payload.get("draft") or payload.get("prerelease"):
            return None

        tag_name = str(payload.get("tag_name") or "")
        version = parse_version(tag_name)
        if version is None:
            raise UpdateError("The release version could not be read.")
        if not is_newer(tag_name, self.current_version):
            return None

        page_url = str(payload.get("html_url") or "")
        if not page_url.startswith("https://"):
            raise UpdateError("The release page link is not HTTPS.")

        assets = payload.get("assets") or []
        if not isinstance(assets, list):
            raise UpdateError("The release information could not be read.")

        return UpdateInfo(
            version=".".join(str(part) for part in version),
            tag_name=tag_name,
            title=str(payload.get("name") or tag_name),
            notes=str(payload.get("body") or ""),
            page_url=page_url,
            published_at=str(payload.get("published_at") or ""),
            installer=self._asset(assets, WINDOWS_INSTALLER),
            checksum=self._asset(assets, WINDOWS_CHECKSUM),
        )

    def _read_checksum(self, checksum: ReleaseAsset) -> str:
        try:
            with self._open(
                checksum.url,
                accept="application/octet-stream",
                timeout=DOWNLOAD_TIMEOUT,
            ) as response:
                if not response.geturl().startswith("https://"):
                    raise UpdateError("The checksum URL is not HTTPS.")
                text = response.read(4096).decode("utf-8", "replace")
        except (URLError, TimeoutError, OSError) as exc:
            raise UpdateError(
                "Could not download the update checksum. Try again."
            ) from exc
        match = re.search(r"\b([0-9a-fA-F]{64})\b", text)
        if not match:
            raise UpdateError("The update checksum could not be read.")
        return match.group(1).lower()

    def download_installer(
        self,
        update: UpdateInfo,
        progress: Callable[[int, int], None] | None = None,
        cancelled: Callable[[], bool] | None = None,
    ) -> Path:
        if update.installer is None:
            raise UpdateError("This release has no Windows installer.")
        if update.checksum is None:
            raise UpdateError("This release cannot be verified automatically.")

        expected = self._read_checksum(update.checksum)
        destination = self.paths.updates_dir / WINDOWS_INSTALLER
        partial = destination.with_suffix(destination.suffix + ".part")
        destination.unlink(missing_ok=True)
        partial.unlink(missing_ok=True)

        total = max(0, update.installer.size)
        done = 0
        digest = hashlib.sha256()

        try:
            with self._open(
                update.installer.url,
                accept="application/octet-stream",
                timeout=DOWNLOAD_TIMEOUT,
            ) as response:
                if not response.geturl().startswith("https://"):
                    raise UpdateError("The download URL is not HTTPS.")
                header = response.headers.get("Content-Length")
                if total <= 0 and header:
                    try:
                        total = int(header)
                    except ValueError:
                        total = 0
                with partial.open("wb") as handle:
                    while True:
                        if cancelled is not None and cancelled():
                            raise UpdateCancelled("Download canceled.")
                        chunk = response.read(CHUNK_SIZE)
                        if not chunk:
                            break
                        done += len(chunk)
                        if done > MAX_DOWNLOAD_BYTES:
                            raise UpdateError("The download is too large.")
                        if total > 0 and done > total:
                            raise UpdateError("The download size did not match.")
                        digest.update(chunk)
                        handle.write(chunk)
                        if progress is not None:
                            progress(done, total)
            if total > 0 and done != total:
                raise UpdateError("The download size did not match.")
            if digest.hexdigest() != expected:
                raise UpdateError(
                    "The download did not match its checksum. Nothing was installed."
                )
            partial.replace(destination)
            return destination
        except Exception:
            partial.unlink(missing_ok=True)
            destination.unlink(missing_ok=True)
            raise
