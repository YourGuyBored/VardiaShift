# In-app updates implementation plan

> **For the implementing agent:** REQUIRED SUB-SKILL: Use `executing-plans` to implement this plan task by task.

**Goal:** Let a packaged Windows copy of VardiaShift check GitHub Releases, download the exact installer over HTTPS, verify its SHA-256 checksum, create a database backup, launch the normal Inno Setup installer, close cleanly, and let the installer relaunch the app.

**Architecture:** A pure-Python `UpdateService` handles GitHub metadata, version comparison, asset selection, download, checksum verification, and installer launch. Two `QThread` workers keep network work off the GUI thread. A new Settings > Updates tab owns manual checks, progress, release notes, and the install action. `MainWindow` runs the single startup check and prompts once; `Application` owns the actual backup, install request, and shutdown.

**Tech Stack:** Python 3.12, PySide6, `urllib.request`, `hashlib`, `subprocess`, Inno Setup 6, GitHub Actions.

**Spec:** `docs/superpowers/specs/2026-12-07-in-app-updates-design.md`

## Global Constraints

- Windows first. Installation is allowed only when `sys.platform` starts with `win32` and `app.utils.paths.is_frozen()` is true.
- Linux and development builds may check for updates and open the release page, but must never execute a downloaded file.
- Use the Python standard library only. Do not add `requests`, `packaging`, or another runtime dependency.
- No test may make a real network request. Inject a fake opener or fake service.
- Download only from HTTPS URLs returned by the GitHub release API. Reject a final download URL that is not HTTPS.
- Require the exact asset names `VardiaShift-Setup-Windows-x64.exe` and `VardiaShift-Setup-Windows-x64.exe.sha256`.
- Never write a release asset name into a local path. The Windows installer always uses the fixed local filename.
- Create a database backup before launching the installer. Attendance data is never deleted or rewritten.
- Do not change the database schema. `SettingsService.seed_missing()` adds the new setting to existing databases.
- The startup check runs at most once per application launch, in the background, and only when `update_check_on_start` is on.
- Keep the app fully usable offline.
- README and CHANGELOG must not contain em dashes or en dashes.
- Use the existing shutdown path. Do not add a second way to stop the kiosk, phone server, or database.
- Keep the existing Qt test setup. Run GUI tests with `QT_QPA_PLATFORM=offscreen`.
- Commit after every task.

## Review Focus

1. Offline, DNS, timeout, and GitHub rate-limit failures must leave the app open with a specific message and no update action.
2. A release missing the Windows installer or checksum must offer the release page and must not run anything.
3. A truncated, oversized, mismatched, or canceled download must leave no executable and no `.part` file.
4. A failed backup must require an explicit "continue anyway" choice, and the installer must not launch while the app is still writing the database.
5. The startup check must not block the GUI, must not nag twice in one launch, and must be skipped when the setting is off.

## Task 1: Version and release metadata

**Files:**
- Create: `app/services/update_service.py`
- Create: `tests/test_updates.py`

**Interfaces:**
- `UpdateError(RuntimeError)` carries a short, displayable message.
- `ReleaseAsset(name: str, url: str, size: int)` is frozen.
- `UpdateInfo(version, tag_name, title, notes, page_url, published_at, installer, checksum)` is frozen.
- `parse_version(text: str) -> tuple[int, ...] | None` accepts `v1.8.0` and `1.8`, rejects `v1.8.0-beta`.
- `is_newer(candidate: str, current: str) -> bool` pads missing parts with zero.
- `UpdateService(paths, current_version=APP_VERSION, opener=None)` has `latest_update() -> UpdateInfo | None`.
- Constants: `UPDATE_REPOSITORY = "YourGuyBored/VardiaShift"`, `LATEST_RELEASE_URL`, `RELEASES_PAGE_URL`, `WINDOWS_INSTALLER`, `WINDOWS_CHECKSUM`, `USER_AGENT`.

- [ ] **Step 1: Write the failing metadata tests**

Add this helper block and tests to `tests/test_updates.py`. The helper is reused by later tasks.

