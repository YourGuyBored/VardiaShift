"""GitHub release checks, verified downloads, and installer launch."""

from __future__ import annotations

import json
import logging
import re
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable
from urllib.error import HTTPError, URLError
from urllib.request import Request, urlopen

from app.constants import APP_VERSION
from app.utils.paths import AppPaths

log = logging.getLogger("vardiashift.updates")

UPDATE_REPOSITORY = "YourGuyBored/VardiaShift"
LATEST_RELEASE_URL = f"https://api.github.com/repos/{UPDATE_REPOSITORY}/releases/latest"
RELEASES_PAGE_URL = f"https://github.com/{UPDATE_REPOSITORY}/releases/latest"
WINDOWS_INSTALLER = "VardiaShift-Setup-Windows-x64.exe"
WINDOWS_CHECKSUM = f"{WINDOWS_INSTALLER}.sha256"
USER_AGENT = f"VardiaShift/{APP_VERSION}"
METADATA_TIMEOUT = 15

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
