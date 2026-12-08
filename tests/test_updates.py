"""GitHub release checks, verified downloads, and installer launch."""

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
    UpdateCancelled,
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


# -- metadata ---------------------------------------------------------------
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


# -- verified download ------------------------------------------------------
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


def test_checksum_accepts_the_usual_hash_and_filename_form(tmp_path):
    body = b"fake installer bytes"
    digest = hashlib.sha256(body).hexdigest()
    service, update = _download_service(
        tmp_path, body, checksum_text=f"{digest}  {WINDOWS_INSTALLER}\n"
    )

    path = service.download_installer(update)

    assert path.read_bytes() == body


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


# -- paths and context ------------------------------------------------------
def test_updates_directory_is_created(tmp_path):
    paths = AppPaths(tmp_path).ensure()
    assert paths.updates_dir == tmp_path / "updates"
    assert paths.updates_dir.is_dir()


def test_context_exposes_update_service(context):
    from app.constants import APP_VERSION

    assert context.updates.current_version == APP_VERSION


# -- installer launch -------------------------------------------------------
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
    flags = calls[0][1]["creationflags"]
    assert flags & 0x00000008
    assert flags & 0x00000200


def test_release_workflow_generates_checksum_assets():
    workflow = (
        Path(__file__).resolve().parents[1]
        / ".github" / "workflows" / "release.yml"
    ).read_text(encoding="utf-8")
    assert "sha256sum" in workflow
    assert "file.sha256" in workflow
    assert "*.sha256" in workflow


def test_checksum_redirect_to_http_is_rejected(tmp_path):
    body = b"fake installer bytes"
    digest = hashlib.sha256(body).hexdigest()
    payload = _release_payload()
    payload["assets"][0]["size"] = len(body)
    payload["assets"][1]["browser_download_url"] = "https://github.com/example/checksum"
    metadata = FakeResponse(json.dumps(payload).encode("utf-8"), LATEST_RELEASE_URL)
    checksum = FakeResponse(
        digest.encode("utf-8"), "http://example.test/checksum"
    )
    binary = FakeResponse(body, "https://github.com/example/setup.exe")
    service = UpdateService(
        AppPaths(tmp_path).ensure(),
        current_version="1.7.0",
        opener=_opener(metadata, checksum, binary),
    )
    update = service.latest_update()

    with pytest.raises(UpdateError, match="HTTPS"):
        service.download_installer(update)


def test_download_redirect_to_http_is_rejected(tmp_path):
    body = b"fake installer bytes"
    digest = hashlib.sha256(body).hexdigest()
    payload = _release_payload()
    payload["assets"][0]["size"] = len(body)
    payload["assets"][1]["browser_download_url"] = "https://github.com/example/checksum"
    metadata = FakeResponse(json.dumps(payload).encode("utf-8"), LATEST_RELEASE_URL)
    checksum = FakeResponse(
        digest.encode("utf-8"), "https://github.com/example/checksum"
    )
    binary = FakeResponse(body, "http://example.test/setup.exe")
    service = UpdateService(
        AppPaths(tmp_path).ensure(),
        current_version="1.7.0",
        opener=_opener(metadata, checksum, binary),
    )
    update = service.latest_update()

    with pytest.raises(UpdateError, match="HTTPS"):
        service.download_installer(update)

    destination = tmp_path / "updates" / WINDOWS_INSTALLER
    assert not destination.exists()
    assert not destination.with_suffix(destination.suffix + ".part").exists()


def test_oversized_download_is_rejected(tmp_path, monkeypatch):
    import app.services.update_service as update_module

    body = b"more than four bytes"
    service, update = _download_service(tmp_path, body)
    monkeypatch.setattr(update_module, "MAX_DOWNLOAD_BYTES", 4)

    with pytest.raises(UpdateError, match="too large"):
        service.download_installer(update)

    destination = tmp_path / "updates" / WINDOWS_INSTALLER
    assert not destination.exists()
    assert not destination.with_suffix(destination.suffix + ".part").exists()