```python
from __future__ import annotations

import hashlib
import json
from pathlib import Path
from urllib.error import URLError

import pytest

from app.services.update_service import (
    LATEST_RELEASE_URL,
    WINDOWS_CHECKSUM,
    WINDOWS_INSTALLER,
    UpdateError,
    UpdateService,
    is_newer,
    parse_version,
)
from app.utils.paths import AppPaths


class FakeResponse:
    def __init__(self, body: bytes, url: str = "https://example.test/file", chunk_size=None):
        self._body = body
        self._pos = 0
        self._url = url
        self._chunk_size = chunk_size
        self.headers = {"Content-Length": str(len(body))}

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def read(self, amount=-1):
        if self._chunk_size is not None:
            amount = self._chunk_size
        if amount is None or amount < 0:
            amount = len(self._body) - self._pos
        chunk = self._body[self._pos:self._pos + amount]
        self._pos += len(chunk)
        return chunk

    def geturl(self):
        return self._url


def _opener(*responses):
    queue = list(responses)

    def open_request(request, timeout=20):
        assert request.full_url.startswith("https://")
        return queue.pop(0)

    return open_request


def _release_payload(
    version="1.8.0",
    *,
    draft=False,
    prerelease=False,
    assets=None,
    page_url="https://github.com/YourGuyBored/VardiaShift/releases/tag/v1.8.0",
):
    if assets is None:
        assets = [
            {
                "name": WINDOWS_INSTALLER,
                "browser_download_url": f"https://github.com/example/{WINDOWS_INSTALLER}",
                "size": 1234,
            },
            {
                "name": WINDOWS_CHECKSUM,
                "browser_download_url": f"https://github.com/example/{WINDOWS_CHECKSUM}",
                "size": 90,
            },
        ]
    return {
        "tag_name": f"v{version}",
        "name": f"VardiaShift {version}",
        "body": "Split shifts and update support.",
        "html_url": page_url,
        "published_at": "2026-12-07T10:00:00Z",
        "draft": draft,
        "prerelease": prerelease,
        "assets": assets,
    }


def _metadata_opener(payload):
    return _opener(
        FakeResponse(json.dumps(payload).encode("utf-8"), LATEST_RELEASE_URL)
    )


def test_version_parser_accepts_optional_prefix_and_missing_parts():
    assert parse_version("v1.8.0") == (1, 8, 0)
    assert parse_version("1.8") == (1, 8)
    assert parse_version("1.8.0.1") == (1, 8, 0, 1)
    assert parse_version("v1.8.0-beta") is None
    assert parse_version("release-1.8") is None


def test_newer_version_comparison_pads_missing_parts():
    assert is_newer("v1.8.0", "1.7.0") is True
    assert is_newer("1.7", "1.7.0") is False
    assert is_newer("1.7.1", "1.7") is True
    assert is_newer("1.6.9", "1.7.0") is False


def test_latest_update_selects_exact_windows_assets(tmp_path):
    service = UpdateService(
        AppPaths(tmp_path).ensure(),
        current_version="1.7.0",
        opener=_metadata_opener(_release_payload()),
    )

    update = service.latest_update()

    assert update is not None
    assert update.version == "1.8.0"
    assert update.tag_name == "v1.8.0"
    assert update.notes == "Split shifts and update support."
    assert update.installer is not None
    assert update.installer.name == WINDOWS_INSTALLER
    assert update.checksum is not None
    assert update.checksum.name == WINDOWS_CHECKSUM


def test_same_or_older_release_returns_none(tmp_path):
    for version in ("1.7.0", "1.6.9"):
        service = UpdateService(
            AppPaths(tmp_path).ensure(),
            current_version="1.7.0",
            opener=_metadata_opener(_release_payload(version)),
        )
        assert service.latest_update() is None


def test_draft_or_prerelease_is_ignored(tmp_path):
    for flag in ("draft", "prerelease"):
        service = UpdateService(
            AppPaths(tmp_path).ensure(),
            current_version="1.7.0",
            opener=_metadata_opener(_release_payload(**{flag: True})),
        )
        assert service.latest_update() is None


def test_malformed_tag_is_a_clear_error(tmp_path):
    payload = _release_payload()
    payload["tag_name"] = "nightly"
    service = UpdateService(
        AppPaths(tmp_path).ensure(), current_version="1.7.0",
        opener=_metadata_opener(payload),
    )
    with pytest.raises(UpdateError, match="release version"):
        service.latest_update()


def test_missing_windows_installer_is_reported(tmp_path):
    payload = _release_payload(assets=[])
    service = UpdateService(
        AppPaths(tmp_path).ensure(), current_version="1.7.0",
        opener=_metadata_opener(payload),
    )
    update = service.latest_update()
    assert update is not None
    assert update.installer is None
    assert update.checksum is None


def test_non_https_asset_url_is_rejected(tmp_path):
    payload = _release_payload()
    payload["assets"][0]["browser_download_url"] = "http://example.test/setup.exe"
    service = UpdateService(
        AppPaths(tmp_path).ensure(), current_version="1.7.0",
        opener=_metadata_opener(payload),
    )
    with pytest.raises(UpdateError, match="HTTPS"):
        service.latest_update()


def test_network_failure_has_a_friendly_message(tmp_path):
    def failing_opener(request, timeout=20):
        raise URLError("offline")

    service = UpdateService(
        AppPaths(tmp_path).ensure(), current_version="1.7.0",
        opener=failing_opener,
    )
    with pytest.raises(UpdateError, match="Could not reach GitHub"):
        service.latest_update()
```

- [ ] **Step 2: Run the tests and confirm they fail**

```bash
QT_QPA_PLATFORM=offscreen .venv/bin/python -m pytest -o addopts="" -q tests/test_updates.py
```

Expected: import failure for `app.services.update_service`.

- [ ] **Step 3: Implement metadata parsing**

Create `app/services/update_service.py` with:

```python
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
LATEST_RELEASE_URL = (
    f"https://api.github.com/repos/{UPDATE_REPOSITORY}/releases/latest"
)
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
            return ReleaseAsset(
                name=name,
                url=url,
                size=int(item.get("size") or 0),
            )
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
```

`log` is used in later tasks; keeping it now is fine.

- [ ] **Step 4: Run the tests and confirm they pass**

```bash
QT_QPA_PLATFORM=offscreen .venv/bin/python -m pytest -o addopts="" -q tests/test_updates.py
```

- [ ] **Step 5: Commit**

```bash
git add app/services/update_service.py tests/test_updates.py
git commit -m "Add GitHub release update metadata"
```

## Task 2: Download, checksum, and cancellation

**Files:**
- Modify: `app/services/update_service.py`
- Modify: `tests/test_updates.py`

**Interfaces:**
- `UpdateService.download_installer(update, progress=None, cancelled=None) -> Path`.
- Raises `UpdateCancelled` when `cancelled()` becomes true.
- Raises `UpdateError` for missing assets, bad checksum, oversized download, or size mismatch.
- On success, returns `paths.updates_dir / WINDOWS_INSTALLER`.
- No `.part` file remains after success or failure.

- [ ] **Step 1: Write the failing download tests**

Append to `tests/test_updates.py`:

```python
def _download_service(tmp_path, installer_bytes, checksum_text=None, size=None):
    if checksum_text is None:
        checksum_text = hashlib.sha256(installer_bytes).hexdigest()
    payload = _release_payload()
    payload["assets"][0]["size"] = len(installer_bytes) if size is None else size
    payload["assets"][1]["browser_download_url"] = "https://github.com/example/checksum"
    metadata = FakeResponse(json.dumps(payload).encode("utf-8"), LATEST_RELEASE_URL)
    checksum = FakeResponse(checksum_text.encode("utf-8"), "https://github.com/example/checksum")
    binary = FakeResponse(
        installer_bytes, "https://github.com/example/setup.exe", chunk_size=3
    )
    service = UpdateService(
        AppPaths(tmp_path).ensure(),
        current_version="1.7.0",
        opener=_opener(metadata, checksum, binary),
    )
    return service, service.latest_update()


def test_download_verifies_checksum_and_renames_partial(tmp_path):
    body = b"fake installer bytes"
    service, update = _download_service(tmp_path, body)
    seen = []

    path = service.download_installer(
        update, progress=lambda done, total: seen.append((done, total))
    )

    assert path == tmp_path / "updates" / WINDOWS_INSTALLER
    assert path.read_bytes() == body
    assert not path.with_suffix(path.suffix + ".part").exists()
    assert seen[-1] == (len(body), len(body))


def test_bad_checksum_removes_the_partial_file(tmp_path):
    body = b"fake installer bytes"
    service, update = _download_service(
        tmp_path, body, checksum_text="0" * 64
    )

    with pytest.raises(UpdateError, match="did not match"):
        service.download_installer(update)

    destination = tmp_path / "updates" / WINDOWS_INSTALLER
    assert not destination.exists()
    assert not destination.with_suffix(destination.suffix + ".part").exists()


def test_cancel_removes_the_partial_file(tmp_path):
    service, update = _download_service(tmp_path, b"fake installer bytes")

    with pytest.raises(UpdateCancelled, match="canceled"):
        service.download_installer(update, cancelled=lambda: True)

    destination = tmp_path / "updates" / WINDOWS_INSTALLER
    assert not destination.exists()
    assert not destination.with_suffix(destination.suffix + ".part").exists()


def test_missing_checksum_blocks_download(tmp_path):
    payload = _release_payload(assets=[_release_payload()["assets"][0]])
    service = UpdateService(
        AppPaths(tmp_path).ensure(), current_version="1.7.0",
        opener=_metadata_opener(payload),
    )
    update = service.latest_update()

    with pytest.raises(UpdateError, match="verified automatically"):
        service.download_installer(update)


def test_reported_size_mismatch_is_rejected(tmp_path):
    service, update = _download_service(
        tmp_path, b"short", size=999
    )

    with pytest.raises(UpdateError, match="size"):
        service.download_installer(update)

    destination = tmp_path / "updates" / WINDOWS_INSTALLER
    assert not destination.exists()
```

Import `UpdateCancelled` in the test module.

- [ ] **Step 2: Run the tests and confirm they fail**

```bash
QT_QPA_PLATFORM=offscreen .venv/bin/python -m pytest -o addopts="" -q tests/test_updates.py
```

Expected: missing `download_installer`.

- [ ] **Step 3: Implement download and checksum handling**

Add constants and methods to `UpdateService`:

```python
CHUNK_SIZE = 64 * 1024
MAX_DOWNLOAD_BYTES = 512 * 1024 * 1024
DOWNLOAD_TIMEOUT = 60
```

```python
def _read_checksum(self, checksum: ReleaseAsset) -> str:
    try:
        with self._open(
            checksum.url, accept="application/octet-stream", timeout=DOWNLOAD_TIMEOUT
        ) as response:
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
```

Add `import hashlib`.

- [ ] **Step 4: Run the tests and confirm they pass**

```bash
QT_QPA_PLATFORM=offscreen .venv/bin/python -m pytest -o addopts="" -q tests/test_updates.py
```

- [ ] **Step 5: Commit**

```bash
git add app/services/update_service.py tests/test_updates.py
git commit -m "Add verified update download"
```

## Task 3: Update paths, settings, and context wiring

**Files:**
- Modify: `app/utils/paths.py`
- Modify: `app/models/settings.py`
- Modify: `app/context.py`
- Modify: `tests/test_settings.py`
- Modify: `tests/test_updates.py`

**Interfaces:**
- `AppPaths.updates_dir -> Path` returns `root / "updates"` and is included in `all_dirs()`.
- `GROUP_UPDATES = "Updates"` is added to `GROUPS`.
- `update_check_on_start` is a boolean setting, default `True`, group `GROUP_UPDATES`.
- `AppSettings.update_check_on_start -> bool`.
- `ApplicationContext.updates -> UpdateService`.
- `UpdateService.supports_install() -> bool` is true only on frozen Windows.

- [ ] **Step 1: Write the failing tests**

Append to `tests/test_updates.py`:

```python
def test_updates_directory_is_created(tmp_path):
    paths = AppPaths(tmp_path).ensure()
    assert paths.updates_dir == tmp_path / "updates"
    assert paths.updates_dir.is_dir()


def test_context_exposes_update_service(context):
    from app.constants import APP_VERSION

    assert context.updates.current_version == APP_VERSION
```

Append to `tests/test_settings.py`:

```python
def test_update_check_on_start_defaults_to_true(context):
    assert context.settings.settings.update_check_on_start is True


def test_update_check_on_start_persists(context, admin):
    context.settings.set("update_check_on_start", False, "admin")
    context.settings.refresh()
    assert context.settings.settings.update_check_on_start is False
```

- [ ] **Step 2: Run the tests and confirm they fail**

```bash
QT_QPA_PLATFORM=offscreen .venv/bin/python -m pytest -o addopts="" -q tests/test_updates.py tests/test_settings.py
```

Expected: missing `updates_dir`, missing setting, missing `context.updates`.

- [ ] **Step 3: Implement the paths, setting, and context changes**

In `app/utils/paths.py`:

```python
@property
def updates_dir(self) -> Path:
    return self.root / "updates"
```

Add `self.updates_dir` to `all_dirs()`.

In `app/models/settings.py`:

```python
GROUP_UPDATES = "Updates"
```

Add the setting at the end of `SETTING_SPECS`:

```python
SettingSpec(
    "update_check_on_start", "Check for updates when VardiaShift starts",
    TYPE_BOOL, True, GROUP_UPDATES,
    "Checks GitHub once after sign-in. The app still works fully offline.",
),
```

Add `GROUP_UPDATES` to `GROUPS` before `GROUP_ADVANCED`.

Add the typed accessor to `AppSettings`:

```python
@property
def update_check_on_start(self) -> bool:
    return bool(self.get("update_check_on_start"))
```

In `app/services/update_service.py`, add the platform gate now so the Settings
tab can decide what to show before the installer task is implemented:

```python
import sys

from app.utils.paths import AppPaths, is_frozen
...
def supports_install(self) -> bool:
    return sys.platform.startswith("win") and is_frozen()
```

In `app/context.py`, import and construct the service after `self.backups`:

```python
from app.services.update_service import UpdateService
...
self.updates = UpdateService(self.paths)
```

- [ ] **Step 4: Run the tests and confirm they pass**

```bash
QT_QPA_PLATFORM=offscreen .venv/bin/python -m pytest -o addopts="" -q tests/test_updates.py tests/test_settings.py tests/test_sample_data.py tests/test_ui.py::test_settings_tabs_scroll_instead_of_crushing_their_form
```

The generic Updates tab exists at this point. Task 5 replaces its body with the custom page.

- [ ] **Step 5: Commit**

```bash
git add app/utils/paths.py app/models/settings.py app/context.py tests/test_updates.py tests/test_settings.py
git commit -m "Add update paths, setting, and service context"
```

## Task 4: Background update workers

**Files:**
- Create: `app/ui/update_worker.py`
- Modify: `tests/test_update_ui.py` (new file)

**Interfaces:**
- `UpdateCheckWorker(service, parent=None)`: signals `found(object)`, `failed(str)`.
- `UpdateDownloadWorker(service, update, parent=None)`: signals `progress(int, int)`, `downloaded(str)`, `failed(str)`, `cancelled()`.
- `UpdateDownloadWorker.cancel()` sets a `threading.Event` and the service receives `cancelled=self._cancelled.is_set`.
- Unexpected exceptions are logged and turned into a generic friendly message.

- [ ] **Step 1: Write the failing worker tests**

Create `tests/test_update_ui.py` with:

```python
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
```

- [ ] **Step 2: Run the tests and confirm they fail**

```bash
QT_QPA_PLATFORM=offscreen .venv/bin/python -m pytest -o addopts="" -q tests/test_update_ui.py
```

Expected: import failure for `app.ui.update_worker`.

- [ ] **Step 3: Implement the workers**

Create `app/ui/update_worker.py`:

```python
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
```

- [ ] **Step 4: Run the tests and confirm they pass**

```bash
QT_QPA_PLATFORM=offscreen .venv/bin/python -m pytest -o addopts="" -q tests/test_update_ui.py
```

- [ ] **Step 5: Commit**

```bash
git add app/ui/update_worker.py tests/test_update_ui.py
git commit -m "Add background update workers"
```

## Task 5: Updates settings tab

**Files:**
- Modify: `app/ui/settings.py`
- Modify: `tests/test_update_ui.py`

**Interfaces:**
- `SettingsPage.show_update(info: UpdateInfo | None) -> None` selects the Updates tab and renders the release.
- `SettingsPage.check_for_updates() -> None` starts `UpdateCheckWorker`.
- `SettingsPage.download_and_install() -> None` starts `UpdateDownloadWorker` or opens the release page.
- `SettingsPage.stop_update_workers() -> None` cancels and waits for active workers.
- `_editors["update_check_on_start"]` is the custom checkbox and has `maximumWidth() == FIELD_WIDTH`.

- [ ] **Step 1: Write the failing tab tests**

Append to `tests/test_update_ui.py`:

```python
def _info(version="1.9.0", page_url="https://github.com/YourGuyBored/VardiaShift/releases/tag/v1.9.0"):
    return UpdateInfo(
        version=version, tag_name=f"v{version}", title=f"VardiaShift {version}",
        notes="Split shifts and a smoother camera.",
        page_url=page_url, published_at="2026-12-07T10:00:00Z",
        installer=None, checksum=None,
    )


class FakeInstallService:
    current_version = "1.7.0"

    def __init__(self, update):
        self.update = update

    def latest_update(self):
        return self.update

    def supports_install(self):
        return False


def test_updates_tab_shows_installed_version_and_setting(
    context, qt_app, admin_session
):
    from app.models.settings import GROUP_UPDATES
    from app.ui.settings import FIELD_WIDTH, SettingsPage, tab_label

    page = SettingsPage(context)
    labels = [page._tabs.tabText(i) for i in range(page._tabs.count())]
    assert tab_label(GROUP_UPDATES) in labels
    assert context.version in page._update_current_label.text()
    assert page._editors["update_check_on_start"].isChecked() is True
    assert page._editors["update_check_on_start"].maximumWidth() == FIELD_WIDTH
    page.deleteLater()


def test_show_update_renders_notes_and_selects_tab(context, qt_app, admin_session):
    from app.models.settings import GROUP_UPDATES, GROUPS
    from app.ui.settings import SettingsPage

    page = SettingsPage(context)
    page.show_update(_info())
    assert page._tabs.currentIndex() == GROUPS.index(GROUP_UPDATES)
    assert "1.9.0" in page._update_status_label.text()
    assert "Split shifts" in page._update_notes.toPlainText()
    page.deleteLater()


def test_non_installable_build_opens_the_release_page(
    context, qt_app, admin_session, monkeypatch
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
```

- [ ] **Step 2: Run the tests and confirm they fail**

```bash
QT_QPA_PLATFORM=offscreen .venv/bin/python -m pytest -o addopts="" -q tests/test_update_ui.py
```

Expected: missing `_update_current_label`, `show_update`, and the custom tab.

- [ ] **Step 3: Implement the Updates tab**

In `app/ui/settings.py`:

1. Import `QPlainTextEdit`, `QProgressBar`, `QDesktopServices`, `QUrl`, `GROUP_UPDATES`, `UpdateInfo`, `UpdateError`, `UpdateCheckWorker`, `UpdateDownloadWorker`.
2. Add `if group == GROUP_UPDATES: return self._build_updates_tab()` at the top of `_build_group`.
3. Initialize these attributes in `__init__` before the first tab is built:
   - `self._available_update: UpdateInfo | None = None`
   - `self._downloaded_installer: Path | None = None`
   - `self._update_check_worker = None`
   - `self._download_worker = None`
4. Build the custom page with `Card` sections:
   - Current version label `_update_current_label`.
   - Data folder hint using `self.context.paths.root`.
   - Status label `_update_status_label`.
   - Latest version label `_update_latest_label`.
   - `QProgressBar` `_update_progress`, hidden while idle.
   - `QPlainTextEdit` `_update_notes`, read-only, no rich HTML.
   - Buttons `_update_check_button` ("Check for updates"), `_update_install_button` ("Download and install"), `_update_release_button` ("Open release page").
   - Checkbox `_update_auto_check`.
5. Register the checkbox in `self._editors["update_check_on_start"]` and set `setMaximumWidth(FIELD_WIDTH)`.
6. Implement:

```python
def show_update(self, info):
    self._available_update = info
    self._tabs.setCurrentIndex(GROUPS.index(GROUP_UPDATES))
    self._render_update_state()

def check_for_updates(self):
    if self._update_check_worker is not None and self._update_check_worker.isRunning():
        return
    self._update_status_label.setText("Checking GitHub...")
    self._update_check_button.setEnabled(False)
    worker = UpdateCheckWorker(
        self.context.updates, QApplication.instance()
    )
    self._update_check_worker = worker
    worker.found.connect(self._on_check_found)
    worker.failed.connect(self._on_check_failed)
    worker.finished.connect(self._on_check_finished)
    worker.start()
```

`_on_check_found(None)` sets "VardiaShift is up to date.", clears notes and the latest label, hides the install button, and keeps the release button. `_on_check_found(info)` stores the update, sets "Version {info.version} is available.", shows notes, and calls `_render_update_state()`.

`_on_check_failed(message)` sets the status label and calls `_render_update_state()`. `_on_check_finished()` re-enables the button, sets the worker to `None`, and calls `deleteLater()`.

`_render_update_state()`:

- Shows the install button only when `self.context.updates.supports_install()` is true.
- Shows "Download and install" when no verified file exists.
- Shows "Install update" when `_downloaded_installer` exists.
- Disables the install button when there is no available update.
- Shows the release button when an update exists or installation is unsupported.
- Formats the published date as the first ten characters of `published_at`.

`download_and_install()`:

- If `_downloaded_installer` exists, confirm and emit the install request.
- If not installable, open the release page.
- If `installer` or `checksum` is missing, set a status message and open the release page.
- Otherwise disable the install button, show the progress bar, and start `UpdateDownloadWorker(self.context.updates, info, QApplication.instance())`, so tab rebuilds do not own the thread.

`_on_download_progress(done, total)` sets the progress range and value. `_on_downloaded(path)` stores the `Path`, sets "Downloaded. Ready to install.", and calls `_render_update_state()`. `_on_download_failed(message)` sets the status, hides the progress, and re-enables the install button. `_on_download_cancelled()` sets "Download canceled." and cleans up.

`_install_downloaded()`:

```python
answer = QMessageBox.question(
    self,
    "Install update",
    "VardiaShift will close and the installer will open.\n\n"
    "A database backup is created first. Attendance data stays in the data folder.",
    QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
    QMessageBox.StandardButton.No,
)
if answer != QMessageBox.StandardButton.Yes:
    return
window = self.window()
request = getattr(window, "request_update_install", None)
if request is None:
    QMessageBox.warning(self, "Install update", "The installer could not be opened.")
    return
request(str(self._downloaded_installer))
```

`_open_release_page()` uses `QDesktopServices.openUrl(QUrl(info.page_url))` when an update exists, otherwise `RELEASES_PAGE_URL`.

`stop_update_workers()` cancels a download, waits up to 5000 ms for each worker, and sets both worker attributes to `None`. Workers are parented to `QApplication.instance()`, not to the page, so a worker that is still finishing cannot be destroyed with the tab. If a worker is still running after the wait, disconnect its page slots, connect `finished` to `deleteLater`, and leave it alive. Call `stop_update_workers()` at the start of `_rebuild_tabs()` and from `SettingsPage.closeEvent` if one is added.

- [ ] **Step 4: Run the tests and confirm they pass**

```bash
QT_QPA_PLATFORM=offscreen .venv/bin/python -m pytest -o addopts="" -q tests/test_update_ui.py tests/test_settings.py tests/test_ui.py::test_every_group_gets_a_tab tests/test_ui.py::test_settings_form_fields_stop_at_a_readable_width
```

- [ ] **Step 5: Commit**

```bash
git add app/ui/settings.py tests/test_update_ui.py
git commit -m "Add Settings updates tab"
```

## Task 6: Startup check and prompt

**Files:**
- Modify: `app/ui/main_window.py`
- Modify: `app/main.py`
- Modify: `tests/test_update_ui.py`

**Interfaces:**
- `MainWindow.start_startup_update_check() -> None` checks `is_frozen()`, `update_check_on_start`, and an active worker.
- `MainWindow._on_startup_update_found(info)` calls `_prompt_for_update(info)`. If it returns true, opens Settings and calls `show_update(info)`.
- `MainWindow._prompt_for_update(info) -> bool` shows one dialog with **Open Updates** and **Later**.
- `MainWindow.request_update_install(path: str) -> None` emits `update_install_requested(str)`.
- `Application._start_startup_update_check()` starts the check once per launch.
- `Application._install_update(path)` creates the backup, calls `context.updates.install(path)`, and shuts down.

- [ ] **Step 1: Write the failing startup tests**

Append to `tests/test_update_ui.py`:

```python
def test_startup_check_is_skipped_when_the_setting_is_off(
    context, qt_app, admin_session, monkeypatch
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
    context, qt_app, admin_session, monkeypatch
):
    from app.models.settings import GROUP_UPDATES, GROUPS
    from app.ui.main_window import MainWindow

    window = MainWindow(context)
    monkeypatch.setattr(window, "_prompt_for_update", lambda info: True)
    window._on_startup_update_found(_info())
    assert window._current_key == "settings"
    page = window.pages["settings"]
    assert page._tabs.currentIndex() == GROUPS.index(GROUP_UPDATES)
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
```

- [ ] **Step 2: Run the tests and confirm they fail**

```bash
QT_QPA_PLATFORM=offscreen .venv/bin/python -m pytest -o addopts="" -q tests/test_update_ui.py
```

Expected: missing startup methods.

- [ ] **Step 3: Implement the startup check**

In `app/ui/main_window.py`:

- Import `is_frozen` from `app.utils.paths`, `UpdateCheckWorker`, `QApplication`, and `QMessageBox` (the latter two from `PySide6.QtWidgets`). `Signal` is already present.
- Add `update_install_requested = Signal(str)` to `MainWindow`.
- In `__init__`, add `self._update_check_worker = None`.
- Implement:

```python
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
    box.setInformativeText("Open Settings > Updates to review and install it.")
    open_button = box.addButton("Open Updates", QMessageBox.ButtonRole.AcceptRole)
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
```

- In `closeEvent`, call `settings.stop_update_workers()` if the Settings page was built, then wait for the startup worker up to 5000 ms. Do not delete a worker that is still running.

In `app/main.py`:

- In `Application.__init__`, add `self._startup_update_check_started = False` and `self._shutting_down = False`.
- Add:

```python
def _start_startup_update_check(self) -> None:
    if self._startup_update_check_started:
        return
    self._startup_update_check_started = True
    if self.window is not None:
        self.window.start_startup_update_check()
```

- In `_show_main_window`, after `self.window.activateWindow()` and after `_show_welcome()`, call `self._start_startup_update_check()`.
- Connect `self.window.update_install_requested.connect(self._install_update)` when the window is created.
- Make `shutdown()` idempotent with the `_shutting_down` guard so `_install_update` can shut down immediately and `main()` can call `shutdown()` again safely.

- [ ] **Step 4: Run the tests and confirm they pass**

```bash
QT_QPA_PLATFORM=offscreen .venv/bin/python -m pytest -o addopts="" -q tests/test_update_ui.py tests/test_ui.py tests/test_window_sizing.py
```

- [ ] **Step 5: Commit**

```bash
git add app/ui/main_window.py app/main.py tests/test_update_ui.py
git commit -m "Add startup update check and prompt"
```

## Task 7: Backup, installer launch, and shutdown

**Files:**
- Modify: `app/services/update_service.py`
- Modify: `app/main.py`
- Modify: `tests/test_updates.py`
- Modify: `tests/test_update_ui.py`

**Interfaces:**
- `UpdateService.supports_install()` already exists from Task 3.
- `UpdateService.install(installer: Path) -> None` launches exactly `[installer, "/CLOSEAPPLICATIONS", "/RESTARTAPPLICATIONS"]`.
- `Application._install_update(path: str) -> None` creates `label="pre-update"` backup, asks before continuing if the backup fails, calls `context.updates.install`, and calls `self.shutdown()` only after a successful launch.

- [ ] **Step 1: Write the failing install tests**

Append to `tests/test_updates.py`:

```python
def test_install_is_rejected_outside_a_packaged_windows_build(tmp_path, monkeypatch):
    import app.services.update_service as update_module

    monkeypatch.setattr(update_module, "is_frozen", lambda: False)
    service = UpdateService(AppPaths(tmp_path).ensure())
    with pytest.raises(UpdateError, match="packaged Windows"):
        service.install(tmp_path / WINDOWS_INSTALLER)


def test_install_launches_with_close_and_restart_flags(tmp_path, monkeypatch):
    import app.services.update_service as update_module

    monkeypatch.setattr(update_module, "is_frozen", lambda: True)
    monkeypatch.setattr(update_module.sys, "platform", "win32")
    calls = []
    monkeypatch.setattr(
        update_module.subprocess, "Popen",
        lambda args, **kwargs: calls.append((args, kwargs)),
    )
    installer = tmp_path / WINDOWS_INSTALLER
    installer.write_bytes(b"stub")
    service = UpdateService(AppPaths(tmp_path).ensure())

    service.install(installer)

    assert calls[0][0] == [
        str(installer),
        "/CLOSEAPPLICATIONS",
        "/RESTARTAPPLICATIONS",
    ]
```

Append to `tests/test_update_ui.py`:

```python
def test_application_install_creates_backup_and_shuts_down(
    context, qt_app, admin_session, monkeypatch, tmp_path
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
    context, qt_app, admin_session, monkeypatch, tmp_path
):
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
    from PySide6.QtWidgets import QMessageBox

    monkeypatch.setattr(
        QMessageBox,
        "question",
        staticmethod(lambda *args, **kwargs: QMessageBox.StandardButton.No),
    )

    app._install_update(str(tmp_path / "setup.exe"))

    assert calls == []
```

- [ ] **Step 2: Run the tests and confirm they fail**

```bash
QT_QPA_PLATFORM=offscreen .venv/bin/python -m pytest -o addopts="" -q tests/test_updates.py tests/test_update_ui.py
```

Expected: missing `supports_install`, `install`, and `_install_update`.

- [ ] **Step 3: Implement installer launch and application install**

In `app/services/update_service.py`:

```python
import subprocess
```

```python
def install(self, installer: Path) -> None:
    if not self.supports_install():
        raise UpdateError("Install is available in the packaged Windows app.")
    if not installer.is_file():
        raise UpdateError("The downloaded installer is missing.")
    try:
        subprocess.Popen(
            [
                str(installer),
                "/CLOSEAPPLICATIONS",
                "/RESTARTAPPLICATIONS",
            ],
            close_fds=True,
        )
    except OSError as exc:
        raise UpdateError("The installer could not be opened.") from exc
```

In `app/main.py`, import `Path` only if needed and add:

```python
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
```

The install path only continues after an explicit Yes when the backup fails.

- [ ] **Step 4: Run the tests and confirm they pass**

```bash
QT_QPA_PLATFORM=offscreen .venv/bin/python -m pytest -o addopts="" -q tests/test_updates.py tests/test_update_ui.py tests/test_ui.py
```

- [ ] **Step 5: Commit**

```bash
git add app/services/update_service.py app/main.py tests/test_updates.py tests/test_update_ui.py
git commit -m "Launch verified Windows installer"
```

## Task 8: Publish checksum assets

**Files:**
- Modify: `.github/workflows/release.yml`
- Modify: `tests/test_updates.py`

**Interfaces:**
- The publish job creates `VardiaShift-Setup-Windows-x64.exe.sha256` beside the installer and includes it in the release.
- The checksum step never creates a checksum of a checksum.

- [ ] **Step 1: Write the failing workflow test**

Append to `tests/test_updates.py`:

```python
def test_release_workflow_generates_checksum_assets():
    workflow = (
        Path(__file__).resolve().parents[1]
        / ".github" / "workflows" / "release.yml"
    ).read_text(encoding="utf-8")
    assert "sha256sum" in workflow
    assert "file.sha256" in workflow
    assert "*.sha256" in workflow
```

- [ ] **Step 2: Run the test and confirm it fails**

```bash
QT_QPA_PLATFORM=offscreen .venv/bin/python -m pytest -o addopts="" -q tests/test_updates.py::test_release_workflow_generates_checksum_assets
```

- [ ] **Step 3: Add the checksum step**

In `.github/workflows/release.yml`, add this step after **Download artefacts** and before **Create release**:

```yaml
      - name: Generate checksums
        run: |
          cd artefacts
          find . -type f ! -name '*.sha256' -print0 |
            while IFS= read -r -d '' file; do
              sha256sum "$file" > "$file.sha256"
            done
```

The existing `files: artefacts/**/*` line already uploads the new files. Confirm the Windows asset is named exactly `VardiaShift-Setup-Windows-x64.exe.sha256`.

- [ ] **Step 4: Run the test and confirm it passes**

```bash
QT_QPA_PLATFORM=offscreen .venv/bin/python -m pytest -o addopts="" -q tests/test_updates.py::test_release_workflow_generates_checksum_assets
```

- [ ] **Step 5: Commit**

```bash
git add .github/workflows/release.yml tests/test_updates.py
git commit -m "Publish release checksum assets"
```

## Task 9: Version, docs, and full verification

**Files:**
- Modify: `app/constants.py`
- Modify: `pyproject.toml`
- Modify: `installer/windows/VardiaShift.iss`
- Modify: `README.md`
- Modify: `CHANGELOG.md`

**Interfaces:**
- `APP_VERSION`, `pyproject.toml`, and the Inno fallback are `1.8.0`.
- README explains the one-time manual install for `1.8.0`, Windows installation, Linux check-only behaviour, and offline use.
- CHANGELOG has a `1.8.0` entry dated `2026-12-07`.

- [ ] **Step 1: Bump the version**

Change:

```text
app/constants.py: APP_VERSION = "1.8.0"
pyproject.toml: version = "1.8.0"
installer/windows/VardiaShift.iss: #define AppVersion "1.8.0"
```

- [ ] **Step 2: Update README**

Add a short **Updating VardiaShift** section after the download/install instructions:

- `1.8.0` must be installed manually once because earlier versions have no updater.
- Later Windows releases can be installed from **Settings > Updates**.
- The updater checks GitHub, downloads the exact release asset name, verifies SHA-256, creates a backup, and opens the normal installer.
- Linux checks and opens the release page; it does not replace the app.
- The app remains usable offline.

Use plain hyphens. Do not add em dashes or en dashes.

- [ ] **Step 3: Update CHANGELOG**

Add at the top:

```markdown
## [1.8.0] - 2026-12-07

### Added

* In-app update checks against GitHub Releases.
* Settings > Updates with release notes, download progress, and an install action.
* Windows installer download with SHA-256 verification.
* A database backup before the installer starts.
* Release workflow checksum assets.

### Notes

* `1.8.0` is the first release with the updater and must be installed manually once.
* Linux builds can check for updates and open the release page but do not install automatically.
* The app remains fully usable offline.
```

- [ ] **Step 4: Run formatting, compile, and the full suite**

```bash
git diff --check
.venv/bin/python -m compileall -q app tests
QT_QPA_PLATFORM=offscreen .venv/bin/python -m pytest -o addopts="" -q
```

If the full suite needs the existing phone LAN test shim, use the same shim that produced the `991 passed` baseline. Do not commit it.

- [ ] **Step 5: Commit**

```bash
git add app/constants.py pyproject.toml installer/windows/VardiaShift.iss README.md CHANGELOG.md
git commit -m "Release v1.8.0 with in-app updates"
```

## Final Verification

- [ ] `git diff --check` is clean.
- [ ] `python -m compileall -q app tests` is clean.
- [ ] Full test suite passes with no real network access.
- [ ] No `.part` files remain after download failure tests.
- [ ] Settings > Updates appears for an administrator, shows the installed version, and saves the automatic-check checkbox.
- [ ] Linux or a source checkout never shows a working install action.
- [ ] A simulated Windows install calls `create_backup(..., label="pre-update")`, launches the installer with `/CLOSEAPPLICATIONS /RESTARTAPPLICATIONS`, and calls `shutdown()` only after the launch succeeds.
- [ ] README and CHANGELOG contain no em dashes or en dashes.
